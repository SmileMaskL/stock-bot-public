"""NXT(대체거래소)·미국 주식 수동 주문 계획/실행.

자동매매 루프(main.py)와 분리된 모듈이다. 사람이 order_cli.py 로 한 건씩 실행하는 주문만 다룬다.
- 주문 전 검증: 설정 사용 여부, 세션, 휴장일, MODE 지원 여부, 지정가 필수, 호가단위, 1회 주문 한도, 현재가 대비 가격 범위
- 전송 직전 세션 재확인(guard) → 세션이 바뀌었으면 보내지 않는다
- 모든 시도는 logs/manual_orders.jsonl 에 남긴다(계좌번호·키는 기록하지 않음)
- trades.db 는 건드리지 않는다. 국내(NXT) 매수분은 다음 정규장부터 봇이 '외부 보유 종목'으로 인식한다
  (risk.manage_external_holdings: true 이면 봇의 손절/청산 규칙이 적용됨).
"""
from __future__ import annotations

import json
import math
from dataclasses import asdict, dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable

from kis_api import US_EXCHANGES, KISClient, _us_price_str, _validate_code, _validate_qty, _validate_symbol, krx_tick
from market_sessions import (KST, NXT_MAIN, US_ORDER_SESSIONS, kr_session, us_reference_session, us_trading_day)

NXT_SESSION_MAP = {"nxt_pre": "pre", "regular": "main", "nxt_after": "after"}


class OrderRejected(Exception):
    """주문 전 검증 실패. 서버로 아무것도 보내지 않았다."""


@dataclass(frozen=True)
class OrderPlan:
    market: str          # "US" / "NXT"
    symbol: str
    side: str            # BUY / SELL
    qty: int
    price: float         # 지정가
    exchange: str        # US: NASD/NYSE/AMEX, 국내: NXT/SOR
    session: str         # US: overnight/pre_market/regular/after_market, 국내: pre/main/after
    daytime: bool        # 미국 주간(야간 세션) 주문 API 사용 여부
    currency: str
    notional: float
    quote: float | None
    warnings: tuple[str, ...] = ()

    def describe(self) -> str:
        unit = "USD" if self.currency == "USD" else "원"
        px = f"{self.price:,.4f}".rstrip("0").rstrip(".") if self.currency == "USD" else f"{self.price:,.0f}"
        amt = f"{self.notional:,.2f}" if self.currency == "USD" else f"{self.notional:,.0f}"
        q = "미확인" if self.quote is None else (f"{self.quote:,.2f}" if self.currency == "USD" else f"{self.quote:,.0f}")
        return (f"[{self.market}] {self.side} {self.symbol} {self.qty}주 지정가 {px} {unit} "
                f"(주문금액 {amt} {unit}, 현재가 {q}) · 거래소 {self.exchange} · 세션 {self.session}"
                + (" · 주간주문 API" if self.daytime else ""))


def _side(side: str) -> str:
    s = str(side).upper()
    if s not in ("BUY", "SELL"):
        raise OrderRejected(f"매매 구분은 buy/sell: {side!r}")
    return s


def _aware(now: datetime) -> datetime:
    if now.tzinfo is None:
        raise OrderRejected("시간대 정보가 없는 시각으로는 세션을 판정할 수 없습니다.")
    return now


def _check_band(price: float, quote: float | None, band_pct: float, require_quote: bool) -> list[str]:
    if quote is None or quote <= 0:
        if require_quote:
            raise OrderRejected("현재가를 확인하지 못해 가격 보호 범위를 검사할 수 없습니다 → 주문 중단.")
        return ["현재가 미확인: 가격 보호 범위 검사를 건너뜀(실제 전송 시에는 필수)"]
    diff = abs(price - quote) / quote * 100
    if diff > band_pct:
        raise OrderRejected(f"지정가가 현재가 대비 {diff:.2f}% 벗어남(허용 ±{band_pct}%). 가격을 다시 확인하세요.")
    return []


def plan_us_order(cfg: Any, now: datetime, symbol: str, side: str, qty: int, price: float,
                  exchange: str = "NASD", quote: float | None = None, *, require_quote: bool = False) -> OrderPlan:
    us = cfg.us
    if not us["enabled"]:
        raise OrderRejected("미국 주식 주문이 꺼져 있습니다(config.yaml 의 us.enabled: true 로 켜세요).")
    side = _side(side)
    try:
        symbol = _validate_symbol(symbol)
        _validate_qty(qty)
        _us_price_str(price)
    except ValueError as exc:
        raise OrderRejected(str(exc)) from exc
    exchange = str(exchange).upper()
    if exchange not in US_EXCHANGES or exchange not in us["exchanges"]:
        raise OrderRejected(f"허용되지 않은 거래소: {exchange} (us.exchanges: {us['exchanges']})")
    if us["symbols"] and symbol not in us["symbols"]:
        raise OrderRejected(f"{symbol} 은(는) us.symbols 허용 목록에 없습니다.")
    session, trade_date = us_reference_session(_aware(now))
    if session not in US_ORDER_SESSIONS:
        raise OrderRejected(f"지금은 미국 주문 가능 세션이 아닙니다(현재: {session}, 미국 거래일 {trade_date}).")
    if session not in us["sessions"]:
        raise OrderRejected(f"현재 세션({session})은 us.sessions 에서 허용되지 않았습니다: {us['sessions']}")
    warnings: list[str] = []
    open_day = us_trading_day(trade_date)
    if open_day is False:
        raise OrderRejected(f"미국 거래일 {trade_date} 은(는) 휴장일입니다.")
    if open_day is None:
        warnings.append("미국 휴장일 달력을 확인하지 못함: 거래소 공지로 당일 개장 여부를 직접 확인하세요.")
    daytime = session == "overnight"
    if daytime and cfg.mode != "real":
        raise OrderRejected("미국 야간(주간거래) 주문은 모의투자에서 지원되지 않습니다.")
    if daytime:
        warnings.append("야간 세션은 유동성이 낮아 호가 차이가 클 수 있습니다. 증권사의 야간 세션 지원 범위는 주문 응답으로 확인됩니다.")
    notional = qty * price
    if notional > float(us["max_order_usd"]):
        raise OrderRejected(f"주문금액 {notional:,.2f} USD 가 1회 한도(us.max_order_usd={us['max_order_usd']})를 초과합니다.")
    warnings += _check_band(price, quote, float(us["price_band_pct"]), require_quote)
    return OrderPlan("US", symbol, side, qty, float(price), exchange, session, daytime, "USD", notional, quote,
                     tuple(warnings))


