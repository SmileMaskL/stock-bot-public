"""Domestic order submission and durable dispatch boundary for TradingBot."""
from __future__ import annotations

import json
import math
import os
from copy import deepcopy
from contextlib import nullcontext
from dataclasses import dataclass
from typing import Any, Callable
from datetime import datetime

from kis_api import InvalidOrderError, KISAPIError, OrderUncertainError, krx_tick
from strategy import is_entry_time

AI_MOMENTUM = "AI_MOMENTUM"
TEST_ORDER = "TEST_ORDER"
SUBMITTED, UNCERTAIN, REJECTED, SKIPPED = "SUBMITTED", "UNCERTAIN", "REJECTED", "SKIPPED"


class ReconciliationStatePersistenceError(RuntimeError):
    """Safety-state storage failed; do not publish a clean runner checkpoint."""


@dataclass(frozen=True, slots=True)
class OrderContext:
    cfg: Any
    db: Any
    risk: Any
    client: Any
    log: Any
    notifier: Any
    params: Any
    market_news: Any
    clock: Callable
    fatal_error: Callable
    inventory_conflict: Callable
    running: Callable
    sell_authority: Callable
    order_time: Callable
    sync_balance: Callable
    state_failure: Callable
    handle_error: Callable
    ai_allows: Callable
    scan_codes: Callable
    buy_guard: Callable
    market_guard: Callable


