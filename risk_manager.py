"""리스크 관리: Kill-Switch, 자금 배분, 주문 잠금(중복 주문 차단), 장 운영시간 엄수."""
from __future__ import annotations

import math
import threading
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from functools import lru_cache
from typing import Any, Iterable
from zoneinfo import ZoneInfo

import holidays

from logger import TradeRecorder, get_logger
from capital_guard import CapitalGuard
import paper_profile as profile
from portfolio_budget import Holding, ledger_budget
import time as monotonic_clock

KST = ZoneInfo("Asia/Seoul")


def _hhmm(value: str | time) -> time:
    if isinstance(value, time):
        return value
    hh, mm = str(value).split(":")
    return time(int(hh), int(mm))


@lru_cache(maxsize=16)
def _kr_holidays(year: int) -> frozenset[date]:
    days = set(holidays.KR(years=year).keys())
    days.add(date(year, 5, 1))    # 근로자의 날 (KRX 휴장)
    year_end = date(year, 12, 31)
    while year_end.weekday() >= 5 or year_end in days:
        year_end -= timedelta(days=1)
    days.add(year_end)  # 연말 마지막 영업일 (12/31이 주말이면 앞당김)
    return frozenset(days)


class OrderLock:
    """종목별 주문 잠금. 보유 중/미체결 주문이 있는 종목의 중복 주문을 차단."""

    def __init__(self) -> None:
        self._locked: dict[str, str] = {}
        self._mutex = threading.Lock()

    def acquire(self, code: str, reason: str = "order") -> bool:
        with self._mutex:
            if code in self._locked:
                return False
            self._locked[code] = reason
            return True

    def release(self, code: str) -> None:
        with self._mutex:
            self._locked.pop(code, None)

    def is_locked(self, code: str) -> bool:
        with self._mutex:
            return code in self._locked

    def locked_codes(self) -> set[str]:
        with self._mutex:
            return set(self._locked)

    def sync(self, pending_codes: Iterable[str]) -> None:
        """미체결 주문 기준으로 잠금을 재구성 (재시작/외부 체결 대비)."""
        with self._mutex:
            self._locked = {c: "pending" for c in pending_codes}


@dataclass
class SizingResult:
    qty: int
    reason: str
    budget: float = 0.0


