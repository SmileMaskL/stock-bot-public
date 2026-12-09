"""매매 데이터 기반 진입 필터 (수익 안정화).

1) 시장 수급 데이터 (KIS 시세 API)
   - 외국인·기관 일별 순매수 대금: 최근 N거래일 동반 순매도 종목은 매수 보류 (하락 압력)
   - 당일 체결강도: 매수세(100 초과)가 약하면 돌파 신호라도 매수 보류 → 다음 탐색에서 재확인
2) 우리 봇의 과거 매수·매도 기록 (trades.db 학습)
   - 종목별: 최근 연속 손실 종목은 며칠간 매수 쉬기 (안 맞는 종목 반복 손실 차단)
   - 당일: 연속 손실이 이어지면 그날 신규 매수 중단 (휩쏘 장세 방어)
   - 진입 유형별(ENTRY / AI_MOMENTUM): 표본이 충분한데 손익비가 나쁘면 매수 규모 축소

모든 필터는 '축소/보류'만 한다 (규모 확대 없음, 20% 한도 유지).
데이터 조회가 실패하면 매매를 막지 않는다(fail-open): 기존 전략·리스크 관리가 그대로 동작.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
import math
from typing import Any

from logger import get_logger

LEARNED_KINDS = ("ENTRY", "AI_MOMENTUM")


@dataclass
class InsightDecision:
    allow: bool = True
    size_factor: float = 1.0
    reason: str = ""
    retry: bool = False   # True = 일시적 보류(체결강도 등) → 다음 탐색에서 다시 확인


@dataclass
class RoundTrip:
    code: str
    kind: str
    open_date: str
    close_date: str
    pnl: float          # 수수료·세금 추정치 차감 후 순손익


@dataclass
class LearnStats:
    trips: list[RoundTrip] = field(default_factory=list)

    def by_kind(self, kind: str) -> list[RoundTrip]:
        return [t for t in self.trips if t.kind == kind]

    @staticmethod
    def profit_factor(trips: list[RoundTrip]) -> float | None:
        win = sum(t.pnl for t in trips if t.pnl > 0)
        loss = -sum(t.pnl for t in trips if t.pnl < 0)
        if loss <= 0:
            return None if win <= 0 else float("inf")
        return win / loss


def entry_kind_of(reason: str | None) -> str:
    head = (reason or "").strip().split(" ", 1)[0]
    return head if head in LEARNED_KINDS else (head or "UNKNOWN")


def episode_entry_kind(kinds: list[str] | set[str]) -> str | None:
    """Do not attribute scale-ins to only the first buy or learn from tests."""
    unique = set(kinds)
    if not unique or not unique.issubset(LEARNED_KINDS):
        return None
    return next(iter(unique)) if len(unique) == 1 else 'MIXED_STRATEGY'


def finite_number(value: Any) -> bool:
    """Ledger numbers cannot be booleans, numeric strings or non-finite values."""
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def validate_cost_pct(cost_pct: float) -> None:
    if not finite_number(cost_pct) or cost_pct < 0:
        raise ValueError('Invalid estimated cost assumption')


def execution_amounts(row: dict[str, Any]) -> tuple[int, float, float]:
    """Fail explicitly; skipping a corrupt partial fill can invent a flat trade."""
    qty, price = row.get('qty'), row.get('price')
    if type(qty) is not int or qty <= 0:
        raise ValueError('Invalid execution quantity')
    if not finite_number(price) or price <= 0:
        raise ValueError('Invalid execution price')
    try:
        notional = qty * price
    except OverflowError as exc:
        raise ValueError('Invalid execution notional') from exc
    if not finite_number(notional):
        raise ValueError('Invalid execution notional')
    return qty, float(price), float(notional)


def build_round_trips(executions: list[dict[str, Any]], cost_pct: float = 0.0) -> list[RoundTrip]:
    """체결 기록(시간순) → 종목별 왕복 매매(진입~전량 청산) 목록.
    cost_pct: 매도 금액 대비 수수료+세금 추정(%)을 손익에서 차감 (실제보다 낙관적으로 학습하지 않도록)."""
    validate_cost_pct(cost_pct)
    open_: dict[str, dict[str, Any]] = {}
    trips: list[RoundTrip] = []
    for e in executions:
        code, side = e.get("code"), e.get("side")
        qty, price, notional = execution_amounts(e)
        if not code:
            continue
        cur = open_.get(code)
        if side == "BUY":
            if cur is None:
                cur = open_[code] = {"kind": entry_kind_of(e.get("reason")), "date": e.get("trade_date", ""),
                                     "qty": 0, "pnl": 0.0, "known": True, "entry_kinds": set(),
                                     "experimental_exit": False, "external_exit": False}
            cur["entry_kinds"].add(entry_kind_of(e.get("reason")))
            cur["qty"] += qty
        elif side == "SELL":
            if cur is None:
                continue  # 봇이 매수하지 않은 보유분(외부 보유) 매도 → 학습 제외
            if entry_kind_of(e.get("reason")) == 'TEST_ORDER':
                cur['experimental_exit'] = True
            if entry_kind_of(e.get("reason")) == 'EXTERNAL':
                cur['external_exit'] = True
            pnl = e.get("pnl")
            if not finite_number(pnl):
                cur["known"] = False
            else:
                cur["pnl"] += float(pnl) - notional * (cost_pct / 100.0)
                if not finite_number(cur['pnl']):
                    cur["known"] = False
            cur["qty"] -= qty
            if cur["qty"] <= 0:
                kind = episode_entry_kind(cur['entry_kinds'])
                if (cur["qty"] == 0 and cur["known"] and kind is not None
                        and not cur['experimental_exit'] and not cur['external_exit']):
                    trips.append(RoundTrip(code, kind, cur["date"], e.get("trade_date", ""), cur["pnl"]))
                del open_[code]
    return trips


def evaluate_flow(rows: list[dict[str, Any]], days: int, block_dual_sell: bool) -> InsightDecision:
    """최근 days 거래일 외국인·기관 순매수 대금 합계로 판단."""
    recent = rows[:days]
    if len(recent) < days:
        return InsightDecision(True, 1.0, "수급 데이터 부족(판단 생략)")
    f = sum(r["foreign"] for r in recent)
    i = sum(r["institution"] for r in recent)
    txt = f"외국인 {f:+,.0f} / 기관 {i:+,.0f}백만원({days}일)"
    if f < 0 and i < 0:
        if block_dual_sell:
            return InsightDecision(False, 0.0, f"외국인·기관 동반 순매도 {txt}")
        return InsightDecision(True, 0.5, f"외국인·기관 동반 순매도 → 규모 50% {txt}")
    if f > 0 and i > 0:
        return InsightDecision(True, 1.0, f"외국인·기관 동반 순매수 {txt}")
    return InsightDecision(True, 1.0, f"수급 혼조 {txt}")


class TradeInsights:
    """진입 직전 추가 확인. 매수 신호가 난 종목에만 호출되므로 API 호출이 적다."""

    def __init__(self, cfg: dict[str, Any], recorder: Any, client: Any, *, cost_pct: float = 0.25) -> None:
        self.enabled = bool(cfg.get("enabled", True))
        self.flow_enabled = bool(cfg.get("flow_enabled", True))
        self.flow_days = int(cfg.get("flow_days", 3))
        self.flow_block = bool(cfg.get("flow_block_dual_sell", True))
        self.min_strength = float(cfg.get("min_strength", 100))
        self.lookback_days = int(cfg.get("learn_lookback_days", 30))
        self.code_loss_streak = int(cfg.get("code_loss_streak", 2))
        self.code_cooldown_days = int(cfg.get("code_cooldown_days", 5))
        self.daily_loss_streak = int(cfg.get("daily_loss_streak", 3))
        self.kind_min_trades = int(cfg.get("kind_min_trades", 5))
        self.kind_min_pf = float(cfg.get("kind_min_profit_factor", 0.8))
        self.market_enabled = bool(cfg.get("market_enabled", True))
        self.market_indexes = [str(x) for x in cfg.get("market_indexes", ["0001", "1001"])]
        self.market_block_drop = float(cfg.get("market_block_drop_pct", 2.0))
        self.market_half_drop = float(cfg.get("market_half_drop_pct", 1.0))
        self.market_ma_days = int(cfg.get("market_ma_days", 20))
        self.market_below_ma_factor = float(cfg.get("market_below_ma_factor", 0.7))
        self.market_refresh_sec = float(cfg.get("market_refresh_sec", 120))
        self.upper_limit_buffer = float(cfg.get("upper_limit_buffer_pct", 3.0))
        self.max_day_gain = float(cfg.get("max_day_gain_pct", 15.0))
        self._market: tuple[float, str, InsightDecision] | None = None
        self.realtime_strength: Any = None   # Callable[[str], float | None] - 실시간 체결강도 (main 에서 연결)
        validate_cost_pct(cost_pct)
        self.cost_pct = float(cost_pct)
        self.db = recorder
        self.client = client
        self.log = get_logger("insights")
        self._flow_cache: dict[str, tuple[str, InsightDecision]] = {}
        self._stats: tuple[str, int, LearnStats] | None = None

    # ----- 과거 기록 학습 -----
    def stats(self, trade_date: str) -> LearnStats:
        start = (datetime.strptime(trade_date, "%Y%m%d") - timedelta(days=self.lookback_days)).strftime("%Y%m%d")
        execs = self.db.executions_since(start)
        sig = (trade_date, len(execs))
        if self._stats is not None and self._stats[:2] == sig:
            return self._stats[2]
        st = LearnStats(build_round_trips(execs, self.cost_pct))
        self._stats = (trade_date, len(execs), st)
        return st

    def daily_halt(self, trade_date: str) -> str | None:
        """당일 연속 손실 → 신규 매수 중단 사유. 없으면 None."""
        if not self.enabled or self.daily_loss_streak <= 0:
            return None
        today = [t for t in self.stats(trade_date).trips if t.close_date == trade_date]
        n = self.daily_loss_streak
        if len(today) >= n and all(t.pnl < 0 for t in today[-n:]):
            return f"오늘 연속 {n}회 손실 → 당일 신규 매수 중단 (휩쏘 장세 방어)"
        return None

    def learned_check(self, trade_date: str, code: str, kind: str) -> InsightDecision:
        if not self.enabled:
            return InsightDecision()
        st = self.stats(trade_date)
        trips = [t for t in st.trips if t.code == code]
        n = self.code_loss_streak
        if n > 0 and len(trips) >= n and all(t.pnl < 0 for t in trips[-n:]):
            last = datetime.strptime(trips[-1].close_date, "%Y%m%d")
            until = last + timedelta(days=self.code_cooldown_days)
            if datetime.strptime(trade_date, "%Y%m%d") <= until:
                return InsightDecision(False, 0.0, f"최근 {n}회 연속 손실 종목 → {until:%m/%d}까지 매수 쉼")
        kt = st.by_kind(kind)
        if len(kt) >= self.kind_min_trades:
            pf = st.profit_factor(kt)
            if pf is not None and pf < self.kind_min_pf:
                return InsightDecision(True, 0.5, f"{kind} 최근 {len(kt)}회 손익비 {pf:.2f} 부진 → 규모 50%")
        return InsightDecision()

    # ----- 시장 수급 데이터 -----
    def flow_check(self, trade_date: str, code: str) -> InsightDecision:
        if not (self.enabled and self.flow_enabled):
            return InsightDecision()
        cached = self._flow_cache.get(code)
        if cached and cached[0] == trade_date:
            return cached[1]
        try:
            rows = [r for r in self.client.get_investor_flow(code) if r["date"] < trade_date]
        except Exception as exc:  # noqa: BLE001 - 수급 조회 실패는 매매를 막지 않음 (fail-open)
            self.log.debug("%s 수급 조회 실패 → 판단 생략: %s", code, exc)
            return InsightDecision(True, 1.0, "수급 조회 실패(판단 생략)")
        dec = evaluate_flow(rows, self.flow_days, self.flow_block)
        self._flow_cache[code] = (trade_date, dec)
        return dec

    # ----- 시장 전체 흐름 (KOSPI / KOSDAQ 지수) -----
    def market_check(self, trade_date: str, now_mono: float) -> InsightDecision:
        """지수 급락일에는 신규 매수 중단, 약세(20일선 아래)면 규모 축소. 가장 나쁜 지수 기준.
        조회 결과는 market_refresh_sec 동안 재사용 (호출 수 절약)."""
        if not (self.enabled and self.market_enabled and self.market_indexes):
            return InsightDecision()
        if (self._market is not None and self._market[1] == trade_date
                and now_mono - self._market[0] < self.market_refresh_sec):
            return self._market[2]
        start = (datetime.strptime(trade_date, "%Y%m%d")
                 - timedelta(days=int(self.market_ma_days * 1.6) + 15)).strftime("%Y%m%d")
        names = {"0001": "KOSPI", "1001": "KOSDAQ", "2001": "KOSPI200"}
        factor, notes, block = 1.0, [], None
        for idx in self.market_indexes:
            name = names.get(idx, idx)
            try:
                d = self.client.get_index_daily(idx, start, trade_date)
            except Exception as exc:  # noqa: BLE001 - 지수 조회 실패는 매매를 막지 않음 (fail-open)
                self.log.debug("%s 지수 조회 실패 → 판단 생략: %s", name, exc)
                continue
            chg = float(d["change_pct"])
            notes.append(f"{name} {chg:+.2f}%")
            if chg <= -self.market_block_drop:
                block = f"{name} {chg:+.2f}% 급락 → 신규 매수 중단 (기준 -{self.market_block_drop:g}%)"
                break
            if chg <= -self.market_half_drop:
                factor = min(factor, 0.5)
                notes[-1] += " 약세→50%"
            prev = [c for dt, c in d["closes"] if dt < trade_date][-self.market_ma_days:]
            if len(prev) >= self.market_ma_days and float(d["price"]) < sum(prev) / len(prev):
                factor = min(factor, self.market_below_ma_factor)
                notes[-1] += f" {self.market_ma_days}일선 아래"
        dec = (InsightDecision(False, 0.0, block) if block
               else InsightDecision(True, factor, "시장: " + ", ".join(notes) if notes else ""))
        self._market = (now_mono, trade_date, dec)
        return dec

    # ----- 추격 매수 방지 -----
    def chase_check(self, price: float, upper_limit: float, prev_close: float | None) -> InsightDecision:
        if not self.enabled:
            return InsightDecision()
        if upper_limit > 0 and price >= upper_limit * (1 - self.upper_limit_buffer / 100):
            return InsightDecision(False, 0.0, f"상한가 근접({price:,.0f}/{upper_limit:,.0f}) → 추격 매수 금지")
        if prev_close and prev_close > 0 and self.max_day_gain > 0:
            gain = (price / prev_close - 1) * 100
            if gain >= self.max_day_gain:
                return InsightDecision(False, 0.0, f"당일 {gain:+.1f}% 급등 → 추격 매수 금지 (기준 {self.max_day_gain:g}%)")
        return InsightDecision()

    def strength_check(self, code: str) -> InsightDecision:
        if not self.enabled or self.min_strength <= 0:
            return InsightDecision()
        try:
            # 실시간(ws, 비암호화) 값은 '더 보수적으로'만 사용: 약하면 보류, 강하면 HTTPS REST 로 재확인
            rt = self.realtime_strength(code) if self.realtime_strength is not None else None
            if rt is not None and rt < self.min_strength:
                return InsightDecision(False, 0.0, f"체결강도 {rt:.0f} < {self.min_strength:.0f} (매수세 약함)",
                                       retry=True)
            s = self.client.get_trade_strength(code)
        except Exception as exc:  # noqa: BLE001 - fail-open
            self.log.debug("%s 체결강도 조회 실패 → 판단 생략: %s", code, exc)
            return InsightDecision()
        if s is None:
            return InsightDecision()
        if s < self.min_strength:
            return InsightDecision(False, 0.0, f"체결강도 {s:.0f} < {self.min_strength:.0f} (매수세 약함)", retry=True)
        return InsightDecision(True, 1.0, f"체결강도 {s:.0f}")

    def check_entry(self, trade_date: str, code: str, kind: str) -> InsightDecision:
        """학습 → 수급 → 체결강도 순 (API 호출이 없는 것부터). 규모계수는 곱으로 누적."""
        if not self.enabled:
            return InsightDecision()
        factor, notes = 1.0, []
        steps = (lambda: self.learned_check(trade_date, code, kind),
                 lambda: self.flow_check(trade_date, code),
                 lambda: self.strength_check(code))
        for step in steps:
            dec = step()
            if not dec.allow:
                return dec
            factor *= dec.size_factor
            if dec.reason:
                notes.append(dec.reason)
        return InsightDecision(True, factor, " / ".join(notes))

    def summary(self, trade_date: str) -> str:
        st = self.stats(trade_date)
        if not st.trips:
            return f"매매 학습: 최근 {self.lookback_days}일 완료된 매매 없음 (기록이 쌓이면 자동 반영)"
        wins = sum(1 for t in st.trips if t.pnl > 0)
        total = sum(t.pnl for t in st.trips)
        pf = st.profit_factor(st.trips)
        pf_txt = "∞" if pf == float("inf") else ("-" if pf is None else f"{pf:.2f}")
        return (f"매매 학습: 최근 {self.lookback_days}일 {len(st.trips)}회 · 승률 {wins / len(st.trips):.0%} · "
                f"손익비 {pf_txt} · 순손익(비용 차감) {total:+,.0f}원")