def submit(ctx: OrderContext, trade_date: str, code: str, side: str, qty: int, ref_price: float, reason: str,
           *, limit_price: float | None = None) -> str:
    if side not in ("BUY","SELL") or ctx.fatal_error() is not None:
        return SKIPPED
    paper_window = getattr(ctx.risk.capital, 'paper_window', None)
    if paper_window is not None and (ctx.cfg.is_real or getattr(ctx.client, 'mode', None) != 'virtual'):
        return SKIPPED
    if paper_window is not None and side == 'BUY' and limit_price is None:
        return SKIPPED
    if paper_window is not None and reason == TEST_ORDER:
        return SKIPPED
    if getattr(ctx.client, "mode", ctx.cfg.mode) != ctx.cfg.mode:
        return SKIPPED
    if side == "BUY" and (ctx.inventory_conflict() or
            (limit_price is None and (ctx.cfg.is_real or
             (reason != TEST_ORDER and ctx.cfg.strategy.get("bounded_entry_orders", True))))):
        return SKIPPED
    permit = None
    if side == "SELL" and reason != TEST_ORDER:
        permit = ctx.sell_authority(trade_date, code, reason)
        if type(qty) is not int or qty > permit.quantity:
            return SKIPPED
    if ctx.cfg.is_real and reason == TEST_ORDER:
        ctx.log.error("실전 모드 시험 주문 차단")
        return SKIPPED
    now = ctx.order_time(trade_date, ctx.clock())
    if now is None:
        ctx.log.warning("주문 의도의 거래일과 현재 한국시간 날짜 불일치 → 주문 생략")
        return SKIPPED
    if not ctx.risk.is_market_open(now):
        ctx.log.warning("장 운영시간이 아니므로 주문하지 않음: %s %s", side, code)
        return SKIPPED
    paper_quote = None
    if paper_window is not None and side == 'BUY':
        # Fetch before entering KIS.request's throttled POST boundary. GET
        # requests inside its guard would consume the rate slot and then
        # send POST immediately after a quote, bypassing request spacing.
        try:
            balance = ctx.sync_balance(trade_date)
            if ctx.risk.check_daily_loss(trade_date, balance['total_equity']) or ctx.inventory_conflict():
                return SKIPPED
            paper_quote = deepcopy(ctx.client.get_paper_orderbook(code))
        except Exception as exc:
            ctx.state_failure(exc)
            ctx.handle_error('paper_validation_preflight', exc)
            return SKIPPED
    if side == "BUY" and (not ctx.running() or not is_entry_time(now, ctx.params)
                          or ctx.risk.is_kill_switch(trade_date)
                          or (ctx.market_news is not None and ctx.market_news.pause_reason(now))
                          or not ctx.ai_allows(trade_date, code, reason.startswith(AI_MOMENTUM))):
        ctx.log.info("진입 허용 시간 경과/Kill-Switch/최신 AI 판단 → 매수 생략: %s", code)
        return SKIPPED
    if isinstance(qty, bool) or not isinstance(qty, int) or qty <= 0:
        ctx.log.warning("주문 수량 0주 이하 → 주문 생략: %s %s %r", side, code, qty)
        return SKIPPED
    if limit_price is not None and (side != 'BUY' or type(limit_price) not in (int,float)
                                   or not math.isfinite(limit_price) or not math.isfinite(ref_price)
                                   or limit_price % krx_tick(limit_price)
                                   or limit_price <= 0 or limit_price > ref_price):
        return SKIPPED
    if side == 'BUY' and ctx.cfg.raw.get('news_selection',{}).get('enabled'):
        if code not in ctx.scan_codes(trade_date):
            return SKIPPED
        selection=json.loads(ctx.db.get_meta('news_selection:'+trade_date) or '{}')
        evidence=next((r.get('evidence',[]) for r in selection.get('candidates',[]) if r['code']==code),[])
        reason += ' / source_commit '+os.getenv('GITHUB_SHA','unknown')
        reason += ' / 뉴스선정 '+selection.get('as_of','unknown')+' DART '+','.join(evidence[:10])
    if side == 'BUY' and ctx.risk.capital:
        allowed, why = ctx.risk.capital.allow_entry(trade_date,ctx.params.take_profit_pct,is_real=ctx.cfg.is_real)
        if not allowed:
            ctx.log.info('신규 진입 비용/자본 보호: %s',why)
            return SKIPPED
        equity=ctx.risk.capital.latest_equity
        budget=min(equity*ctx.risk.max_position_pct/100,
                   ctx.risk.portfolio_limit(trade_date,equity,code=code))
        if not math.isfinite(ref_price) or ref_price<=0 or qty*ref_price*(1+ctx.risk.fee_buffer_pct/100)>budget+1e-6:
            ctx.log.info('신규 진입 자본 위험 예산 초과')
            return SKIPPED
        reason += ' / capital_guard_v1 (unverified cost assumptions)'
        if paper_window is not None:
            reason += ' / paper_validation_window'
    order_type = 'LIMIT' if limit_price is not None else 'MARKET'
    if side == "BUY" and not ctx.risk.lock.acquire(code, "BUY"):
        ctx.log.info("주문 잠금 중 → 중복 매수 차단: %s", code)
        return SKIPPED
    if side == "SELL":
        ctx.risk.lock.acquire(code, "SELL")  # 청산은 잠금과 무관하게 진행, 잠금만 설정

    # API 호출 전에 주문 의도를 먼저 영속화 → 호출 중 프로세스가 죽어도 재시작 시 체결조회로 대사
    grouped = (side == "BUY" and ctx.risk.capital is not None and paper_window is None
               and ctx.cfg.risk.get("capital_protection",{}).get("enabled") is True)

    intent_scope = ctx.db.get_meta('account') if grouped else None

    def room(exclude=None):
        current = ctx.risk.capital.latest_equity
        if not current or ctx.inventory_conflict() or ctx.db.get_meta("account") != intent_scope:
            return False
        if exclude is not None:
            pending = [row for row in ctx.db.open_orders() if row["id"] == exclude]
            expected = (trade_date, code, "BUY", qty, 0, "PENDING_SUBMIT", order_type,
                        limit_price if limit_price is not None else ref_price)
            if len(pending) != 1 or tuple(pending[0][k] for k in
                    ("trade_date","code","side","qty","filled_qty","status","order_type","price")) != expected:
                return False
        budget = min(current*ctx.risk.max_position_pct/100,
                     ctx.risk.portfolio_limit(trade_date,current,code=code,exclude=exclude))
        return qty*ref_price*(1+ctx.risk.fee_buffer_pct/100) <= budget+1e-6

    if grouped and ctx.db.in_transaction:
        ctx.risk.lock.release(code)
        return SKIPPED
    journal = grouped or bool(ctx.db.get_meta('account'))
    with (ctx.db.transaction() if journal else nullcontext()):
        # BEGIN IMMEDIATE serializes the last check and reservation across connections.
        if grouped and not room():
            ctx.risk.lock.release(code)
            return SKIPPED
        order_id = ctx.db.record_order(code=code, side=side, qty=qty,
            price=limit_price if limit_price is not None else ref_price, order_type=order_type,
            reason=reason, status="PENDING_SUBMIT", trade_date=trade_date)
        if ctx.cfg.mode == "virtual":
            from runtime_evidence import bind_order_context
            bind_order_context(ctx.db,ctx.cfg,trade_date,order_id)
    news_observation = {} if side == 'BUY' and ctx.cfg.raw.get('news_selection',{}).get('enabled') else None
    check = (ctx.buy_guard(trade_date, code, reason.startswith(AI_MOMENTUM), news_observation) if side == "BUY"
             else ctx.market_guard)
    prior_dispatch_intent = False

    def current_order_time() -> datetime | None:
        now = ctx.order_time(trade_date, ctx.clock())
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
            ctx.state_failure(exc)
            if current_order_time() is None:
                return False
            if news_observation is not None:
                raise InvalidOrderError("최종 뉴스 검사 근거 생성 실패: 전송 차단") from exc
            raise
        if current_order_time() is None:
            return False
        if not allowed_to_send:
            return False
        if permit is not None and not permit.recheck(order_id):
            if prior_dispatch_intent:
                raise OrderUncertainError("SELL_PROOF_EXPIRED", "매도 재전송 전 잔고 확인 필요")
            return False
        if side == 'BUY' and ctx.risk.capital:
            try:
                allowed, _ = ctx.risk.capital.allow_entry(trade_date,ctx.params.take_profit_pct,
                    is_real=ctx.cfg.is_real,exclude_order_id=order_id)
            except Exception:
                if current_order_time() is None:
                    return False
                raise
            if current_order_time() is None:
                return False
            if not allowed:
                return False
        if grouped and not room(order_id):
            if prior_dispatch_intent:
                raise OrderUncertainError("BUDGET_CHANGED","재전송 전 포트폴리오 재대사 필요")
            return False
        sent_at = current_order_time()
        if sent_at is None:
            return False
        try:
            if paper_window is not None and side == 'BUY':
                # Reserve the whole intent and dispatch/news evidence in one
                # committed transaction. An outer uncommitted caller cannot send.
                if ctx.db.in_transaction:
                    raise ValueError('Uncommitted outer paper validation transaction')
                def reserve_paper_intent():
                    if not paper_window.reserve(order_id, code, qty, limit_price, trade_date,
                                                paper_quote, sent_at):
                        raise ValueError('Paper validation reservation rejected')
                    return True
                if news_observation is not None:
                    ctx.db.record_order_news_guard(order_id, sent_at, news_observation,
                                                    before_journal=reserve_paper_intent)
                else:
                    with ctx.db.transaction():
                        reserve_paper_intent()
                        ctx.db.mark_order_sent(order_id, sent_at)
                if ctx.db.in_transaction:
                    raise ValueError('Paper validation reservation not committed')
            elif news_observation is not None:
                ctx.db.record_order_news_guard(order_id, sent_at, news_observation)
            else:
                ctx.db.mark_order_sent(order_id, sent_at)
        except Exception as exc:  # noqa: BLE001 - 대사 근거를 저장하지 못하면 전송 금지
            ctx.state_failure(exc)
            if paper_window is not None and not isinstance(exc, ctx.risk.capital.validation_error_types):
                ctx.state_failure(exc, force=True)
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
                if (not fresh or not allowed or ctx.cfg.mode != 'virtual'
                        or getattr(ctx.client, 'mode', None) != 'virtual'):
                    if prior_dispatch_intent:
                        raise OrderUncertainError('PAPER_WINDOW_EXPIRED', 'Prior paper dispatch requires reconciliation')
                    return False
            except (TypeError, ValueError, KeyError):
                if prior_dispatch_intent:
                    raise OrderUncertainError('PAPER_WINDOW_QUOTE', 'Prior paper dispatch requires reconciliation')
                return False
        if permit is not None and not permit.recheck(order_id):
            if prior_dispatch_intent:
                raise OrderUncertainError("SELL_PROOF_EXPIRED", "매도 재전송 전 재대사 필요")
            return False
        if grouped and not room(order_id):
            if prior_dispatch_intent:
                raise OrderUncertainError("BUDGET_CHANGED","재전송 직전 포트폴리오 재대사 필요")
            return False
        prior_dispatch_intent = True
        return True

    def record_uncertain(exc: Exception) -> str:
        # PENDING_SUBMIT remains recoverable if storage is still unavailable.
        # Never release the lock or retry the broker request on a journal error.
        ctx.state_failure(exc)
        try:
            ctx.db.update_order(order_id, status="UNCERTAIN", message=f"{type(exc).__name__}: {exc}"[:200])
        except Exception as storage_exc:
            ctx.handle_error("order_journal", storage_exc, extra="미확정 주문 잠금 유지; DB 복구 후 대사 필요")
        ctx.handle_error("place_order", exc, extra=f"{side} {code} {qty}주 - 체결조회로 확인 예정")
        return UNCERTAIN

    try:
        kwargs = {'price':limit_price} if limit_price is not None else {}
        res = ctx.client.place_order(code, side, qty, order_type=order_type, guard=guard, **kwargs)
    except ReconciliationStatePersistenceError:
        raise
    except OrderUncertainError as exc:
        return record_uncertain(exc)
    except (KISAPIError, InvalidOrderError) as exc:
        try:
            ctx.db.update_order(order_id, status="REJECTED", message=str(exc))
        except Exception as storage_exc:
            return record_uncertain(storage_exc)
        ctx.risk.lock.release(code)
        ctx.handle_error("place_order", exc, extra=f"{side} {code} {qty}주")
        return REJECTED
    except Exception as exc:  # noqa: BLE001 - 예상 못한 오류: 접수 여부 불확실 → 잠금 유지, 다른 종목 청산은 계속
        ctx.state_failure(exc)
        return record_uncertain(exc)
    try:
        with ctx.db.transaction():
            ctx.db.set_order_number(order_id, res["odno"], res["org_no"])
            ctx.db.update_order(order_id, status="SUBMITTED", message=res["message"])
    except Exception as exc:
        return record_uncertain(exc)
    side_kr = "매수" if side == "BUY" else "매도"
    label = f'지정가 {limit_price:,.0f}원' if limit_price is not None else '시장가'
    msg = f"[주문] {side_kr} {code} {qty}주 {label} (기준가 {ref_price:,.0f}원, {reason}) 주문번호 {res['odno']}"
    ctx.log.info(msg)
    ctx.notifier.trade(msg)
    return SUBMITTED