class RiskManager:
    def __init__(self, risk_cfg: dict[str, Any], market_cfg: dict[str, Any], recorder: TradeRecorder,
                 strategy_cfg: dict[str, Any] | None = None) -> None:
        self.cfg = risk_cfg
        self.recorder = recorder
        self.log = get_logger("risk")
        self.daily_loss_limit_pct = float(risk_cfg.get("daily_loss_limit_pct", profile.TARGET_PCT))
        self.max_position_pct = float(risk_cfg.get("max_position_pct", profile.POSITION_PCT))
        self.max_positions = int(risk_cfg.get("max_positions", profile.MAX_SYMBOLS))
        self.fee_buffer_pct = float(risk_cfg.get("fee_buffer_pct", profile.BUY_BUFFER))
        self.open_time = _hhmm(market_cfg.get("open_time", "09:00"))
        self.close_time = _hhmm(market_cfg.get("close_time", "15:20"))          # 봇 주문 중단
        self.exchange_close = _hhmm(market_cfg.get("exchange_close_time", "15:30"))  # 거래소 정규장 마감
        self.extra_holidays = {datetime.strptime(str(d), "%Y-%m-%d").date()
                               for d in (market_cfg.get("extra_holidays") or [])}
        self.max_entries_per_day = int((strategy_cfg or {}).get("max_entries_per_code_per_day", 1))
        policy=risk_cfg.get('capital_protection') or {}
        self.capital=CapitalGuard(policy,recorder) if policy.get('enabled') else None
        self.lock = OrderLock()
        self._portfolio = None

    def observe_portfolio(self, day, balance, *, healthy):
        self._portfolio = None
        if not healthy or not self.capital:
            return
        holdings = tuple(Holding(h["code"],h["qty"],h["avg_price"],h["current_price"],h["current_price"])
                         for h in balance["holdings"])
        self._portfolio = (day,balance["total_equity"],holdings,monotonic_clock.monotonic())

    def portfolio_limit(self, day, equity, *, code=None, exclude=None):
        cap = self.capital
        ceiling = cap.position_budget(day,equity,self.max_positions)
        if not self.cfg.get("capital_protection",{}).get("enabled"):
            return ceiling  # historical fixtures
        if getattr(cap,"paper_window",None) is not None:
            # The separately approved one-entry window already reserves its entire
            # budget on dispatch. Never expand it using general-account capacity.
            return ceiling
        if (not self._portfolio or not 0 <= monotonic_clock.monotonic()-self._portfolio[3] <= 60
                or cap.latest_equity != equity or self.is_kill_switch(day)):
            return 0.
        return min(ceiling,ledger_budget(self.recorder,self._portfolio,day,equity,cap,
                                         self.max_positions,code=code,exclude=exclude))

    # ------------------------------------------------------------------
    # 장 운영 시간
    # ------------------------------------------------------------------
    def is_trading_day(self, d: date) -> bool:
        if d.weekday() >= 5:
            return False
        if d in self.extra_holidays:
            return False
        return d not in _kr_holidays(d.year)

    def is_market_open(self, now: datetime) -> bool:
        if now.tzinfo is None:
            now = now.replace(tzinfo=KST)
        now = now.astimezone(KST)
        # 현재 주문 API/시장가 전략은 국내 정규장 전용. 설정만으로 NXT/야간 주문을 열지 않는다.
        return (self.is_trading_day(now.date())
                and time(9) <= now.time() < time(15, 20)
                and self.open_time <= now.time() < self.close_time)

    # ------------------------------------------------------------------
    # 일일 손실 한도 (Kill-Switch)
    # ------------------------------------------------------------------
    def init_day(self, trade_date: str, equity: float) -> float:
        state = self.recorder.get_daily_state(trade_date)
        if state.get("start_equity") is None and equity > 0:
            self.recorder.set_start_equity(trade_date, equity)
            self.log.info("[%s] 당일 시작 평가금액 기록: %.0f원", trade_date, equity)
            return equity
        return float(state.get("start_equity") or equity)

    def is_kill_switch(self, trade_date: str) -> bool:
        state = self.recorder.get_daily_state(trade_date)
        window = getattr(self.capital, 'paper_window', None)
        if window is not None:
            if not window.protection_allows(trade_date):
                return True
            if state.get('kill_switch'):
                return not window.overrides_original_halt(trade_date, state.get('kill_reason'))
        return bool(state.get("kill_switch"))

    def check_daily_loss(self, trade_date: str, equity: float) -> bool:
        """한도 도달 시 Kill-Switch 를 DB 에 영구 기록하고 True 반환 (이미 발동된 경우도 True)."""
        if self.capital and self.capital.observe(trade_date,equity):
            return True
        if getattr(self.capital, 'paper_window', None) is not None:
            # The wrapper already checked the preserved historical reason and
            # the separate approval-scoped loss budget; never clear daily_state.
            return self.is_kill_switch(trade_date)
        state = self.recorder.get_daily_state(trade_date)
        if state.get("kill_switch"):
            return True
        start = state.get("start_equity")
        if not start or start <= 0 or equity <= 0:
            return False
        loss_pct = (equity / float(start) - 1) * 100
        if equity <= float(start) * (1 - self.daily_loss_limit_pct / 100) + 1e-6:
            reason = f"일일 손실 {loss_pct:.2f}% (한도 -{self.daily_loss_limit_pct}%)"
            self.recorder.set_kill_switch(trade_date, reason)
            self.log.critical("KILL-SWITCH 발동: %s", reason)
            return True
        return False

    # ------------------------------------------------------------------
    # 자금 배분
    # ------------------------------------------------------------------
    def calc_buy_qty(self, price: float, total_equity: float, orderable_cash: float) -> SizingResult:
        if price is None or price <= 0 or not math.isfinite(price):
            return SizingResult(0, "가격 정보 없음")
        if total_equity <= 0:
            return SizingResult(0, "평가금액 0원")
        if orderable_cash <= 0:
            return SizingResult(0, "주문가능금액 부족(0원)")
        budget = min(total_equity * self.max_position_pct / 100.0, orderable_cash)
        if self.capital:
            if self.capital.latest_equity is None:
                return SizingResult(0, 'Capital observation unavailable')
            budget=min(budget,self.portfolio_limit(self.capital.day,total_equity))
        if "session_entry_ceiling_krw" in self.cfg:
            budget = min(budget, self.cfg["session_entry_ceiling_krw"])
        unit_cost = price * (1 + max(0.0, self.fee_buffer_pct) / 100.0)
        if unit_cost <= 0 or not math.isfinite(unit_cost) or not math.isfinite(budget):
            return SizingResult(0, "수량 계산 불가(비정상 값)")
        qty = int(budget // unit_cost)
        if qty <= 0:
            return SizingResult(0, f"예수금 부족(예산 {budget:,.0f}원 < 1주 {unit_cost:,.0f}원)", budget)
        return SizingResult(qty, "ok", budget)

    # ------------------------------------------------------------------
    # 매수 가능 여부 종합 판단
    # ------------------------------------------------------------------
    def can_buy(self, code: str, *, trade_date: str, holding_codes: set[str], pending_codes: set[str],
                num_positions: int) -> tuple[bool, str]:
        if self.is_kill_switch(trade_date):
            return False, "Kill-Switch 발동 상태"
        if code in holding_codes:
            return False, "이미 보유 중"
        if code in pending_codes or self.lock.is_locked(code):
            return False, "미체결 주문/주문 잠금 상태"
        if num_positions >= self.max_positions:
            return False, f"최대 보유 종목 수 도달({self.max_positions})"
        if self.max_entries_per_day > 0 and self.recorder.count_entries(code, trade_date) >= self.max_entries_per_day:
            return False, "당일 진입 횟수 초과"
        return True, "ok"
