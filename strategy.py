"""다중 필터 단기 스윙/모멘텀 전략 엔진 (순수 계산 모듈, 네트워크/DB 의존 없음).

1) 추세 필터  : 완성된 일봉 기준 MA(ma_short) > MA(ma_long)  [trend_price_ma>0 이면 OR 현재가 > MA(trend_price_ma)]
2) 진입       : 현재가 >= 당일 시가 + (전일 고가 - 전일 저가) * K
               AND 당일 누적 거래량 >= 최근 5일 평균 거래량 * 1.5
               AND RSI(14) 50~70 (오늘 현재가를 마지막 종가로 간주)
3) 분할 익절  : +3.5% 도달 시 50% 매도, 이후 고점 대비 -1.5% 하락 시 잔량 청산
4) 손절/마감  : -2.0% 즉시 손절, 15:15 미청산 물량 전량 청산(allow_overnight=false 일 때)
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, time
from enum import Enum
from typing import Any, Sequence


def _hhmm(value: str | time) -> time:
    if isinstance(value, time):
        return value
    hh, mm = str(value).split(":")
    return time(int(hh), int(mm))


def _strict_bool(value: Any, name: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip().lower() in ("true", "false"):
        return value.strip().lower() == "true"
    raise ValueError(f"{name} 는 true/false 여야 합니다: {value!r}")


@dataclass(frozen=True)
class StrategyParams:
    ma_short: int = 20
    ma_long: int = 60
    k: float = 0.5
    volume_avg_days: int = 5
    volume_ratio: float = 1.5
    rsi_period: int = 14
    rsi_min: float = 50.0
    rsi_max: float = 70.0
    take_profit_pct: float = 3.5
    take_profit_ratio: float = 0.5
    trailing_stop_pct: float = 1.5
    stop_loss_pct: float = 2.0
    force_exit_time: time = time(15, 15)
    allow_overnight: bool = False
    entry_start_time: time = time(9, 5)
    entry_end_time: time = time(15, 0)
    momentum_ma: int = 20          # AI 적극 매수(모멘텀 진입)의 '현재가 > N일선' 조건 (추세 필터와 별도)
    trend_price_ma: int = 0        # >0 이면 추세 필터를 'MA정배열 OR 현재가 > N일선' 으로 완화 (0 = 정배열만)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "StrategyParams":
        return cls(
            ma_short=int(d.get("ma_short", 20)), ma_long=int(d.get("ma_long", 60)), k=float(d.get("k", 0.5)),
            volume_avg_days=int(d.get("volume_avg_days", 5)), volume_ratio=float(d.get("volume_ratio", 1.5)),
            rsi_period=int(d.get("rsi_period", 14)), rsi_min=float(d.get("rsi_min", 50)),
            rsi_max=float(d.get("rsi_max", 70)), take_profit_pct=float(d.get("take_profit_pct", 3.5)),
            take_profit_ratio=float(d.get("take_profit_ratio", 0.5)),
            trailing_stop_pct=float(d.get("trailing_stop_pct", 1.5)), stop_loss_pct=float(d.get("stop_loss_pct", 2.0)),
            force_exit_time=_hhmm(d.get("force_exit_time", "15:15")),
            allow_overnight=_strict_bool(d.get("allow_overnight", False), "allow_overnight"),
            entry_start_time=_hhmm(d.get("entry_start_time", "09:05")),
            entry_end_time=_hhmm(d.get("entry_end_time", "15:00")),
            momentum_ma=int(d.get("momentum_ma", 20)),
            trend_price_ma=int(d.get("trend_price_ma", 0)),
        )

    @property
    def min_history(self) -> int:
        return max(self.ma_long, self.momentum_ma, self.trend_price_ma, self.rsi_period + 1, self.volume_avg_days + 1)


# ---------------------------------------------------------------------------
# 지표
# ---------------------------------------------------------------------------
def sma(values: Sequence[float], period: int) -> float | None:
    if period <= 0 or len(values) < period:
        return None
    return sum(values[-period:]) / period


def rsi(closes: Sequence[float], period: int = 14) -> float | None:
    """Wilder RSI. 데이터 부족 시 None."""
    if len(closes) < period + 1:
        return None
    gains, losses = [], []
    for i in range(1, len(closes)):
        diff = closes[i] - closes[i - 1]
        gains.append(max(diff, 0.0))
        losses.append(max(-diff, 0.0))
    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    for g, l in zip(gains[period:], losses[period:]):
        avg_gain = (avg_gain * (period - 1) + g) / period
        avg_loss = (avg_loss * (period - 1) + l) / period
    if avg_loss == 0:
        return 100.0 if avg_gain > 0 else 50.0
    rs = avg_gain / avg_loss
    return 100.0 - 100.0 / (1.0 + rs)


# ---------------------------------------------------------------------------
# 진입 신호
# ---------------------------------------------------------------------------
@dataclass
class EntrySignal:
    buy: bool
    reason: str
    target_price: float = 0.0
    details: dict[str, Any] = field(default_factory=dict)


def trend_filter(history: Sequence[dict[str, Any]], p: StrategyParams,
                 current_price: float | None = None) -> tuple[bool, float | None, float | None]:
    """MA 정배열(ma_short > ma_long). trend_price_ma > 0 이고 current_price 가 주어지면
    '현재가 > trend_price_ma 일선' 인 경우도 통과 (11/30 백테스트: 하락장 반등 종목 포착)."""
    closes = [float(b["close"]) for b in history]
    ms, ml = sma(closes, p.ma_short), sma(closes, p.ma_long)
    ok = ms is not None and ml is not None and ms > ml
    if not ok and p.trend_price_ma > 0 and current_price is not None and current_price > 0:
        mp = sma(closes, p.trend_price_ma)
        ok = mp is not None and current_price > mp
    return ok, ms, ml


def breakout_target(today_open: float, prev_high: float, prev_low: float, k: float) -> float:
    return today_open + (prev_high - prev_low) * k


MARKET_MINUTES = 380  # 09:00 ~ 15:20


def day_fraction(now: datetime | time, open_t: time = time(9, 0)) -> float:
    """정규장 경과 비율 (0~1). 장중 누적 거래량을 '하루 환산 거래량'으로 바꾸는 데 사용."""
    t = now.time() if isinstance(now, datetime) else now
    minutes = (t.hour * 60 + t.minute) - (open_t.hour * 60 + open_t.minute)
    return max(0.0, min(1.0, minutes / MARKET_MINUTES))


def projected_volume(today_volume: float, fraction: float | None) -> float:
    """장 초반 거래량 과대추정을 막기 위해 최소 경과비율 15% 를 적용."""
    if fraction is None:
        return today_volume
    return today_volume / max(fraction, 0.15)


def evaluate_entry(history: Sequence[dict[str, Any]], today_open: float, current_price: float,
                   today_volume: float, p: StrategyParams, fraction: float | None = None) -> EntrySignal:
    """history: 오늘을 제외한 '완성된' 일봉 (날짜 오름차순, keys: open/high/low/close/volume).
    fraction: 장 경과비율을 주면 거래량을 하루 환산치로 비교 (오전에도 거래량 급증을 포착)."""
    today_volume = projected_volume(today_volume, fraction)
    if len(history) < p.min_history:
        return EntrySignal(False, f"데이터 부족({len(history)}/{p.min_history}일)")
    if today_open <= 0 or current_price <= 0:
        return EntrySignal(False, "시가/현재가 없음")

    ok, ma_s, ma_l = trend_filter(history, p, current_price)
    details: dict[str, Any] = {"ma_short": ma_s, "ma_long": ma_l}
    if not ok:
        why = f"MA 정배열 아님, 현재가 ≤ {p.trend_price_ma}일선" if p.trend_price_ma > 0 else "MA 정배열 아님"
        return EntrySignal(False, f"추세 필터 불통과({why})", details=details)

    prev = history[-1]
    target = breakout_target(today_open, float(prev["high"]), float(prev["low"]), p.k)
    details["target"] = target
    if current_price < target:
        return EntrySignal(False, "변동성 돌파 미달", target, details)

    vols = [float(b["volume"]) for b in history[-p.volume_avg_days:]]
    avg_vol = sum(vols) / len(vols) if vols else 0.0
    vol_ratio = (today_volume / avg_vol) if avg_vol > 0 else 0.0
    details["volume_ratio"] = vol_ratio
    if vol_ratio < p.volume_ratio:
        return EntrySignal(False, f"거래량 부족({vol_ratio:.2f}x)", target, details)

    closes = [float(b["close"]) for b in history] + [current_price]
    r = rsi(closes, p.rsi_period)
    details["rsi"] = r
    if r is None or not (p.rsi_min <= r <= p.rsi_max):
        return EntrySignal(False, f"RSI 범위 밖({r if r is None else round(r, 1)})", target, details)

    return EntrySignal(True, "다중필터 매수신호", target, details)


def evaluate_ai_momentum_entry(history: Sequence[dict[str, Any]], today_open: float, current_price: float,
                               today_volume: float, p: StrategyParams, fraction: float | None = None) -> EntrySignal:
    """AI 적극 매수용 '가벼운' 기술적 확인.
    두 AI 가 모두 강한 호재로 판단한 종목에 한해, 변동성 돌파가 아니어도 아래 조건이면 진입 허용:
      - 현재가 > momentum_ma(기본 20)일선 (단기 추세 위)  - 현재가 >= 시가, 현재가 > 전일 종가 (당일 상승 흐름)
      - 하루 환산 거래량 >= 5일 평균 (관심 유입)  - RSI 40~75 (과열 추격 방지)"""
    if len(history) < max(p.momentum_ma, p.rsi_period + 1, p.volume_avg_days):
        return EntrySignal(False, "데이터 부족")
    if today_open <= 0 or current_price <= 0:
        return EntrySignal(False, "시가/현재가 없음")
    closes = [float(b["close"]) for b in history]
    ma_s = sma(closes, p.momentum_ma)
    details: dict[str, Any] = {"momentum_ma": ma_s}
    if ma_s is None or current_price <= ma_s:
        return EntrySignal(False, f"{p.momentum_ma}일선 아래", details=details)
    if current_price < today_open or current_price <= closes[-1]:
        return EntrySignal(False, "당일 상승 흐름 아님", details=details)
    vols = [float(b["volume"]) for b in history[-p.volume_avg_days:]]
    avg_vol = sum(vols) / len(vols) if vols else 0.0
    ratio = projected_volume(today_volume, fraction) / avg_vol if avg_vol > 0 else 0.0
    details["volume_ratio"] = ratio
    if ratio < 1.0:
        return EntrySignal(False, f"거래량 부족({ratio:.2f}x)", details=details)
    r = rsi(closes + [current_price], p.rsi_period)
    details["rsi"] = r
    if r is None or not (40 <= r <= 75):
        return EntrySignal(False, f"RSI 범위 밖({r if r is None else round(r, 1)})", details=details)
    return EntrySignal(True, "AI 호재 + 모멘텀 확인", current_price, details)


def is_entry_time(now: datetime | time, p: StrategyParams) -> bool:
    t = now.time() if isinstance(now, datetime) else now
    end = p.entry_end_time
    if not p.allow_overnight and p.force_exit_time < end:
        end = p.force_exit_time
    return p.entry_start_time <= t < end


# ---------------------------------------------------------------------------
# 청산 신호
# ---------------------------------------------------------------------------
class ExitAction(str, Enum):
    NONE = "NONE"
    STOP_LOSS = "STOP_LOSS"
    TAKE_PROFIT_PARTIAL = "TAKE_PROFIT_PARTIAL"
    TRAILING_STOP = "TRAILING_STOP"
    EOD_CLOSE = "EOD_CLOSE"


@dataclass
class PositionState:
    code: str
    qty: int
    avg_price: float
    highest_price: float
    partial_taken: bool = False


@dataclass
class ExitSignal:
    action: ExitAction
    qty: int = 0
    reason: str = ""


def partial_qty(qty: int, ratio: float) -> int:
    """분할 익절 수량. 1주면 전량, 최소 1주."""
    if qty <= 0:
        return 0
    return min(qty, max(1, math.floor(qty * ratio)))


def evaluate_exit(pos: PositionState, current_price: float, now: datetime | time, p: StrategyParams) -> ExitSignal:
    """pos.highest_price 는 호출 측에서 current_price 로 미리 갱신해 두는 것을 전제로 하지만, 여기서도 보정."""
    if pos.qty <= 0 or current_price <= 0 or pos.avg_price <= 0:
        return ExitSignal(ExitAction.NONE)
    pos.highest_price = max(pos.highest_price, current_price)
    t = now.time() if isinstance(now, datetime) else now
    pnl_pct = (current_price / pos.avg_price - 1) * 100
    eps = 1e-9 * pos.avg_price  # 부동소수점 경계 오차(3.4999..%) 보정
    stop_price = pos.avg_price * (1 - p.stop_loss_pct / 100)
    tp_price = pos.avg_price * (1 + p.take_profit_pct / 100)
    trail_price = pos.highest_price * (1 - p.trailing_stop_pct / 100)

    if current_price <= stop_price + eps:
        return ExitSignal(ExitAction.STOP_LOSS, pos.qty, f"손절 {pnl_pct:.2f}%")
    if not p.allow_overnight and t >= p.force_exit_time:
        return ExitSignal(ExitAction.EOD_CLOSE, pos.qty, f"장마감 청산 {pnl_pct:.2f}%")
    if pos.partial_taken:
        if current_price <= trail_price + eps:
            drawdown = (current_price / pos.highest_price - 1) * 100
            return ExitSignal(ExitAction.TRAILING_STOP, pos.qty, f"트레일링 스탑(고점 대비 {drawdown:.2f}%, 수익 {pnl_pct:.2f}%)")
    elif current_price >= tp_price - eps:
        q = partial_qty(pos.qty, p.take_profit_ratio)
        return ExitSignal(ExitAction.TAKE_PROFIT_PARTIAL, q, f"1차 익절 {pnl_pct:.2f}%")
    return ExitSignal(ExitAction.NONE)
