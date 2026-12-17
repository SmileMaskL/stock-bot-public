"""Domestic order submission and durable dispatch boundary for TradingBot."""
from __future__ import annotations

import json
import math
import os
from copy import deepcopy
from datetime import datetime

from kis_api import InvalidOrderError, KISAPIError, OrderUncertainError, krx_tick
from strategy import is_entry_time

AI_MOMENTUM = "AI_MOMENTUM"
TEST_ORDER = "TEST_ORDER"
SUBMITTED, UNCERTAIN, REJECTED, SKIPPED = "SUBMITTED", "UNCERTAIN", "REJECTED", "SKIPPED"


class ReconciliationStatePersistenceError(RuntimeError):
    """Safety-state storage failed; do not publish a clean runner checkpoint."""


def submit(self, trade_date: str, code: str, side: str, qty: int, ref_price: float, reason: str,
           *, limit_price: float | None = None) -> str:
    if side not in ("BUY","SELL") or self._fatal_reconciliation_error is not None:
        return SKIPPED
    paper_window = getattr(self.risk.capital, 'paper_window', None)
    if paper_window is not None and (self.cfg.is_real or getattr(self.client, 'mode', None) != 'virtual'):
        return SKIPPED
    if paper_window is not None and side == 'BUY' and limit_price is None:
        return SKIPPED
    if paper_window is not None and reason == TEST_ORDER:
        return SKIPPED
    if getattr(self.client, "mode", self.cfg.mode) != self.cfg.mode:
        return SKIPPED
    if side == "BUY" and (self._inventory_conflict or
            (limit_price is None and (self.cfg.is_real or
             (reason != TEST_ORDER and self.cfg.strategy.get("bounded_entry_orders", True))))):
        return SKIPPED
    if side == "SELL" and (self.cfg.is_real or not self.manage_external) and reason != TEST_ORDER:
        state = self.db.get_position(code)
        inventory = self._last_holdings.get(code, 0)
        cap = self._sellable_qty(code, {"qty":inventory, "ord_psbl_qty":self._last_sellable.get(code,0)},
                                 state, self.db.open_orders())
        if type(qty) is not int or qty > cap:
            return SKIPPED
    if self.cfg.is_real and reason == TEST_ORDER:
        self.log.error("실전 모드 시험 주문 차단")
        return SKIPPED
    now = self._order_time_for_date(trade_date, self.clock())
    if now is None:
        self.log.warning("주문 의도의 거래일과 현재 한국시간 날짜 불일치 → 주문 생략")
        return SKIPPED
    if not self.risk.is_market_open(now):
        self.log.warning("장 운영시간이 아니므로 주문하지 않음: %s %s", side, code)
        return SKIPPED
    paper_quote = None
    if paper_window is not None and side == 'BUY':
        # Fetch before entering KIS.request's throttled POST boundary. GET
        # requests inside its guard would consume the rate slot and then
        # send POST immediately after a quote, bypassing request spacing.
        try:
            balance = self._sync_balance(trade_date)
            if self.risk.check_daily_loss(trade_date, balance['total_equity']) or self._inventory_conflict:
                return SKIPPED
            paper_quote = deepcopy(self.client.get_paper_orderbook(code))
        except Exception as exc:
            self._paper_state_failure(exc)
            self._handle_error('paper_validation_preflight', exc)
            return SKIPPED
    if side == "BUY" and (not self._running or not is_entry_time(now, self.params)
                          or self.risk.is_kill_switch(trade_date)
                          or (self.market_news is not None and self.market_news.pause_reason(now))
                          or not self._ai_allows(trade_date, code, reason.startswith(AI_MOMENTUM))):
        self.log.info("진입 허용 시간 경과/Kill-Switch/최신 AI 판단 → 매수 생략: %s", code)
        return SKIPPED
    if isinstance(qty, bool) or not isinstance(qty, int) or qty <= 0:
        self.log.warning("주문 수량 0주 이하 → 주문 생략: %s %s %r", side, code, qty)
        return SKIPPED
    if limit_price is not None and (side != 'BUY' or type(limit_price) not in (int,float)
                                   or not math.isfinite(limit_price) or not math.isfinite(ref_price)
                                   or limit_price % krx_tick(limit_price)
                                   or limit_price <= 0 or limit_price > ref_price):
        return SKIPPED
    if side == 'BUY' and self.cfg.raw.get('news_selection',{}).get('enabled'):
        if code not in self._scan_codes(trade_date):
            return SKIPPED
        selection=json.loads(self.db.get_meta('news_selection:'+trade_date) or '{}')
        evidence=next((r.get('evidence',[]) for r in selection.get('candidates',[]) if r['code']==code),[])
        reason += ' / source_commit '+os.getenv('GITHUB_SHA','unknown')
        reason += ' / 뉴스선정 '+selection.get('as_of','unknown')+' DART '+','.join(evidence[:10])
    if side == 'BUY' and self.risk.capital:
        allowed, why = self.risk.capital.allow_entry(trade_date,self.params.take_profit_pct,is_real=self.cfg.is_real)
        if not allowed:
            self.log.info('신규 진입 비용/자본 보호: %s',why)
            return SKIPPED
        equity=self.risk.capital.latest_equity
        budget=min(equity*self.risk.max_position_pct/100,
                   self.risk.capital.position_budget(trade_date,equity,self.risk.max_positions))
        if not math.isfinite(ref_price) or ref_price<=0 or qty*ref_price*(1+self.risk.fee_buffer_pct/100)>budget+1e-6:
            self.log.info('신규 진입 자본 위험 예산 초과')
            return SKIPPED
        reason += ' / capital_guard_v1 (unverified cost assumptions)'
        if paper_window is not None:
            reason += ' / paper_validation_window'
    order_type = 'LIMIT' if limit_price is not None else 'MARKET'
    if side == "BUY" and not self.risk.lock.acquire(code, "BUY"):
        self.log.info("주문 잠금 중 → 중복 매수 차단: %s", code)
        return SKIPPED
    if side == "SELL":
        self.risk.lock.acquire(code, "SELL")  # 청산은 잠금과 무관하게 진행, 잠금만 설정

    # API 호출 전에 주문 의도를 먼저 영속화 → 호출 중 프로세스가 죽어도 재시작 시 체결조회로 대사
    order_id = self.db.record_order(code=code, side=side, qty=qty, price=limit_price if limit_price is not None else ref_price, order_type=order_type,
                                    reason=reason, status="PENDING_SUBMIT", trade_date=trade_date)
    news_observation = {} if side == 'BUY' and self.cfg.raw.get('news_selection',{}).get('enabled') else None
    check = (self._buy_guard(trade_date, code, reason.startswith(AI_MOMENTUM), news_observation) if side == "BUY"
             else self._market_guard)
    prior_dispatch_intent = False

    def current_order_time() -> datetime | None:
        now = self._order_time_for_date(trade_date, self.clock())
        if now is None and prior_dispatch_intent:
            # A previous attempt passed the dispatch boundary. A later
            # date rejection cannot prove that the original order failed.
            raise OrderUncertainError("TRADE_DATE_CHANGED", "이전 전송 시도 후 거래일 변경 - 원래 주문 체결조회 필요")
        return now

    def guard() -> bool:
        nonlocal prior_dispatch_intent
        # 전송 직전 검사 통과 시 '실제 전송 시각'을 영속화 (토큰 발급 대기 61초 등 지연 후 전송돼도
        # 응답 유실 주문을 체결조회 접수시각과 정확히 매칭)
        if current_order_time() is None:
            return False
        try:
            allowed_to_send = check()
        except Exception as exc:
            self._paper_state_failure(exc)
            if current_order_time() is None:
                return False
            if news_observation is not None:
                raise InvalidOrderError("최종 뉴스 검사 근거 생성 실패: 전송 차단") from exc
            raise
        if current_order_time() is None:
            return False
        if not allowed_to_send:
            return False
        if side == 'BUY' and self.risk.capital:
            try:
                allowed, _ = self.risk.capital.allow_entry(trade_date,self.params.take_profit_pct,
                    is_real=self.cfg.is_real,exclude_order_id=order_id)
            except Exception:
                if current_order_time() is None:
                    return False
                raise
            if current_order_time() is None:
                return False
            if not allowed:
                return False
        sent_at = current_order_time()
        if sent_at is None:
            return False
        try:
            if paper_window is not None and side == 'BUY':
                # Reserve the whole intent and dispatch/news evidence in one
                # committed transaction. An outer uncommitted caller cannot send.
                if self.db.in_transaction:
                    raise ValueError('Uncommitted outer paper validation transaction')
                def reserve_paper_intent():
                    if not paper_window.reserve(order_id, code, qty, limit_price, trade_date,
                                                paper_quote, sent_at):
                        raise ValueError('Paper validation reservation rejected')
                    return True
                if news_observation is not None:
                    self.db.record_order_news_guard(order_id, sent_at, news_observation,
                                                    before_journal=reserve_paper_intent)
                else:
                    with self.db.transaction():
                        reserve_paper_intent()
                        self.db.mark_order_sent(order_id, sent_at)
                if self.db.in_transaction:
                    raise ValueError('Paper validation reservation not committed')
            elif news_observation is not None:
                self.db.record_order_news_guard(order_id, sent_at, news_observation)
            else:
                self.db.mark_order_sent(order_id, sent_at)
        except Exception as exc:  # noqa: BLE001 - 대사 근거를 저장하지 못하면 전송 금지
            self._paper_state_failure(exc)
            if paper_window is not None and not isinstance(exc, self.risk.capital.validation_error_types):
                self._paper_state_failure(exc, force=True)
            if paper_window is not None and prior_dispatch_intent:
                raise OrderUncertainError('PAPER_WINDOW_JOURNAL', 'Prior paper dispatch requires reconciliation') from exc
            if current_order_time() is None:
                return False
            raise InvalidOrderError("주문 전송 시각/검사 근거 DB 기록 실패: 전송 차단") from exc
        if current_order_time() is None:
            return False
        if paper_window is not None and side == 'BUY':
            final_time = current_order_time()
            try:
                quoted = datetime.fromisoformat(paper_quote['observed_at'])
                fresh = quoted.tzinfo is not None and 0 <= (final_time-quoted).total_seconds() <= 5
                allowed, _ = paper_window.entry_allowed(trade_date, exclude_order_id=order_id, now=final_time)
                if (not fresh or not allowed or self.cfg.mode != 'virtual'
                        or getattr(self.client, 'mode', None) != 'virtual'):
                    if prior_dispatch_intent:
                        raise OrderUncertainError('PAPER_WINDOW_EXPIRED', 'Prior paper dispatch requires reconciliation')
                    return False
            except (TypeError, ValueError, KeyError):
                if prior_dispatch_intent:
                    raise OrderUncertainError('PAPER_WINDOW_QUOTE', 'Prior paper dispatch requires reconciliation')
                return False
        prior_dispatch_intent = True
        return True

    def record_uncertain(exc: Exception) -> str:
        # PENDING_SUBMIT remains recoverable if storage is still unavailable.
        # Never release the lock or retry the broker request on a journal error.
        self._paper_state_failure(exc)
        try:
            self.db.update_order(order_id, status="UNCERTAIN", message=f"{type(exc).__name__}: {exc}"[:200])
        except Exception as storage_exc:
            self._handle_error("order_journal", storage_exc, extra="미확정 주문 잠금 유지; DB 복구 후 대사 필요")
        self._handle_error("place_order", exc, extra=f"{side} {code} {qty}주 - 체결조회로 확인 예정")
        return UNCERTAIN

    try:
        kwargs = {'price':limit_price} if limit_price is not None else {}
        res = self.client.place_order(code, side, qty, order_type=order_type, guard=guard, **kwargs)
    except ReconciliationStatePersistenceError:
        raise
    except OrderUncertainError as exc:
        return record_uncertain(exc)
    except (KISAPIError, InvalidOrderError) as exc:
        try:
            self.db.update_order(order_id, status="REJECTED", message=str(exc))
        except Exception as storage_exc:
            return record_uncertain(storage_exc)
        self.risk.lock.release(code)
        self._handle_error("place_order", exc, extra=f"{side} {code} {qty}주")
        return REJECTED
    except Exception as exc:  # noqa: BLE001 - 예상 못한 오류: 접수 여부 불확실 → 잠금 유지, 다른 종목 청산은 계속
        self._paper_state_failure(exc)
        return record_uncertain(exc)
    try:
        with self.db.transaction():
            self.db.set_order_number(order_id, res["odno"], res["org_no"])
            self.db.update_order(order_id, status="SUBMITTED", message=res["message"])
    except Exception as exc:
        return record_uncertain(exc)
    side_kr = "매수" if side == "BUY" else "매도"
    label = f'지정가 {limit_price:,.0f}원' if limit_price is not None else '시장가'
    msg = f"[주문] {side_kr} {code} {qty}주 {label} (기준가 {ref_price:,.0f}원, {reason}) 주문번호 {res['odno']}"
    self.log.info(msg)
    self.notifier.trade(msg)
    return SUBMITTED