def plan_nxt_order(cfg: Any, now: datetime, code: str, side: str, qty: int, price: float, route: str | None = None,
                   quote: float | None = None, *, is_trading_day: Callable[[date], bool] | None = None,
                   require_quote: bool = False) -> OrderPlan:
    nxt = cfg.nxt
    if not nxt["enabled"]:
        raise OrderRejected("NXT 주문이 꺼져 있습니다(config.yaml 의 nxt.enabled: true, 실전투자 전용).")
    if cfg.mode != "real":
        raise OrderRejected("NXT/SOR 주문은 모의투자에서 지원되지 않습니다.")
    side = _side(side)
    try:
        _validate_code(code)
        _validate_qty(qty)
    except ValueError as exc:
        raise OrderRejected(str(exc)) from exc
    route = str(route or nxt["route"]).upper()
    if route not in ("NXT", "SOR"):
        raise OrderRejected(f"주문 경로는 NXT 또는 SOR: {route!r}")
    local = _aware(now).astimezone(KST)
    if is_trading_day is not None and not is_trading_day(local.date()):
        raise OrderRejected(f"{local:%Y-%m-%d} 은(는) 국내 휴장일입니다.")
    session = NXT_SESSION_MAP.get(kr_session(local))
    if session is None or (session == "main" and local.time() < NXT_MAIN[0]):
        raise OrderRejected(f"지금은 NXT 주문 가능 시간이 아닙니다({local:%H:%M:%S} KST). "
                            "프리 08:00~08:50 / 메인 09:00:30~15:20 / 애프터 15:40~20:00")
    if session not in nxt["sessions"]:
        raise OrderRejected(f"현재 세션({session})은 nxt.sessions 에서 허용되지 않았습니다: {nxt['sessions']}")
    if route == "SOR" and session != "main":
        raise OrderRejected("SOR(최선집행)은 메인마켓 시간에만 사용할 수 있습니다. 프리/애프터마켓은 NXT 로 지정하세요.")
    if isinstance(price, bool) or not isinstance(price, (int, float)) or not math.isfinite(price) or price <= 0:
        raise OrderRejected("NXT 주문은 지정가가 필요합니다(프리/애프터마켓은 지정가만 가능).")
    if price != int(price) or int(price) % krx_tick(price) != 0:
        raise OrderRejected(f"호가단위 오류: {price:,.0f}원대는 {krx_tick(price)}원 단위로 주문해야 합니다.")
    notional = qty * price
    if notional > float(nxt["max_order_krw"]):
        raise OrderRejected(f"주문금액 {notional:,.0f}원이 1회 한도(nxt.max_order_krw={nxt['max_order_krw']:,.0f})를 초과합니다.")
    warnings = _check_band(price, quote, float(nxt["price_band_pct"]), require_quote)
    if session != "main":
        warnings.append("프리/애프터마켓은 거래량이 적어 체결이 안 되거나 호가 차이가 클 수 있습니다. 모든 종목이 NXT 거래 대상은 아닙니다.")
    return OrderPlan("NXT", code, side, qty, float(price), route, session, False, "KRW", notional, quote,
                     tuple(warnings))


def execute(plan: OrderPlan, client: KISClient, clock: Callable[[], datetime]) -> dict[str, Any]:
    """계획대로 1회 전송. 전송 직전 세션이 계획 시점과 같은지 다시 확인한다(달라졌으면 OrderBlockedError)."""
    if plan.market == "US":
        guard = lambda: us_reference_session(clock())[0] == plan.session  # noqa: E731
        return client.place_us_order(plan.symbol, plan.side, plan.qty, plan.price, plan.exchange,
                                     daytime=plan.daytime, guard=guard)
    if plan.market == "NXT":
        guard = lambda: NXT_SESSION_MAP.get(kr_session(clock())) == plan.session  # noqa: E731
        return client.place_order(plan.symbol, plan.side, plan.qty, plan.price, "LIMIT", guard=guard,
                                  exchange=plan.exchange)
    raise OrderRejected(f"알 수 없는 시장: {plan.market!r}")


def audit(log_dir: Path, now: datetime, action: str, plan: OrderPlan | None = None, **extra: Any) -> None:
    """수동 주문 감사 로그(JSONL). 기록 실패는 주문 흐름을 막지 않는다."""
    rec: dict[str, Any] = {"time": now.isoformat(timespec="seconds"), "action": action}
    if plan is not None:
        rec["plan"] = asdict(plan)
    rec.update(extra)
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        with open(log_dir / "manual_orders.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
    except OSError:
        pass
