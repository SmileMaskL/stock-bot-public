"""KIS 국내주식 자동매매 봇 메인 루프.

실행:  python main.py            (계속 실행, Ctrl+C 로 안전 종료)
       python main.py --once     (한 사이클만 실행 후 종료 - 점검용)
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import signal
import sys
import threading
import time as _time
from copy import deepcopy
from pathlib import Path
from datetime import datetime, time, timedelta
from typing import Any, Callable

from config import AppConfig, ConfigError, KST, confirm_real_mode, load_config, load_secrets, now_kst, parse_hhmm
from kis_api import InvalidOrderError, KISAPIError, KISClient, OrderUncertainError, build_client, krx_tick
from logger import AccountMismatchError, TradeRecorder, disable_console_quick_edit, get_logger, setup_logging
from notifier import Notifier
from report_doc import DailyDocument
from ai_advisor import AIAdvisor, Consensus, build_advisor, decide_for_stock
from risk_manager import RiskManager
from trade_insights import TradeInsights
from ai_accuracy import AIAccuracy
from dart import DisclosureMonitor, valid_dart_key
from realtime import RealtimeFeed
from entry_guard import guard_entry
from strategy import breakout_target, EntrySignal
from strategy import (ExitAction, PositionState, StrategyParams, day_fraction, evaluate_ai_momentum_entry,
                      evaluate_entry, evaluate_exit, is_entry_time)

AI_NEWS_EXIT = "AI_NEWS_EXIT"
AI_MOMENTUM = "AI_MOMENTUM"
# 보유 물량 전량을 파는 청산 사유 (체결 완료 시 포지션 상태 초기화)
TEST_ORDER = "TEST_ORDER"
DART_EXIT = "DART_EXIT"   # 보유 종목에 상장폐지·횡령 등 중대 악재 공시 → 즉시 청산
FULL_EXIT_REASONS = {"STOP_LOSS", "EOD_CLOSE", "TRAILING_STOP", "KILL_SWITCH", AI_NEWS_EXIT, TEST_ORDER, DART_EXIT}
WAKE_COOLDOWN_SEC = 30    # 실시간 시세로 같은 종목 때문에 루프를 깨우는 최소 간격

# _place() 결과
SUBMITTED, UNCERTAIN, REJECTED, SKIPPED = "SUBMITTED", "UNCERTAIN", "REJECTED", "SKIPPED"
ORDER_TIME_TOLERANCE_SEC = 5
ORDER_MATCH_WINDOW_SEC = 60
NOTHING_TO_CANCEL_CODES = {"40330000"}   # 모의투자 "정정/취소할 수량이 없습니다" (2026-11-25 실측)


class ReconciliationStatePersistenceError(RuntimeError):
    """Safety-state storage failed; do not publish a clean runner checkpoint."""


def account_fingerprint(mode: str, account_no: str, prdt_cd: str) -> str:
    return hashlib.sha256(f"{mode}:{account_no}:{prdt_cd}".encode()).hexdigest()[:16]


def scale_buy_qty(base_qty: int, factor: float) -> int:
    """한도 내 수량(base_qty)에 축소계수(0~1)를 적용. 확대는 없음.
    계수가 0 초과면 최소 1주 보장 → 1주 가격이 비싼 종목(예: 120만원, 20% 한도로 1주)이
    0.7배 축소 때문에 0주가 되어 매수 신호가 무산되는 문제 방지 (11/30 실측).
    base_qty 자체가 20% 한도·주문가능금액으로 계산된 값이므로 1주는 항상 한도 안이다."""
    if isinstance(base_qty, bool) or not isinstance(base_qty, int) or base_qty <= 0:
        return 0
    try:
        f = float(factor)
    except (TypeError, ValueError):
        return 0
    if not math.isfinite(f) or f <= 0:
        return 0
    return max(1, int(base_qty * min(f, 1.0)))


class TradingBot:
    HEARTBEAT_SEC = 300
    GRADE_RETRY_SEC = 600   # AI 채점 실패/부분 실패 시 재시도 간격
    GRADE_MAX_TRIES = 3
    IDENTITY_REVIEW_META_PREFIX = "order_identity_review:v1:"

    def __init__(self, config: AppConfig, client: KISClient, recorder: TradeRecorder, notifier: Notifier,
                 risk: RiskManager, clock: Callable[[], datetime] = now_kst,
                 doc: DailyDocument | None = None, ai: AIAdvisor | None = None) -> None:
        self.doc = doc
        self.ai = ai
        self.entry_scan_sec = float(config.loop.get("entry_scan_sec", 60))
        self._last_scan = -1e9
        self.volume_time_adjust = bool(config.strategy.get("volume_time_adjust", True))
        self.ai_active_buy = bool(config.ai.get("active_buy", True))
        self._ai_veto_logged: set[str] = set()
        self._entry_status: dict[str, str] = {}   # 종목별 최근 진입 판단(보류 사유) → 5분 상태줄에 집계
        self._entry_status_day = ""
        self.cfg = config
        self.client = client
        self.db = recorder
        self.notifier = notifier
        self.risk = risk
        self.clock = clock
        self.params = StrategyParams.from_dict(config.strategy)
        self.log = get_logger("bot")
        self.report_time = parse_hhmm(config.market["report_time"])
        self.order_timeout = int(config.risk["order_timeout_sec"])
        self.manage_external = bool(config.risk.get("manage_external_holdings", True))
        self._history_cache: dict[str, tuple[str, list[dict[str, Any]]]] = {}
        self._last_balance_sig: tuple | None = None
        self._last_balance_snap = -1e9
        self._last_heartbeat = -1e9
        self._reconcile_ok = True
        self._last_holdings: dict[str, int] = {}
        self._unsynced: set[str] = set()   # 최근 체결이 잔고에 아직 반영 안 된 종목 (청산 판단은 DB 체결 기록 기준)
        self._scan_offset = 0
        self.scan_budget_sec = float(config.loop.get("scan_budget_sec", 15))
        self.account_fp: str | None = None
        self._kill_notified: set[str] = set()
        self._ambiguous_notified: set[int] = set()
        self._reconciliation_notified: set[tuple[int, str]] = set()
        # A restart must not turn an unresolved identity mismatch into a
        # trusted aggregate fill or cancellation. Unknown marker values stay
        # blocked; read failures abort startup instead of silently clearing it.
        self._fatal_reconciliation_error: ReconciliationStatePersistenceError | None = None
        try:
            self._identity_blocked_orders: set[int] = {
                order["id"] for order in self.db.open_orders()
                if self.db.get_meta(self.IDENTITY_REVIEW_META_PREFIX + str(order["id"])) not in (None, "verified")
            }
        except Exception as exc:
            raise ReconciliationStatePersistenceError("주문 안전 상태 읽기 실패 → 자동매매 시작 보류") from exc
        self._cancel_requested: set[str] = set()
        self._last_error: dict[str, float] = {}
        bt = config.backtest
        # 학습 손익에서 수수료(매수+매도)·매도세 추정치를 차감 → 실제보다 낙관적으로 배우지 않도록
        cost_pct = 2 * float(bt.get("fee_pct", 0.015)) + float(bt.get("sell_tax_pct", 0.20))
        self.insights = TradeInsights(config.insights, recorder, client, cost_pct=cost_pct)
        self.insights.realtime_strength = self._rt_strength   # 실시간 체결강도 우선 (REST 호출 절약)
        self._insight_logged: set[str] = set()
        ai_cfg = config.ai
        self.accuracy = AIAccuracy(recorder, client, lookback_days=int(ai_cfg.get("accuracy_lookback_days", 30)),
                                   min_samples=int(ai_cfg.get("accuracy_min_samples", 10)),
                                   min_rate=float(ai_cfg.get("accuracy_min_rate", 0.45)))
        self._graded_for: set[str] = set()
        self._grade_thread: threading.Thread | None = None
        self._grade_retry_at: dict[str, float] = {}
        self._grade_tries: dict[str, int] = {}
        self.feed: RealtimeFeed | None = None          # build_bot 에서 설정 (실시간 시세)
        self.dart: DisclosureMonitor | None = None     # build_bot 에서 설정 (전자공시)
        self.market_news = None  # independent RSS worker; no broker calls
        self.dart_block_negative = bool(config.raw.get("dart", {}).get("block_negative", True))
        self.dart_exit_severe = bool(config.raw.get("dart", {}).get("exit_on_severe", True))
        self.fast_exit = bool(config.raw.get("realtime", {}).get("fast_exit", True))
        self._exit_watch: dict[str, tuple[float, float | None, float | None]] = {}  # code -> (손절가, 익절가, 트레일가)
        self._wake_at: dict[str, float] = {}
        self._running = True

    # ==================================================================
    # 메인 루프
    # ==================================================================
    def run_forever(self, exit_at: time | None = None) -> None:
        """exit_at: 이 시각(당일)이 되면 안전하게 종료 (작업 스케줄러용)."""
        self._require_reconciliation_state()
        start = self.clock()
        deadline = datetime.combine(start.date(), exit_at, tzinfo=start.tzinfo) if exit_at else None
        if deadline and start >= deadline:
            self.log.warning("이미 종료 시각(%s)이 지났습니다 → 바로 종료합니다.", exit_at.strftime("%H:%M"))
            return
        msg = f"자동매매 봇 시작 (MODE={self.cfg.mode}, 종목 {len(self.cfg.watchlist)}개)"
        if deadline:
            msg += f", {exit_at:%H:%M} 자동 종료 예정"
        self.notifier.info(msg)
        for svc in (self.feed, self.dart, self.market_news):
            if svc is not None:
                svc.start()
        try:
            while self._running:
                if (self.cfg.base_dir / 'domestic-stop.request').exists():
                    self.log.info('Local graceful-stop request received; retaining ledger and broker positions')
                    break
                if deadline and self.clock() >= deadline:
                    self.log.info("예약된 종료 시각 도달 → 종료")
                    break
                try:
                    active = self.run_once(self.clock())
                except (KeyboardInterrupt, ReconciliationStatePersistenceError):
                    raise
                except Exception as exc:  # noqa: BLE001 - 루프는 절대 죽지 않게
                    self._handle_error("main_loop", exc)
                    active = True
                interval = self.cfg.loop["interval_sec"] if active else self.cfg.loop["idle_interval_sec"]
                self._sleep(float(interval))
        except KeyboardInterrupt:
            self.log.info("사용자 중단(Ctrl+C)")
        finally:
            for svc in (self.feed, self.dart, self.market_news):
                if svc is not None:
                    svc.stop()
            self.notifier.info("자동매매 봇 종료")

    def stop(self, *_: Any) -> None:
        self._running = False

    def _sleep(self, seconds: float) -> None:
        end = _time.monotonic() + seconds
        while self._running and _time.monotonic() < end:
            _time.sleep(max(0.0, min(0.5, end - _time.monotonic())))
            if self._realtime_exit_trigger():
                return   # 보유 종목이 손절/익절/트레일링 가격에 닿음 → 기다리지 않고 바로 점검

    def _realtime_exit_trigger(self) -> bool:
        """실시간 체결가가 보유 종목의 청산 가격에 닿았는지 (주문은 하지 않고 루프만 깨운다)."""
        if self.feed is None or not self.fast_exit or not self._exit_watch:
            return False
        now = _time.monotonic()
        for code, (stop, tp, trail) in list(self._exit_watch.items()):
            q = self.feed.quote(code)
            if q is None or now - self._wake_at.get(code, -1e9) < WAKE_COOLDOWN_SEC:
                continue
            p = q["price"]
            hit = "손절" if p <= stop else "익절" if (tp is not None and p >= tp) else \
                "트레일링" if (trail is not None and p <= trail) else ""
            if hit:
                self._wake_at[code] = now
                self.log.info("실시간 시세 %s %s원 → %s 가격 도달, 즉시 점검", code, f"{p:,.0f}", hit)
                return True
        return False

    def _rt_strength(self, code: str) -> float | None:
        q = self.feed.quote(code) if self.feed is not None else None
        return q["strength"] if q is not None and q.get("strength", 0) > 0 else None

    def _set_exit_watch(self, code: str, avg: float, highest: float, partial_taken: bool) -> None:
        if avg <= 0:
            self._exit_watch.pop(code, None)
            return
        p = self.params
        stop = avg * (1 - p.stop_loss_pct / 100)
        tp = None if partial_taken else avg * (1 + p.take_profit_pct / 100)
        trail = highest * (1 - p.trailing_stop_pct / 100) if partial_taken else None
        self._exit_watch[code] = (stop, tp, trail)

    def run_once(self, now: datetime) -> bool:
        """한 사이클 실행. 장중이면 True, 대기 모드면 False. 장중에는 매매일지를 주기적으로 갱신."""
        self._require_reconciliation_state()
        try:
            active = self._run_cycle(now)
        except Exception as exc:
            self._paper_state_failure(exc)
            raise
        if active and self.doc is not None:
            self.doc.maybe_render(now.strftime("%Y%m%d"))
        return active

    def _paper_state_failure(self, error, *, force=False):
        self._require_reconciliation_state()
        if isinstance(error, ReconciliationStatePersistenceError):
            self._fatal_reconciliation_error = error
            raise error
        if (force and getattr(self.risk.capital, 'paper_window', None) is not None
                or isinstance(error, getattr(self.risk.capital, 'storage_error_types', ()))):
            fatal = ReconciliationStatePersistenceError('모의 승인구간 안전 기록 실패 → 중단·대사 필요')
            self._fatal_reconciliation_error = fatal
            raise fatal from error

    # ==================================================================
    # AI 뉴스 분석 (백그라운드) 연동
    # ==================================================================
    def _maybe_ai_refresh(self, now: datetime, holding_codes: list[str]) -> None:
        if self.ai is None or not self.ai.enabled:
            return
        # 사이클 시작 시각(now)이 아니라 '지금' 시각 사용: 절전 복귀 직후 오래된 시각으로 회차를 나눠 중복 실행하지 않도록
        if self.ai.maybe_refresh(max(now, self.clock()), self.cfg.watchlist, holding_codes):
            self.log.info("AI 뉴스 분석 시작 (Claude/ChatGPT 백그라운드 실행, 매매는 계속 진행)")

    def _ai_consensus(self, trade_date: str) -> Consensus | None:
        if self.ai is None or not self.ai.trading_enabled:
            return None
        return self.ai.consensus(trade_date)

    def _candidate_codes(self, trade_date: str) -> list[str]:
        """수집 대상 목록. 매수 허용 여부와 분리하여 관측 공백을 막는다."""
        codes = list(self.cfg.watchlist)
        c = self._ai_consensus(trade_date)
        if c is not None:
            for cand in c.extra_candidates:
                if cand["code"] not in codes:
                    codes.append(cand["code"])
        return codes

    def _scan_codes(self, trade_date: str, *, observed_at: datetime | None = None,
                    macro_pause: str | None = None, selection_observation: dict | None = None) -> list[str]:
        """관측 대상 중 현재 뉴스 품질·종목 선정 조건을 통과한 매수 후보."""
        codes = self._candidate_codes(trade_date)
        if self.cfg.raw.get('news_selection',{}).get('enabled'):
            from news_selection import select_candidates
            now=observed_at if observed_at is not None else self.clock()
            last_ok=getattr(self.dart,'last_ok',None)
            pause=(self.market_news.pause_reason(now) if self.market_news else 'Macro news unavailable') if macro_pause is None else macro_pause
            try:
                rows=self.db.disclosures_since((now-timedelta(days=1)).strftime('%Y%m%d'),codes)
                selection=select_candidates(codes,rows,now,last_ok=last_ok,macro_pause=pause)
                self.db.set_meta('news_selection:'+trade_date,json.dumps(selection,ensure_ascii=False))
                if selection_observation is not None:
                    selection_observation.update(selection=selection,
                        selection_inputs={'codes':list(codes),
                            'disclosures':[{key:row.get(key) for key in
                                ('stock_code','rcept_dt','severity','rcept_no')} for row in rows],
                            'last_ok':last_ok.isoformat() if last_ok is not None else None,
                            'as_of':now.isoformat(),'macro_pause':pause})
                return [r['code'] for r in selection['candidates']]
            except Exception as exc:
                self._paper_state_failure(exc)
                self._handle_error('news_selection',exc)
                return []
        return codes

    def on_ai_update(self, c: Consensus) -> None:
        """AI 분석 완료 시 호출 (백그라운드 스레드). 요약을 알림/매매일지에 남긴다."""
        if not c.available:
            self.notifier.error("AI 뉴스 분석 실패 → 오늘은 기술적 규칙만으로 매매합니다. "
                                + " / ".join(f"{k}: {v[:120]}" for k, v in c.errors.items()))
            return
        outlook_kr = {"risk_on": "위험선호", "neutral": "중립", "risk_off": "위험회피"}
        parts = [f"{b.provider} {outlook_kr[b.market_outlook]}({b.market_confidence:.0%})" for b in c.briefings]
        if c.block_new_buys:
            action = "두 AI 모두 위험회피 → 오늘 신규 매수 중단"
        elif c.market_size_factor < 1.0:
            action = f"매수 규모 {c.market_size_factor:.0%}로 축소"
        else:
            action = "정상 매매"
        extra = f" · AI 공통 추천 종목 {', '.join(x['code'] + ' ' + x['name'] for x in c.extra_candidates)}" \
            if c.extra_candidates else ""
        failed = f" · 실패: {', '.join(c.errors)}" if c.errors else ""
        self.notifier.info(f"AI 뉴스 브리핑: {' / '.join(parts)} → {action}{extra}{failed}")

    def _run_cycle(self, now: datetime) -> bool:
        trade_date = now.strftime("%Y%m%d")
        market_open = self.risk.is_market_open(now)

        # 체결 대사는 '조회'이므로 장외에도 수행 (장 마감 직전 주문의 체결 누락 방지). 취소 주문은 장중에만.
        # 대사가 실패해도 손절/Kill-Switch/마감청산은 계속 진행 (신규 매수만 이번 사이클 중단)
        reconcile_ok = True
        if market_open or self.db.open_orders():
            try:
                self._reconcile_orders(now, trade_date, allow_cancel=market_open)
            except ReconciliationStatePersistenceError:
                raise
            except Exception as exc:  # noqa: BLE001
                reconcile_ok = False
                self._handle_error("reconcile", exc, extra="신규 매수 보류, 청산 감시는 계속")
        self._reconcile_ok = reconcile_ok

        if not self.risk.is_trading_day(now.date()):
            return False
        # AI 판단 채점: 지난 거래일분은 시작 시, 당일분은 거래소 마감 후 (실제 등락과 비교 → 적중률)
        self._maybe_grade_ai(now, trade_date)
        if not market_open:
            if now.time() >= self.report_time:
                self._maybe_daily_report(trade_date)
            elif now.time() < self.risk.open_time:
                # 장 시작 전: AI 뉴스 브리핑을 미리 실행 (주문 API 는 호출하지 않음)
                self._maybe_ai_refresh(now, [p["code"] for p in self.db.all_positions()])
            return False

        balance = self._sync_balance(trade_date)
        self.risk.init_day(trade_date, balance["total_equity"])
        self._maybe_ai_refresh(now, [h["code"] for h in balance["holdings"]])
        self._update_subscriptions(trade_date, balance)

        if self.risk.check_daily_loss(trade_date, balance["total_equity"]):
            self._liquidate_all(trade_date, balance, reason="KILL_SWITCH")
            self._heartbeat(now, trade_date, balance, False, risk_halt=True)
            return True

        self._manage_positions(now, trade_date, balance)
        if not self.params.allow_overnight and now.time() >= self.params.force_exit_time:
            # 장마감 청산 시각: 보유 여부와 무관하게 '모든' 미체결 매수 취소 (이후 체결분은 다음 사이클에 청산)
            for o in self.db.open_orders():
                if o["side"] == "BUY" and o["odno"] and self._cancel_order(o):
                    self.log.warning("장마감 청산 시각 → 미체결 매수 취소 요청 %s %s", o["code"], o["odno"])
        entry_open = is_entry_time(now, self.params)
        # 신규 진입 탐색은 entry_scan_sec 간격 (청산 감시는 매 사이클) → 감시 종목이 많아도 손절이 늦어지지 않음
        if entry_open and reconcile_ok and _time.monotonic() - self._last_scan >= self.entry_scan_sec:
            self._last_scan = _time.monotonic()
            self._scan_entries(trade_date, balance)
        self._heartbeat(now, trade_date, balance, entry_open)
        return True

    def _update_subscriptions(self, trade_date: str, balance: dict[str, Any]) -> None:
        """실시간 시세·공시 감시 대상: 보유 종목 우선 + 감시/AI 후보 종목."""
        holding = [h["code"] for h in balance["holdings"]]
        codes = holding + [c for c in self._candidate_codes(trade_date) if c not in holding]
        if self.feed is not None:
            self.feed.set_codes(codes)
        if self.dart is not None:
            self.dart.set_codes(codes)
        if self.cfg.raw.get('news_selection',{}).get('enabled'):
            self._scan_codes(trade_date)  # Observe selection even while risk controls block entry.
        for code in [c for c in self._exit_watch if c not in holding]:
            self._exit_watch.pop(code, None)

    def _maybe_grade_ai(self, now: datetime, trade_date: str) -> None:
        """채점은 과거 시세를 여러 번 조회하므로 백그라운드 스레드에서 실행 → 손절·마감 청산이 기다리지 않음."""
        if self.ai is None:
            return
        if self._grade_thread is not None and self._grade_thread.is_alive():
            return                       # 이전 채점 진행 중
        after_close = now.time() >= self.risk.exchange_close
        key = f"{trade_date}:{'close' if after_close else 'start'}"
        if key in self._graded_for:
            return
        if _time.monotonic() < self._grade_retry_at.get(key, 0.0):
            return                       # 직전 시도 실패 → 재시도 간격 대기
        self._grade_thread = threading.Thread(target=self._grade_work, args=(now, trade_date, key, after_close),
                                              name="ai-grading", daemon=True)
        self._grade_thread.start()

    def _grade_work(self, now: datetime, trade_date: str, key: str, after_close: bool) -> None:
        mono = _time.monotonic()
        try:
            n = self.accuracy.grade_pending(trade_date, include_today=after_close)
            if n:
                self.notifier.info(self.accuracy.summary((now + timedelta(days=1)).strftime("%Y%m%d")
                                                         if after_close else trade_date))
        except Exception as exc:  # noqa: BLE001 - 채점 실패는 매매와 무관
            self.log.warning("AI 판단 채점 실패: %s (%.0f분 후 재시도)", exc, self.GRADE_RETRY_SEC / 60)
            self._grade_retry_at[key] = mono + self.GRADE_RETRY_SEC
            return
        if getattr(self.accuracy, "last_incomplete", 0):
            tries = self._grade_tries.get(key, 0) + 1
            self._grade_tries[key] = tries
            if tries < self.GRADE_MAX_TRIES:
                self._grade_retry_at[key] = mono + self.GRADE_RETRY_SEC   # 일부 조회 실패 → 일정 간격 후 재시도
                return
            # 반복 실패(상장폐지 종목 등) → 이 구간은 종료, 미완료 날짜는 다음 구간/다음 날 다시 시도
        self._graded_for.add(key)        # 전부 성공한 뒤에만 완료 표시

    def _heartbeat(self, now: datetime, trade_date: str, balance: dict[str, Any], entry_open: bool,
                   *, risk_halt: bool = False) -> None:
        """5분마다 '정상 동작 중' 상태 요약 한 줄 (화면 + 로그)."""
        mono = _time.monotonic()
        if mono - self._last_heartbeat < self.HEARTBEAT_SEC:
            return
        self._last_heartbeat = mono
        try:
            n_orders = len(self.db._query("SELECT id FROM orders WHERE trade_date=?", (trade_date,)))
        except Exception:  # noqa: BLE001
            n_orders = -1
        pnl = ""
        start = self.db.get_daily_state(trade_date).get("start_equity")
        if start:
            diff = balance["total_equity"] - float(start)
            pnl = f" · 당일손익 {diff:+,.0f}원({diff / float(start) * 100:+.2f}%)"
        phase = ("손실 보호 중 · 신규 매수 차단 · 청산 감시 중" if risk_halt else
                 ("매수 탐색 중" if entry_open else ("청산 감시 중" if balance["holdings"] else "신규 진입 시간 아님")))
        retries = getattr(self.client, "transient_retries", 0)
        kinds = getattr(self.client, "retry_kinds", {}) or {}
        detail = f"({', '.join(f'{k} {v}' for k, v in kinds.items())})" if kinds else ""
        extras = ""
        if self.feed is not None:
            extras += f" · 실시간시세 {'연결' if self.feed.connected else '재연결 중'}({self.feed.ticks:,}건)"
        if self.dart is not None:
            extras += " · 공시감시 " + ("중단: " + self.dart.disabled_reason if self.dart.disabled_reason
                                     else ("정상" if self.dart.last_ok else "준비 중"))
        if entry_open and self._entry_status:
            extras += " · 진입 보류 사유: " + self._entry_summary()
        self.log.info("[상태 정상] %s · 감시 %d종목 · 보유 %d종목 · 총평가 %s원%s · 오늘 주문 %d건 · 통신 재시도 성공 %d회%s%s",
                      phase, len(self.cfg.watchlist), len(balance["holdings"]),
                      f"{balance['total_equity']:,.0f}", pnl, max(n_orders, 0), retries, detail, extras)

    def _entry_summary(self, top: int = 4) -> str:
        """종목별 최근 보류 사유를 유형별로 집계 ('거래량 부족(1.12x)' → '거래량 부족')."""
        counts: dict[str, int] = {}
        for why in self._entry_status.values():
            kind = why.split("(", 1)[0].strip() or "기타"
            counts[kind] = counts.get(kind, 0) + 1
        ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
        return ", ".join(f"{k} {v}" for k, v in ranked[:top]) + (" 외" if len(ranked) > top else "")

    # ==================================================================
    # 잔고 / 포지션 동기화
    # ==================================================================
    def _sync_balance(self, trade_date: str) -> dict[str, Any]:
        bal = self.client.get_balance()
        sig = (round(bal["cash"]), tuple(sorted((h["code"], h["qty"]) for h in bal["holdings"])))
        mono = _time.monotonic()
        # 잔고 변동 시 + 5분마다 스냅샷 (매매일지의 '현재 평가금액/보유 현재가'가 오래된 값이 되지 않도록)
        if sig != self._last_balance_sig or mono - self._last_balance_snap >= 300:
            self._last_balance_snap = mono
            self.db.record_balance(bal["cash"], bal["total_equity"], bal["holdings"], trade_date=trade_date)
            if bal.get('broker_costs'):
                self.db.set_meta('broker_costs:'+trade_date,json.dumps(
                    {**bal['broker_costs'],'observed_at':self.clock().isoformat(),'trade_date':trade_date}))
            if self._last_balance_sig is not None and sig != self._last_balance_sig:  # 5분 정기 스냅샷은 로그 생략
                self.log.info("잔고 변동: 예수금 %.0f원, 총평가 %.0f원, 보유 %s", bal["cash"], bal["total_equity"],
                              [(h["code"], h["qty"]) for h in bal["holdings"]])
            self._last_balance_sig = sig
        held = {h["code"]: h for h in bal["holdings"]}
        self._last_holdings = {c: int(h["qty"]) for c, h in held.items()}
        pending = self._pending_codes()
        # 최근 체결이 잔고에 아직 반영되지 않은 종목은 미체결 주문과 동일하게 '체결 기록 기준' 유지
        unsynced = self._unsynced_codes(trade_date, held)
        self._unsynced = unsynced
        pending = pending | unsynced
        for state in self.db.all_positions():
            # 체결 직후 잔고 반영이 늦을 수 있으므로 미체결 주문이 있거나 최근 갱신된 포지션은 유지
            if state["code"] not in held and state["code"] not in pending and self._stale(state, 120):
                self.db.delete_position(state["code"])
        for code, h in held.items():
            state = self.db.get_position(code)
            if state is None:
                if not self.manage_external:
                    continue
                self.db.upsert_position(code, entry_date=trade_date, avg_price=h["avg_price"],
                                        highest_price=max(h["avg_price"], h["current_price"]), partial_taken=False)
            elif h["avg_price"] > 0 and abs(state["avg_price"] - h["avg_price"]) > 1e-6 and code not in pending:
                self.db.upsert_position(code, entry_date=state["entry_date"], avg_price=h["avg_price"],
                                        highest_price=max(state["highest_price"], h["avg_price"]),
                                        partial_taken=bool(state["partial_taken"]))
            # 보유 수량은 증권사 잔고 기준으로 동기화 (미체결 주문이 있으면 잔고 반영 지연 가능 → 체결 기록 기준 유지)
            if code not in pending:
                self.db.set_position_qty(code, int(h["qty"]))
        if getattr(self.risk.capital, 'paper_window', None) is not None:
            healthy = (self._reconcile_ok and not self._unsynced and not self._identity_blocked_orders
                       and self._fatal_reconciliation_error is None
                       and self.feed is not None and self.feed.connected)
            self.risk.capital.observe_snapshot(trade_date, bal, reconciled=healthy, now=self.clock())
        return bal

    def _stale(self, state: dict[str, Any], seconds: float) -> bool:
        try:
            return (now_kst() - datetime.fromisoformat(state["updated_ts"])).total_seconds() > seconds
        except (ValueError, TypeError, KeyError):
            return True

    # ==================================================================
    # 주문 대사 (체결 확인 / 응답유실 주문 매칭 / 미체결 타임아웃 취소 / 잠금 갱신)
    # ==================================================================
    def _reconcile_orders(self, now: datetime, today: str, *, allow_cancel: bool) -> None:
        self._require_reconciliation_state()
        open_orders = self.db.open_orders()
        by_date: dict[str, list[dict[str, Any]]] = {}
        for o in open_orders:
            by_date.setdefault(o["trade_date"], []).append(o)
        still_open: list[str] = []
        for day in sorted(by_date):
            api_orders = self.client.get_today_orders(day)  # 전일 주문도 해당 주문일로 조회해 체결분 반영
            by_odno = {}
            for observed in api_orders:
                if (not isinstance(observed, dict) or not isinstance(observed.get("odno"), str)
                        or not observed["odno"] or observed["odno"] in by_odno):
                    # Never let a repeated pagination row or conflicting order
                    # identity silently overwrite the observation we reconcile.
                    raise KISAPIError("BAD_CCLD", "체결조회 주문 식별정보 누락·중복 - 대사 보류")
                by_odno[observed["odno"]] = observed
            used = self.db.used_odnos(day)
            past_day = day < today
            # 오늘 주문의 잔량 소멸 판단은 '봇 주문 중단(15:20)'이 아니라 거래소 마감(15:30) + 10분 이후
            # (그 사이 체결된 물량을 놓치지 않도록 계속 대사)
            expire_at = (datetime.combine(now.date(), self.risk.exchange_close) + timedelta(minutes=10)).time()
            day_closed = day == today and now.time() >= expire_at
            for order in by_date[day]:
                if not order["odno"] and not self._match_unknown_order(order, api_orders, used, now, past_day):
                    if self._is_open(order["id"]):
                        still_open.append(order["code"])
                    continue
                api = by_odno.get(order["odno"])
                if (api is None and not api_orders and not past_day and not day_closed
                        and order["id"] not in self._identity_blocked_orders):
                    # 모의투자 서버는 주문별 상세를 비워서 주는 경우가 있음 → 종목·매수/매도별 '체결 합계'로 계산
                    # 전일의 빈 상세/합계만으로 미접수·미체결을 확정하거나 잠금을 해제하지 않는다.
                    # 식별정보 불일치는 실제 상세 행으로만 해제한다. 합계의 복사된 identity는 증거가 아니다.
                    try:
                        api = self._synth_fill_from_totals(order, day)
                    except (KISAPIError, InvalidOrderError) as exc:
                        self._handle_error("order_totals", exc)
                        api = None
                if api is None:
                    # 오늘 주문 또는 체결 확인 실패 주문 → 확정하지 않고 계속 대사 (해당 종목 잠금 유지)
                    still_open.append(order["code"])
                    if past_day or day_closed:
                        self._notify_order_review_once(order, "종료된 주문일의 상세 체결 여부 미확인")
                    elif not day_closed:
                        # 상세 체결 정보가 없어도 주문번호가 있으면 미체결 타임아웃 취소는 진행 (기록 확정과 분리)
                        self._maybe_timeout_cancel(order, {}, now, allow_cancel)
                    continue
                if not self._fill_identity_matches(order, api):
                    # Matching only ODNO can assign another instrument/side/date
                    # to our ledger. Such a row must not trigger auto-cancel.
                    self._notify_reconciliation_issue_once(order, "order_identity_mismatch",
                        "체결조회 주문 식별정보가 원장과 다름 → 기록·취소 보류 후 재조회")
                    still_open.append(order["code"])
                    continue
                if not self._apply_fill(order, api):
                    still_open.append(order["code"])        # 불완전/모순 응답 → 확정하지 않고 다음 조회에서 재시도
                    # 체결 기록은 보류해도, 주문번호가 확인된 미체결 잔량은 타임아웃 시 취소 (기록과 취소를 분리)
                    if not (past_day or day_closed or api.get("cancelled")):
                        self._maybe_timeout_cancel(order, api, now, allow_cancel)
                    continue
                filled = int(api["filled_qty"])
                if api["remaining_qty"] <= 0 or api["cancelled"]:
                    status = "FILLED" if filled >= order["qty"] else "CANCELLED"
                    self.db.update_order(order["id"], status=status, filled_qty=filled, avg_fill_price=api["avg_price"])
                    if status == "CANCELLED":
                        self.log.info("주문 %s 종료(체결 %d/%d)", order["odno"], filled, order["qty"])
                    # 전량 청산 후에도 포지션 행(수량 0)은 즉시 지우지 않는다: 직후 잔고 조회가 지연돼 이전 보유량을
                    # 돌려주면 '외부 보유분'으로 재등록되어 같은 수량을 다시 매도하는 사고 방지.
                    # 수량 0 행은 _unsynced_codes 로 잔고 덮어쓰기를 막고, 잔고에서 사라진 뒤 _sync_balance 가 정리한다.
                    # (다음 매수 체결 시 수량 0 이면 reset_position 으로 고점/분할익절 상태를 새로 시작)
                    continue
                if past_day or day_closed:  # 국내주식 주문은 당일 장 종료 시 잔량 소멸
                    self.db.update_order(order["id"], status="EXPIRED", filled_qty=filled,
                                         avg_fill_price=api["avg_price"], message="장 종료로 미체결 잔량 소멸")
                    continue
                still_open.append(order["code"])
                if filled > 0:
                    self.db.update_order(order["id"], status="PARTIAL")
                self._maybe_timeout_cancel(order, api, now, allow_cancel)
        self.risk.lock.sync(still_open)

    def _maybe_timeout_cancel(self, order: dict[str, Any], api: dict[str, Any], now: datetime,
                              allow_cancel: bool) -> None:
        if (allow_cancel and order["odno"] and order["odno"] not in self._cancel_requested
                and self._order_age(order, now) > self.order_timeout):
            if self._cancel_order(order, org_no=order["org_no"] or api.get("org_no") or ""):
                self.log.warning("미체결 %ds 초과 → 주문 취소 요청 %s", self.order_timeout, order["odno"])

    def _synth_fill_from_totals(self, order: dict[str, Any], day: str) -> dict[str, Any] | None:
        """종목·매수/매도별 당일 체결 합계에서 '다른 주문의 이미 기록된 체결분'을 빼서 이 주문의 누적 체결을 계산.
        한 종목에는 동시에 하나의 미체결 주문만 두므로(주문 잠금) 귀속이 모호하지 않다."""
        pending_others = [o for o in self.db.open_orders()
                          if o["id"] != order["id"] and o["code"] == order["code"] and o["side"] == order["side"]
                          and o["trade_date"] == day]
        if pending_others:
            # 같은 종목·방향의 미확정 주문이 둘 이상 → 합계만으로는 주문별 귀속을 증명할 수 없음
            self._note_once(f"synth-ambig-{day}-{order['code']}-{order['side']}",
                            f"주문 {order['odno']}: 같은 종목 미확정 주문이 여러 건이라 체결 합계로 귀속 불가 → 확정 보류")
            return None
        totals = self.client.get_order_totals(day, order["code"], order["side"])
        bot_ord_qty = sum(int(r["qty"]) for r in self.db._query(
            "SELECT qty FROM orders WHERE trade_date=? AND code=? AND side=? AND odno<>'' AND odno IS NOT NULL",
            (day, order["code"], order["side"])))
        if int(totals.get("ord_qty") or 0) > bot_ord_qty:
            # 증권사 주문 합계가 봇이 낸 주문보다 많음 = 수동(외부) 주문 존재 → 합계로는 귀속을 증명할 수 없음
            self._note_once(f"synth-manual-{day}-{order['code']}-{order['side']}",
                            f"주문 {order['odno']}: 같은 종목에 봇 외 주문(수동 주문 등)이 있어 체결 합계로 귀속 불가 → 확정 보류")
            return None
        others = [o for o in self.db._query(
            "SELECT id, filled_qty FROM orders WHERE trade_date=? AND code=? AND side=? AND id<>?",
            (day, order["code"], order["side"], order["id"]))]
        other_qty = sum(int(o["filled_qty"] or 0) for o in others)
        other_amt = 0.0
        if others:
            ids = [int(o["id"]) for o in others]
            rows = self.db._query(f"SELECT COALESCE(SUM(qty*price),0) AS amt FROM executions WHERE order_id IN "
                                  f"({','.join('?' * len(ids))})", ids)
            other_amt = float(rows[0]["amt"] or 0)
        mine_qty = int(totals["filled_qty"]) - other_qty
        mine_amt = float(totals["filled_amt"]) - other_amt
        if mine_qty > int(order["qty"]) or mine_qty < 0 or (mine_qty > 0 and mine_amt <= 0):
            # 봇 기록으로 설명되지 않는 체결(수동 주문 등)이 섞임 → 잘못 귀속하지 않고 확정 보류
            self._note_once(f"synth-foreign-{day}-{order['code']}-{order['side']}",
                            f"주문 {order['odno']}: 체결 합계({int(totals['filled_qty'])}주)가 봇 기록과 맞지 않음 "
                            f"(수동 주문 혼재 가능) → 확정 보류")
            return None
        avg = mine_amt / mine_qty if mine_qty > 0 else 0.0
        return {"odno": order["odno"], "org_no": order["org_no"] or "", "code": order["code"], "side": order["side"],
                "ord_qty": int(order["qty"]), "filled_qty": mine_qty, "avg_price": avg,
                "remaining_qty": int(order["qty"]) - mine_qty, "cancelled": False, "order_time": ""}

    def _market_guard(self) -> bool:
        """전송 직전(재시도 포함) 장 운영시간 재확인용."""
        return self._fatal_reconciliation_error is None and self.risk.is_market_open(self.clock())

    @staticmethod
    def _order_time_for_date(trade_date: str, now: datetime) -> datetime | None:
        """Keep every send attempt bound to its original Korean trading date."""
        if not isinstance(trade_date, str) or not isinstance(now, datetime):
            return None
        try:
            if now.tzinfo is None:
                now = now.replace(tzinfo=KST)
            elif now.utcoffset() is None:
                return None
            now = now.astimezone(KST)
            return now if trade_date == now.strftime("%Y%m%d") else None
        except (ValueError, TypeError, OverflowError):
            return None

    def _ai_allows(self, trade_date: str, code: str, require_strong: bool = False) -> bool:
        """최신 AI 합의 기준 매수 허용 여부 (분석이 도중에 갱신돼 '매수 중단'이 됐을 수 있음).
        require_strong: AI 적극 매수(AI_MOMENTUM)는 기술적 돌파 없이 AI 근거만으로 사는 것이므로
        최신 합의에서도 '두 AI 모두 강한 호재'가 유지돼야 한다."""
        if self.ai is None or not self.ai.trading_enabled:
            return not require_strong
        d = decide_for_stock(self._ai_consensus(trade_date), code,
                             min_confidence=float(self.cfg.ai["min_confidence"]),
                             buy_confidence=float(self.cfg.ai["buy_confidence"]))
        return d.allow and (d.strong_buy or not require_strong)

    def _buy_guard(self, trade_date: str, code: str, require_strong: bool = False,
                   news_observation: dict | None = None) -> Callable[[], bool]:
        def guard() -> bool:
            if news_observation is not None:
                news_observation.clear()
            now = self._order_time_for_date(trade_date, self.clock())
            if not (now is not None and self._fatal_reconciliation_error is None
                    and self._running and self.risk.is_market_open(now) and is_entry_time(now, self.params)
                    and not self.risk.is_kill_switch(trade_date)):
                return False
            if not self.cfg.raw.get('news_selection',{}).get('enabled'):
                return ((self.market_news is None or not self.market_news.pause_reason(now))
                        and self._ai_allows(trade_date, code, require_strong))
            if self.market_news is None:
                return False
            from market_news import entry_pause, SOURCES
            # One immutable source observation drives BOTH final macro and
            # selection checks. Never reread latest mutable metadata afterward.
            source_snapshot=self.market_news.snapshot
            snapshot=deepcopy(source_snapshot)
            require_fresh=self.market_news.require_fresh
            if not isinstance(snapshot,dict) or type(require_fresh) is not bool:
                raise ValueError('Invalid final news observation')
            pause=entry_pause(snapshot,now,require_fresh=require_fresh)
            selected={}
            codes=self._scan_codes(trade_date,observed_at=now,macro_pause=pause,
                                   selection_observation=selected)
            if code not in codes or pause or not self._ai_allows(trade_date,code,require_strong):
                return False
            if self.market_news.snapshot is not source_snapshot:
                # A newer release arrived during validation; let the next
                # cycle assess it instead of sending on superseded context.
                return False
            if news_observation is not None:
                # Preserve every input used by entry_pause, without copying
                # irrelevant RSS articles into every order. The digest binds
                # this compact decision context to the full archived snapshot.
                policy_items=[row for row in snapshot.get('items',[])
                              if row.get('source') in SOURCES and row.get('policy_decision')]
                news_observation.update(schema=1,trade_date=trade_date,code=code,
                    checked_at=now.isoformat(),mode=self.cfg.mode,
                    source_commit=os.getenv('GITHUB_SHA','unknown'),
                    macro={'snapshot_id':snapshot.get('snapshot_id'),
                           'snapshot_sha256':hashlib.sha256(json.dumps(snapshot,sort_keys=True,
                               ensure_ascii=False,allow_nan=False).encode()).hexdigest(),
                           'require_fresh':require_fresh,'pause_reason':pause,
                           'inputs':{'fetched_at':snapshot.get('fetched_at'),
                                     'sources':snapshot.get('sources',{}),'items':policy_items}},
                    **selected)
            return True
        return guard

    def _auto_cancel_allowed(self, order: dict[str, Any]) -> bool:
        now = self.clock()
        if now.tzinfo is None:
            now = now.replace(tzinfo=KST)
        return (self._fatal_reconciliation_error is None
                and order.get("trade_date") == now.astimezone(KST).strftime("%Y%m%d")
                and order["id"] not in self._identity_blocked_orders)

    def _cancel_order(self, order: dict[str, Any], *, org_no: str | None = None) -> bool:
        """All automatic cancellation paths retain the original order/date."""
        if not self._auto_cancel_allowed(order):
            return False
        origin = (order.get("org_no") or "") if org_no is None else org_no
        return self._cancel(origin, order["odno"])

    def _cancel(self, org_no: str, odno: str) -> bool:
        if (self._fatal_reconciliation_error is not None
                or odno in self._cancel_requested or not self._market_guard()):
            return False
        # Cover direct callers too; reused ODNOs across dates must not cancel
        # an unresolved older order, nor bypass an identity mismatch barrier.
        known = self.db._query("SELECT id FROM orders WHERE odno=?", (odno,))
        candidates = [order for order in self.db.open_orders() if order["odno"] == odno]
        if known and (len(candidates) != 1 or not self._auto_cancel_allowed(candidates[0])):
            return False

        def guard() -> bool:
            return self._market_guard() and (not candidates or self._auto_cancel_allowed(candidates[0]))

        try:
            self.client.cancel_order(org_no, odno, guard=guard)
        except KISAPIError as exc:
            if exc.msg_cd in NOTHING_TO_CANCEL_CODES or "취소할 수량이 없" in exc.message:
                # 이미 전량 체결(또는 취소)된 주문 → 오류가 아님. 체결 대사에서 확정 처리된다.
                self._cancel_requested.add(odno)
                self.log.info("주문 %s: 취소할 잔량 없음(이미 체결/취소됨) → 체결 대사로 확정", odno)
                return False
            self._handle_error("cancel_order", exc)
            return False
        except InvalidOrderError as exc:
            self._handle_error("cancel_order", exc)
            return False
        self._cancel_requested.add(odno)
        return True

    def _is_open(self, order_id: int) -> bool:
        return any(o["id"] == order_id for o in self.db.open_orders())

    def _notify_order_review_once(self, order: dict[str, Any], detail: str) -> None:
        if order["id"] in self._ambiguous_notified:
            return
        self._ambiguous_notified.add(order["id"])
        self._notify_reconciliation_issue_once(order, "unresolved_order", detail +
            " → 날짜가 지나도 체결 확인 전까지 미확정 상태·종목 잠금을 유지합니다. "
            "자동 재주문하지 않으며 HTS/MTS 주문일 내역을 확인하세요.")

    def _notify_reconciliation_issue_once(self, order: dict[str, Any], issue: str, detail: str) -> None:
        if issue == "order_identity_mismatch":
            self._identity_blocked_orders.add(order["id"])
            self.risk.lock.acquire(order["code"], order["side"])
            # Safety state is not optional diagnostic output. A failed write
            # must stop the runner while the memory guard and symbol lock
            # remain active. Persist before optional diagnostic dedup.
            self._write_identity_review(order, "blocked")
        key = (order["id"], issue)
        if key in self._reconciliation_notified:
            return
        self._reconciliation_notified.add(key)
        message = f"대사 검토 필요 ({issue}): {order['side']} {order['code']} {order['qty']}주. {detail}"
        self.log.error(message)
        try:
            self.db.record_error("reconcile_integrity", message)
        except Exception:  # Diagnostics must not release the order or change its fills.
            self.log.exception("대사 오류 DB 기록 실패")
        try:
            self.notifier.error(message)
        except Exception:
            self.log.exception("대사 검토 알림 실패")

    def _clear_identity_block(self, order: dict[str, Any]) -> None:
        if order["id"] in self._identity_blocked_orders:
            # Called only after matching the actual detail identity. Persist
            # first: storage failure must leave automatic cancellation blocked.
            self._write_identity_review(order, "verified")
            self._identity_blocked_orders.discard(order["id"])

    def _require_reconciliation_state(self) -> None:
        if self._fatal_reconciliation_error is not None:
            raise self._fatal_reconciliation_error

    def _write_identity_review(self, order: dict[str, Any], state: str) -> None:
        self._require_reconciliation_state()
        try:
            self.db.set_meta(self.IDENTITY_REVIEW_META_PREFIX + str(order["id"]), state)
        except Exception as exc:
            error = ReconciliationStatePersistenceError("주문 안전 상태 저장 실패 → 자동매매 중단·복구 검토 필요")
            self._fatal_reconciliation_error = error
            try:
                self.log.error(str(error))
                try:
                    self.notifier.error(str(error))
                except Exception:
                    self.log.exception("안전 상태 저장 실패 알림 전송 실패")
            finally:
                # Disk failure can also break logging/notification. Never let
                # a diagnostic exception mask the fatal exit classification.
                raise error from exc

    def _match_unknown_order(self, order: dict[str, Any], api_orders: list[dict[str, Any]], used: set[str],
                             now: datetime, past_day: bool) -> bool:
        """주문번호를 모르는 주문(응답 유실/전송 중 종료)을 체결조회 결과와 매칭. 매칭되면 True."""
        # 주문 의도 저장 시각(전송 직전) 기준 [−5초, +60초] 안에 접수된 주문만 후보.
        # 시각을 알 수 없으면 자동 연결하지 않음 (무관한 수동 주문을 봇 주문으로 오인해 취소/기록하는 사고 방지)
        try:
            sent = datetime.fromisoformat(order["ts"])
            min_time = (sent - timedelta(seconds=ORDER_TIME_TOLERANCE_SEC)).strftime("%H%M%S")
            max_time = (sent + timedelta(seconds=ORDER_MATCH_WINDOW_SEC)).strftime("%H%M%S")
        except (ValueError, TypeError):
            min_time = max_time = ""
        cands = [o for o in api_orders
                 if min_time and o["odno"] and o["odno"] not in used and o["code"] == order["code"]
                 and o["side"] == order["side"] and o["ord_qty"] == order["qty"]
                 and o.get("order_date", order["trade_date"]) == order["trade_date"]
                 and re.fullmatch(r"\d{6}", str(o.get("order_time") or ""))
                 and min_time <= o["order_time"] <= max_time]
        if len(cands) == 1:
            c = cands[0]
            self.db.set_order_number(order["id"], c["odno"], c["org_no"])
            self.db.update_order(order["id"], status="SUBMITTED", message="체결조회로 주문 접수 확인")
            order["odno"], order["org_no"] = c["odno"], c["org_no"]
            used.add(c["odno"])
            self.log.info("응답 유실 주문 매칭 완료: id=%s → 주문번호 %s", order["id"], c["odno"])
            return True
        if len(cands) > 1:
            # 자동 확정하지 않고 잠금 유지 (중복 매수 방지). 사람이 확인하도록 알림.
            self._notify_order_review_once(order, f"주문 매칭 모호 (후보 {len(cands)}건)")
            return False
        # Absence is not evidence of rejection, including after date rollover.
        if past_day or self._order_age(order, now) > self.order_timeout:
            self._notify_order_review_once(order, "응답 유실 주문 미확인")
        return False

    @staticmethod
    def _order_age(order: dict[str, Any], now: datetime) -> float:
        try:
            return (now - datetime.fromisoformat(order["ts"])).total_seconds()
        except (ValueError, TypeError, KeyError):
            return 0.0

    @staticmethod
    def _fill_identity_matches(order: dict[str, Any], api: dict[str, Any]) -> bool:
        return (api.get("odno") == order["odno"] and api.get("code") == order["code"]
                and api.get("side") == order["side"]
                and type(api.get("ord_qty")) is int and api["ord_qty"] == order["qty"]
                and api.get("order_date", order["trade_date"]) == order["trade_date"])

    def _apply_fill(self, order: dict[str, Any], api: dict[str, Any]) -> bool:
        """새 체결분 기록. 응답이 불완전(체결수량>0 인데 평균가 없음)하면 기록하지 않고 False → 다음 조회에서 재시도."""
        if not self._fill_identity_matches(order, api):
            self._notify_reconciliation_issue_once(order, "order_identity_mismatch",
                "체결조회 주문 식별정보 불일치 → 체결 반영 보류")
            return False
        self._clear_identity_block(order)
        prev_qty, new_total = order.get("filled_qty", 0), api.get("filled_qty")
        if (any(type(qty) is not int or qty < 0 for qty in (order["qty"], prev_qty, new_total))
                or order["qty"] <= 0):
            self._notify_reconciliation_issue_once(order, "quantity_invalid",
                "체결조회·원장 수량 형식 불일치 → 체결 반영 보류")
            return False
        prev_avg, new_avg = order.get("avg_fill_price", 0), api.get("avg_price")
        if (any(isinstance(price, bool) or not isinstance(price, (int, float))
                or not math.isfinite(price) or price < 0 for price in (prev_avg, new_avg))
                or (prev_qty > 0 and prev_avg <= 0) or (new_total > 0 and new_avg <= 0)):
            self._notify_reconciliation_issue_once(order, "average_price_invalid",
                "체결조회·원장 평균가 미확인 → 체결 반영 보류")
            return False
        if new_total < prev_qty or new_total > int(order["qty"]):
            # 누적 체결량이 줄었거나 주문량 초과 = 모순된 응답 → 상태·수량을 바꾸지 않고 다음 조회에서 재확인
            self._notify_reconciliation_issue_once(order, "cumulative_quantity_invalid",
                "누적 체결량 감소 또는 주문량 초과 → 반영 보류 후 재조회")
            return False
        delta = new_total - prev_qty
        if delta <= 0:
            if prev_qty and not math.isclose(new_avg, prev_avg, rel_tol=1e-9, abs_tol=1e-6):
                # A correction with no new shares requires explicit amount
                # reconciliation; do not rewrite only the order aggregate.
                self._notify_reconciliation_issue_once(order, "unchanged_quantity_average_changed",
                    "동일 누적 체결량의 평균가 변경 → 체결 금액 대사 필요")
                return False
            return True
        price = (new_avg * new_total - prev_avg * prev_qty) / delta
        if not math.isfinite(price) or price <= 0:
            # Falling back to the cumulative average invents execution value
            # and makes the ledger disagree with the broker's order amount.
            self._notify_reconciliation_issue_once(order, "incremental_amount_invalid",
                "누적 체결 금액으로 새 체결 단가를 확인할 수 없음 → 반영 보류")
            return False
        code, trade_date = order["code"], order["trade_date"]
        # 체결 기록 + 주문 누적체결 + 포지션 변경을 하나의 트랜잭션으로 (중간 장애 시 중복 기록 방지)
        with self.db.transaction():
            state = self.db.get_position(code)
            pnl = None
            if order["side"] == "SELL" and state is not None and state["avg_price"] > 0:
                pnl = (price - float(state["avg_price"])) * delta
            self.db.record_execution(order_id=order["id"], odno=order["odno"], code=code, side=order["side"],
                                     qty=delta, price=price, reason=order["reason"] or "", trade_date=trade_date, pnl=pnl)
            self.db.update_order(order["id"], filled_qty=new_total, avg_fill_price=new_avg)
            if order["side"] == "BUY":
                if state is None or int(state.get("qty") or 0) <= 0:
                    # 신규 진입 (또는 이전 포지션이 이미 0주) → 고점/분할익절 상태를 새로 시작
                    self.db.reset_position(code, entry_date=trade_date, avg_price=price, qty=delta)
                else:
                    # 같은 포지션의 추가 체결 → 가중평균 단가 갱신 (매도 손익 계산이 정확하도록)
                    self.db.add_buy_to_position(code, delta, price)
            else:
                if state is not None:
                    self.db.reduce_position_qty(code, delta)
                if order["reason"] == ExitAction.TAKE_PROFIT_PARTIAL.value and state is not None:
                    # 목표 익절 수량을 모두 채웠을 때만 1차 익절 완료(→ 트레일링 단계)로 전환
                    self.db.add_tp_fill(code, delta)
        order["filled_qty"], order["avg_fill_price"] = new_total, new_avg
        side_kr = "매수" if order["side"] == "BUY" else "매도"
        msg = f"[체결] {side_kr} {code} {delta}주 @ {price:,.0f}원 ({order['reason']})"
        if pnl is not None:
            msg += f" 실현손익 {pnl:,.0f}원"
        self.log.info(msg)
        self.notifier.trade(msg)
        return True

    # ==================================================================
    # 주문 실행 (공통)
    # ==================================================================
    def _place(self, trade_date: str, code: str, side: str, qty: int, ref_price: float, reason: str,
               *, limit_price: float | None = None) -> str:
        if self._fatal_reconciliation_error is not None:
            return SKIPPED
        paper_window = getattr(self.risk.capital, 'paper_window', None)
        if paper_window is not None and (self.cfg.is_real or getattr(self.client, 'mode', None) != 'virtual'):
            return SKIPPED
        if paper_window is not None and side == 'BUY' and limit_price is None:
            return SKIPPED
        if paper_window is not None and reason == TEST_ORDER:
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
                if self.risk.check_daily_loss(trade_date, balance['total_equity']):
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
        if limit_price is not None and (side != 'BUY' or not math.isfinite(limit_price)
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
                    if self.db._conn.in_transaction:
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
                    if self.db._conn.in_transaction:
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

    # ==================================================================
    # 청산 관리
    # ==================================================================
    def _pending_codes(self) -> set[str]:
        return {o["code"] for o in self.db.open_orders()}

    URGENT_EXITS = (ExitAction.STOP_LOSS, ExitAction.EOD_CLOSE, ExitAction.TRAILING_STOP)

    def _manage_positions(self, now: datetime, trade_date: str, balance: dict[str, Any]) -> None:
        open_orders = self.db.open_orders()
        pending = {o["code"] for o in open_orders}
        for h in balance["holdings"]:
            try:
                self._manage_one(now, trade_date, h, open_orders, pending)
            except Exception as exc:  # noqa: BLE001 - 한 종목 오류가 다른 종목의 손절·청산을 막지 않도록
                self._handle_error(f"manage:{h.get('code')}", exc, extra="다른 종목 청산 감시는 계속")

    def _sellable_qty(self, code: str, h: dict[str, Any], state: dict[str, Any] | None,
                      open_orders: list[dict[str, Any]]) -> int:
        """매도 주문 가능 수량 (보수적). 잔고 반영이 늦으면 증권사 매도가능수량이 미체결 매도를 빼지 않았을 수 있으므로
        검증된 보유량(잔고 지연 시 DB 체결 기록) - 미확정 매도 잔량(주문번호 미확인 포함)으로 한 번 더 제한."""
        held = int(h["qty"])
        if code in self._unsynced and state is not None:
            # 잔고 지연 구간: DB 체결 기록(전량 청산 직후면 0주) 이하로만 매도 → 지연 잔고로 중복 매도 방지
            held = min(held, max(0, int(state.get("qty") or 0)))
        open_sell = sum(max(0, int(o["qty"]) - int(o["filled_qty"] or 0)) for o in open_orders
                        if o["code"] == code and o["side"] == "SELL")
        return max(0, min(int(h["ord_psbl_qty"]), held - open_sell))

    def _manage_one(self, now: datetime, trade_date: str, h: dict[str, Any], open_orders: list[dict[str, Any]],
                    pending: set[str]) -> None:
        code = h["code"]
        state = self.db.get_position(code)
        if state is None:
            return
        if code in self._unsynced and int(state.get("qty") or 0) <= 0:
            return   # 방금 전량 청산 체결됨 (잔고만 아직 이전 수량) → 관리할 보유분 없음
        # 주문 판단 가격은 항상 HTTPS(REST) 잔고/시세 기준. 실시간(ws, 비암호화) 시세는 루프를 깨우는 용도로만 사용
        price = h["current_price"]
        if price <= 0:
            try:
                price = self.client.get_current_price(code)["price"]
            except KISAPIError as exc:
                self._handle_error("price", exc)
                return
        if code in self._unsynced and int(state.get("qty") or 0) > 0:
            # 잔고 반영 지연: 지연된 잔고 대신 검증된 체결 기록(DB)의 수량·평균단가로 판단
            qty_now, avg_now = int(state["qty"]), float(state["avg_price"])
        else:
            qty_now, avg_now = h["qty"], h["avg_price"] or state["avg_price"]
        pos = PositionState(code, qty_now, avg_now, float(state["highest_price"]), bool(state["partial_taken"]))
        prev_high = pos.highest_price
        sig = evaluate_exit(pos, price, self.clock(), self.params)
        if pos.highest_price > prev_high:
            self.db.upsert_position(code, entry_date=state["entry_date"], avg_price=pos.avg_price,
                                    highest_price=pos.highest_price, partial_taken=pos.partial_taken)
        self._set_exit_watch(code, pos.avg_price, pos.highest_price, pos.partial_taken)
        sellable = self._sellable_qty(code, h, state, open_orders)
        if h["qty"] > 0 and self._dart_severe(trade_date, code):
            # 중대 악재 공시 = 긴급 전량 청산 (익절 등 다른 신호보다 우선). 미체결 매수는 취소하고 매도가능 잔량 매도
            for o in open_orders:
                if o["code"] == code and o["side"] == "BUY" and o["odno"] and self._cancel_order(o):
                    self.log.warning("%s 공시 청산 위해 미체결 매수 취소 요청 %s", code, o["odno"])
            if sellable > 0:
                self._place(trade_date, code, "SELL", sellable, price, DART_EXIT)
            return
        if sig.action == ExitAction.NONE:
            # 기술적 청산 신호가 없을 때만 AI 뉴스 청산 검토 (두 AI 모두 확신 있는 악재)
            if code not in pending and sellable > 0 and self._ai_exit_signal(trade_date, code):
                self.log.warning("%s AI 뉴스 청산: 두 AI 모두 강한 악재 판단", code)
                self._place(trade_date, code, "SELL", sellable, price, AI_NEWS_EXIT)
            return
        if code in pending:
            if sig.action not in self.URGENT_EXITS:
                return  # 익절 등 비긴급 신호는 기존 주문 처리 후 다음 사이클에
            # 긴급 청산(손절/마감/트레일링): 미체결 매수 잔량 취소 → 이미 체결된 매도가능수량만 즉시 매도
            # ord_psbl_qty 는 증권사가 미체결 매도 수량을 제외해 계산하므로 중복 매도(초과 매도)가 생기지 않음
            for o in open_orders:
                if o["code"] == code and o["side"] == "BUY" and o["odno"] and self._cancel_order(o):
                    self.log.warning("%s 긴급청산 위해 미체결 매수 취소 요청 %s", code, o["odno"])
            qty = sellable
        elif sig.action == ExitAction.TAKE_PROFIT_PARTIAL:
            target = int(state.get("tp_target_qty") or 0)
            if target <= 0:
                target = sig.qty
                self.db.set_tp_target(code, target)
            remaining = target - int(state.get("tp_filled_qty") or 0)
            if remaining <= 0:  # 이미 목표 충족 (DB 플래그 갱신 지연 대비)
                self.db.add_tp_fill(code, 0)
                return
            qty = min(remaining, sellable)
        else:
            qty = min(sig.qty, sellable)
        if qty <= 0:
            self.log.warning("%s 매도 가능 수량 0주 (보유 %d) → 다음 사이클 재시도", code, h["qty"])
            return
        self.log.info("%s 청산 신호: %s (%s)", code, sig.action.value, sig.reason)
        self._place(trade_date, code, "SELL", qty, price, sig.action.value)

    def _dart_severe(self, trade_date: str, code: str) -> bool:
        """보유 종목에 중대 악재 공시(상장폐지·횡령·감사의견 거절 등) → 청산 신호."""
        if self.dart is None or not self.dart_exit_severe:
            return False
        level, why = self.dart.check(code, trade_date)
        if level != "severe":
            return False
        self._note_once(f"{trade_date}:dartexit:{code}", f"{code} 중대 악재 공시 {why} → 보유 물량 청산")
        return True

    def _ai_exit_signal(self, trade_date: str, code: str) -> bool:
        if self.ai is None or not self.ai.trading_enabled or not bool(self.cfg.ai.get("exit_on_consensus_negative", True)):
            return False
        c = self._ai_consensus(trade_date)
        return decide_for_stock(c, code, min_confidence=float(self.cfg.ai["min_confidence"])).exit_signal

    def _liquidate_all(self, trade_date: str, balance: dict[str, Any], reason: str) -> None:
        if trade_date not in self._kill_notified:
            state = self.db.get_daily_state(trade_date)
            self.notifier.error(f"KILL-SWITCH 발동: {state.get('kill_reason')} → 전 종목 청산 및 당일 신규 매수 중단")
            self._kill_notified.add(trade_date)
        for o in self.db.open_orders():  # 미체결 매수 주문 취소
            if o["side"] == "BUY" and o["odno"]:
                self._cancel_order(o)
        # 미체결 매도(예: 분할익절 대기)가 있어도 나머지 잔량은 청산.
        # ord_psbl_qty 는 증권사가 이미 접수된 매도 수량을 제외해 계산하므로 초과 매도가 생기지 않음.
        for h in balance["holdings"]:
            if not self.manage_external and self.db.get_position(h["code"]) is None:
                continue
            try:
                qty = self._sellable_qty(h["code"], h, self.db.get_position(h["code"]), self.db.open_orders())
                if qty > 0:
                    self._place(trade_date, h["code"], "SELL", qty, h["current_price"], reason)
            except Exception as exc:  # noqa: BLE001 - 한 종목 실패가 나머지 청산을 막지 않도록
                self._handle_error(f"liquidate:{h.get('code')}", exc, extra="나머지 종목 청산은 계속")

    # ==================================================================
    # 신규 진입
    # ==================================================================
    def _get_history(self, code: str, trade_date: str) -> list[dict[str, Any]]:
        cached = self._history_cache.get(code)
        if cached and cached[0] == trade_date:
            return cached[1]
        # 필요한 거래일 수(min_history)를 달력일로 넉넉히 환산 (주말/공휴일 고려 ×1.6 + 여유 30일)
        # RSI(지수평활) 값이 백테스트와 같도록 최소 60거래일은 확보
        days = int(max(self.params.min_history, 60) * 1.6) + 30
        start = (datetime.strptime(trade_date, "%Y%m%d") - timedelta(days=days)).strftime("%Y%m%d")
        rows = [r for r in self.client.get_daily_ohlcv_range(code, start, trade_date) if r["date"] < trade_date]
        if len(rows) < self.params.min_history:
            self.log.warning("%s 일봉 데이터 부족: %d/%d일 (신규 상장 등)", code, len(rows), self.params.min_history)
        self._history_cache[code] = (trade_date, rows)
        return rows

    UNSETTLED_WINDOW_SEC = 300

    def _recent_fill_codes(self, trade_date: str, side: str | None = None) -> set[str]:
        """최근 UNSETTLED_WINDOW_SEC 안에 체결이 기록된 종목 (증권사 잔고 반영이 늦을 수 있는 구간)."""
        cutoff = (self.clock() - timedelta(seconds=self.UNSETTLED_WINDOW_SEC)).isoformat(timespec="seconds")
        sql = "SELECT DISTINCT code FROM orders WHERE trade_date=? AND filled_qty>0 AND updated_ts>=?"
        params: tuple[Any, ...] = (trade_date, cutoff)
        if side:
            sql += " AND side=?"
            params += (side,)
        try:
            return {r["code"] for r in self.db._query(sql, params)}
        except Exception as exc:  # noqa: BLE001 - 보조 확인이므로 실패해도 계속
            self.log.debug("최근 체결 조회 실패: %s", exc)
            return set()

    def _unsynced_codes(self, trade_date: str, held: dict[str, dict[str, Any]]) -> set[str]:
        """최근 체결이 있는데 증권사 잔고(수량)가 DB 체결 기록과 아직 다른 종목 → 잔고로 덮어쓰지 않음."""
        out = set()
        for code in self._recent_fill_codes(trade_date):
            st = self.db.get_position(code)
            if st is None:
                continue
            db_qty = int(st.get("qty") or 0)
            bal_qty = int(held[code]["qty"]) if code in held else 0
            if db_qty != bal_qty:
                out.add(code)
        return out

    def _unsettled_buy_codes(self, trade_date: str, holding_codes: set[str]) -> set[str]:
        """체결은 확인됐지만 증권사 잔고에 아직 안 잡힌 매수 종목 (잔고 반영 지연 대비 → 보유로 간주)."""
        codes = set()
        for code in self._recent_fill_codes(trade_date, "BUY"):
            st = self.db.get_position(code)
            if code not in holding_codes and st is not None and int(st.get("qty") or 0) > 0:
                codes.add(code)
        return codes

    def _scan_entries(self, trade_date: str, balance: dict[str, Any]) -> None:
        holding_codes = {h["code"] for h in balance["holdings"]}
        holding_codes |= self._unsettled_buy_codes(trade_date, holding_codes)
        pending = self._pending_codes()
        num_positions = len(holding_codes | pending)
        equity = balance["total_equity"]
        reserved_cash = 0.0  # 이번 스캔에서 접수/불확실 처리된 매수 금액 (보수적으로 차감)
        consensus = self._ai_consensus(trade_date)
        min_conf = float(self.cfg.ai["min_confidence"])
        buy_conf = float(self.cfg.ai["buy_confidence"])
        if self.insights.enabled and f"{trade_date}:learn" not in self._insight_logged:
            self._note_once(f"{trade_date}:learn", self.insights.summary(trade_date))
        halt = self.insights.daily_halt(trade_date)
        if halt:
            self._note_once(f"{trade_date}:halt", halt)
            return
        # 시장 전체 흐름 (KOSPI·KOSDAQ): 급락일 신규 매수 중단, 약세면 규모 축소
        mkt = self.insights.market_check(trade_date, _time.monotonic())
        if not mkt.allow:
            self._note_once(f"{trade_date}:mkt", mkt.reason)
            return
        codes = self._scan_codes(trade_date)
        if self._entry_status_day != trade_date:
            self._entry_status.clear()
            self._entry_status_day = trade_date
        for gone in [c for c in self._entry_status if c not in codes]:
            del self._entry_status[gone]
        status = self._entry_status
        offset = self._scan_offset % len(codes) if codes else 0
        rotated = codes[offset:] + codes[:offset]
        started = _time.monotonic()
        self._scan_offset = 0
        for idx, code in enumerate(rotated):
            if not self._running:          # 종료 요청 → 신규 매수 탐색 중단 (청산 주문은 영향 없음)
                break
            # 시간 예산 초과 시 탐색을 멈추고 다음 사이클에 이어서 진행 → 손절/Kill-Switch 감시가 밀리지 않음
            if _time.monotonic() - started > self.scan_budget_sec:
                self._scan_offset = (offset + idx) % len(codes)
                self._last_scan = -1e9
                self.log.debug("진입 탐색 시간 예산(%.0f초) 초과 → %s 부터 다음 사이클에 이어서", self.scan_budget_sec, code)
                break
            ok, why = self.risk.can_buy(code, trade_date=trade_date, holding_codes=holding_codes,
                                        pending_codes=pending, num_positions=num_positions)
            if not ok:
                if why.startswith("최대") or why.startswith("Kill"):
                    break
                status[code] = why
                continue
            try:
                history = self._get_history(code, trade_date)
                quote = self.client.get_current_price(code)
            except KISAPIError as exc:
                self._handle_error(f"quote:{code}", exc)
                status[code] = "시세 조회 실패"
                continue
            if quote["trading_halt"] or quote["price"] <= 0:   # 거래정지 / 존재하지 않는 종목코드(AI 후보 검증)
                status[code] = "거래정지/시세 없음"
                continue
            fraction = day_fraction(self.clock(), self.risk.open_time) if self.volume_time_adjust else None
            sig = evaluate_entry(history, quote["open"], quote["price"], quote["volume"], self.params, fraction)
            ai_dec = decide_for_stock(consensus, code, min_confidence=min_conf, buy_confidence=buy_conf)
            entry_kind = "ENTRY"
            if not sig.buy:
                # 기술적 돌파 신호는 없지만 두 AI 모두 강한 호재 → 가벼운 모멘텀 확인 후 적극 매수
                if self.ai_active_buy and ai_dec.allow and ai_dec.strong_buy:
                    msig = evaluate_ai_momentum_entry(history, quote["open"], quote["price"], quote["volume"],
                                                      self.params, fraction)
                    if msig.buy:
                        sig, entry_kind = msig, AI_MOMENTUM
                    else:
                        self.log.debug("%s AI 호재지만 모멘텀 미확인: %s", code, msig.reason)
                        status[code] = "AI 호재·모멘텀 미확인"
                        continue
                else:
                    self.log.debug("%s 진입 보류: %s", code, sig.reason)
                    status[code] = sig.reason
                    continue
            # Both technical and AI entries must respect the same chase limit.
            extension_limit = float(self.cfg.strategy.get('max_breakout_extension_pct', 0))
            if extension_limit > 0:
                target = breakout_target(quote['open'], float(history[-1]['high']),
                                         float(history[-1]['low']), self.params.k)
                guarded = guard_entry(EntrySignal(True, sig.reason, target, sig.details),
                                      quote['price'], extension_limit)
                if not guarded.buy:
                    status[code] = guarded.reason
                    continue
            # 매수 신호 발생 → AI 뉴스 합의로 최종 필터 / 규모 조절
            if not ai_dec.allow:
                status[code] = "신호 발생·AI 보류"
                key = f"{trade_date}:{code}"
                if key not in self._ai_veto_logged:
                    self._ai_veto_logged.add(key)
                    self.notifier.info(f"매수 신호 {code} → AI 판단으로 보류: {ai_dec.reason}")
                continue
            # 추격 매수 방지: 상한가 근접 / 당일 급등 종목
            chase = self.insights.chase_check(quote["price"], float(quote.get("upper_limit") or 0),
                                              history[-1]["close"] if history else None)
            if not chase.allow:
                status[code] = "신호 발생·추격매수 방지"
                self._note_once(f"{trade_date}:chase:{code}", f"매수 신호 {code} → {chase.reason}")
                continue
            if self.market_news is not None:
                pause = self.market_news.pause_reason(self.clock())
                if pause:
                    status[code] = pause
                    self._note_once(f'{trade_date}:news:{code}', f'{code} 신규 매수 보류: {pause}')
                    continue
            # 전자공시(DART): 최근 악재 공시(유상증자·CB·소송·상장폐지 등) 종목은 매수 보류
            if self.dart is not None and self.dart_block_negative:
                level, why = self.dart.check(code, trade_date)
                if level in ("severe", "negative"):
                    status[code] = "신호 발생·악재 공시"
                    self._note_once(f"{trade_date}:dart:{code}", f"매수 신호 {code} → 악재 공시로 보류: {why}")
                    continue
            # 매매 데이터 확인: 과거 매매 기록 학습 + 외국인·기관 수급 + 체결강도 (축소/보류만)
            ins = self.insights.check_entry(trade_date, code, entry_kind)
            if not ins.allow:
                status[code] = "신호 발생·매매 데이터 보류"
                if ins.retry:
                    self.log.info("%s 매수 신호 → 잠시 보류: %s (다음 탐색에서 재확인)", code, ins.reason)
                else:
                    self._note_once(f"{trade_date}:ins:{code}", f"매수 신호 {code} → 매매 데이터 판단으로 보류: {ins.reason}")
                continue
            try:
                orderable = self.client.get_orderable_cash(code, quote["price"])
            except KISAPIError as exc:
                self._handle_error(f"orderable:{code}", exc)
                continue
            cash = max(0.0, float(orderable.get("cash") or 0) - reserved_cash)
            sizing = self.risk.calc_buy_qty(quote["price"], equity, cash)
            # AI 합의·매매 데이터에 따라 축소만 가능 (확대 없음, 20% 한도 유지)
            data_factor = min(1.0, max(0.0, ins.size_factor * mkt.size_factor))
            factor = ai_dec.size_factor * data_factor
            # 고가주(20% 한도로 1~2주)도 축소계수 때문에 0주가 되지 않도록 최소 1주 보장 (한도 안일 때만)
            qty = scale_buy_qty(sizing.qty, factor)
            max_qty = orderable.get("max_qty")
            if max_qty is not None:  # 정상 응답의 0 은 '매수 불가'
                qty = min(qty, int(max_qty))
            if qty <= 0:
                status[code] = "신호 발생·수량 0주"
                if sizing.qty <= 0:
                    why = sizing.reason
                elif not factor > 0:
                    why = f"규모 축소계수 0 (AI {ai_dec.size_factor:g} × 데이터 {data_factor:g})"
                else:
                    why = "증권사 매수가능수량 0주"
                self.log.warning("%s 매수 신호이나 수량 0주: %s (한도 내 수량=%d, 매수가능수량=%s)",
                                 code, why, sizing.qty, max_qty)
                continue
            # 조회 중 AI 분석이 갱신됐을 수 있으므로 최신 합의로 규모를 다시 확인 (축소만 반영)
            latest = decide_for_stock(self._ai_consensus(trade_date), code, min_confidence=min_conf,
                                      buy_confidence=buy_conf)
            if not latest.allow or (entry_kind == AI_MOMENTUM and not latest.strong_buy):
                self.log.info("%s 최신 AI 판단으로 매수 취소: %s", code, latest.reason)
                continue
            if latest.size_factor < ai_dec.size_factor and ai_dec.size_factor > 0:
                qty = scale_buy_qty(qty, latest.size_factor / ai_dec.size_factor)
                if qty <= 0:
                    continue
            limit_price = None
            if self.cfg.mode == 'virtual' and self.cfg.strategy.get('bounded_entry_orders', False):
                # Sizing/flow calls can take seconds. Never chase above the price
                # used for sizing, and let the broker enforce the buy-price cap.
                try:
                    fresh = self.client.get_current_price(code)
                except KISAPIError as exc:
                    self._handle_error(f'entry_recheck:{code}', exc)
                    continue
                if fresh['trading_halt'] or fresh['price'] > quote['price']:
                    status[code] = '주문 직전 가격 상승/거래정지로 보류'
                    continue
                evaluator = evaluate_entry if entry_kind == 'ENTRY' else evaluate_ai_momentum_entry
                fresh_sig = evaluator(history, fresh['open'], fresh['price'], fresh['volume'], self.params,
                                      day_fraction(self.clock()) if self.volume_time_adjust else None)
                if not fresh_sig.buy:
                    status[code] = '주문 직전 신호 소멸'
                    continue
                target = breakout_target(fresh['open'], float(history[-1]['high']), float(history[-1]['low']), self.params.k)
                if extension_limit > 0 and not guard_entry(EntrySignal(True,'',target,{}),fresh['price'],extension_limit).buy:
                    status[code] = '주문 직전 추격 제한'
                    continue
                limit_price = math.floor(fresh['price']/krx_tick(fresh['price']))*krx_tick(fresh['price'])
                if limit_price <= 0 or (entry_kind == 'ENTRY' and limit_price < fresh_sig.target_price):
                    status[code] = '호가단위 내 유효 진입가 없음'
                    continue
                sig = fresh_sig
            d = sig.details
            reason = (f"{entry_kind} 기준가 {sig.target_price:,.0f} / 거래량 {d.get('volume_ratio', 0):.2f}x / "
                      f"RSI {d.get('rsi') or 0:.1f} / AI: {ai_dec.reason}")
            notes = " / ".join(x for x in (mkt.reason, ins.reason) if x)
            if notes:
                reason += f" / 데이터: {notes}"
            news_snapshot = getattr(self.market_news, 'snapshot', {})
            if isinstance(news_snapshot, dict) and news_snapshot.get('snapshot_id'):
                reason += f" / 뉴스 검증: {news_snapshot['snapshot_id']} ({news_snapshot.get('fetched_at', '')})"
            if limit_price is None:
                result = self._place(trade_date, code, "BUY", qty, quote["price"], reason)
            else:
                result = self._place(trade_date, code, "BUY", qty, quote["price"], reason, limit_price=limit_price)
            status[code] = {SUBMITTED:'매수 주문', UNCERTAIN:'접수 여부 확인 중',
                            SKIPPED:'전송 직전 매수 보류', REJECTED:'매수 요청 거절'}.get(result,'매수 상태 확인 필요')
            if result in (SUBMITTED, UNCERTAIN):  # 불확실 주문도 접수됐다고 가정하고 한도에 반영
                pending.add(code)
                num_positions += 1
                reserved_cash += qty * quote["price"]

    # ==================================================================
    # 리포트 / 에러
    # ==================================================================
    def _note_once(self, key: str, msg: str) -> None:
        """같은 안내를 하루 한 번만 매매일지/화면에 기록."""
        if key in self._insight_logged:
            return
        self._insight_logged.add(key)
        self.notifier.info(msg)

    def _maybe_daily_report(self, trade_date: str) -> None:
        state = self.db.get_daily_state(trade_date)
        if state.get("report_done") or state.get("start_equity") is None:
            return
        end_equity = None
        try:
            final_bal = self.client.get_balance()
            end_equity = final_bal["total_equity"]
            # 최종 잔고를 스냅샷으로 저장 → CSV 와 HTML 매매일지가 같은 '마감 확정' 금액/보유현황을 사용
            self.db.record_balance(final_bal["cash"], end_equity, final_bal["holdings"], trade_date=trade_date)
            if final_bal.get('broker_costs'):
                self.db.set_meta('broker_costs:'+trade_date,json.dumps(
                    {**final_bal['broker_costs'],'observed_at':self.clock().isoformat(),'trade_date':trade_date}))
        except KISAPIError as exc:
            self._handle_error("report_balance", exc)
        unsettled = [o for o in self.db.open_orders() if o["trade_date"] == trade_date]
        # 잔고 조회 성공 + 체결 대사 성공 + 당일 미확정 주문 없음 → 그때만 '마감 확정'
        final = end_equity is not None and self._reconcile_ok and not unsettled
        path = self.db.save_daily_report(trade_date, end_equity, mark_done=final)
        if not final:
            why = ("마감 잔고 조회 실패" if end_equity is None else
                   "체결 대사 실패" if not self._reconcile_ok else f"미확정 주문 {len(unsettled)}건")
            self.log.warning("%s → 임시 리포트 저장, 다음 루프에서 재시도: %s", why, path)
            return
        rep = self.db.build_daily_report(trade_date, end_equity)
        pnl = "-" if rep["pnl"] is None else f"{rep['pnl']:+,.0f}원"
        ret = "-" if rep["return_pct"] is None else f"{rep['return_pct']:+.2f}%"
        self.notifier.info(
            f"장 마감 정산: 손익 {pnl} ({ret}), 매수 {rep['buy_count']}건 / 매도 {rep['sell_count']}건, "
            f"{rep['wins']}승 {rep['losses']}패{' · Kill-Switch 발동' if rep['kill_switch'] else ''}")
        if self.doc is not None:
            out = self.doc.maybe_render(trade_date, final=True)
            if out:
                self.log.info("매매일지 마감 확정본 저장: %s", out)

    def _handle_error(self, source: str, exc: BaseException, extra: str = "") -> None:
        self._require_reconciliation_state()
        self._paper_state_failure(exc)
        msg = f"{source}: {type(exc).__name__}: {exc}" + (f" ({extra})" if extra else "")
        self.log.error(msg, exc_info=not isinstance(exc, (KISAPIError, InvalidOrderError)))
        try:
            self.db.record_error(source, msg)
        except Exception:  # noqa: BLE001
            self.log.exception("에러 DB 기록 실패")
        key = f"{source}:{type(exc).__name__}"
        now = _time.monotonic()
        if now - self._last_error.get(key, -1e9) > 300:  # 같은 에러 알림은 5분에 1번
            self._last_error[key] = now
            self.notifier.error(msg)


def _configure_paper_validation(cfg, risk, recorder, fingerprint, clock):
    # The live deployment candidate replaces this helper with a rejection stub.
    if cfg.risk.get('paper_validation', {}).get('enabled') is not True:
        return
    from paper_validation_runtime import configure
    configure(cfg, risk, recorder, fingerprint, clock)


def build_bot(config_path: str | None = None, *, skip_confirm: bool = False) -> TradingBot | None:
    cfg = load_config(config_path)
    if cfg.is_real and (Path(__file__).resolve().parent / 'CANDIDATE-NOT-APPROVED.txt').exists():
        raise ConfigError('Unapproved runtime candidate: live execution is disabled pending acceptance review.')
    if not skip_confirm and not confirm_real_mode(cfg):
        return None
    setup_logging(cfg.path("log_dir"))
    log = get_logger("main")
    secrets = load_secrets()
    log.info("설정 로드 완료: MODE=%s, 서버=%s, %r", cfg.mode, cfg.domain, secrets)
    recorder = TradeRecorder(cfg.path("db_file"), cfg.path("report_dir"))
    fingerprint = account_fingerprint(cfg.mode, secrets.account_no, secrets.account_prdt_cd)
    try:
        recorder.bind_account(fingerprint)
    except AccountMismatchError:
        recorder.close()
        raise
    doc = DailyDocument(recorder, cfg.document_dir, mode=cfg.mode,
                        retention_days=int(cfg.document["retention_days"]),
                        refresh_sec=int(cfg.document["refresh_sec"]))
    notifier = Notifier(recorder, prefix=f"[{'실전' if cfg.is_real else '모의'}]",
                        on_event=lambda td: doc.maybe_render(td, force=True))
    client = build_client(cfg, secrets)
    risk = RiskManager(cfg.risk, cfg.market, recorder, cfg.strategy)
    try:
        _configure_paper_validation(cfg, risk, recorder, fingerprint, now_kst)
    except Exception:
        recorder.close()
        raise
    holder: dict[str, TradingBot] = {}
    advisor = build_advisor(cfg.ai, secrets.anthropic_key, secrets.openai_key, recorder,
                            on_update=lambda c: holder["bot"].on_ai_update(c) if "bot" in holder else None)
    bot = TradingBot(cfg, client, recorder, notifier, risk, doc=doc, ai=advisor)
    bot.account_fp = fingerprint
    holder["bot"] = bot
    if cfg.mode == 'virtual' and cfg.raw.get('free_news', {}).get('enabled'):
        from market_news import MarketNews
        bot.market_news = MarketNews(cfg.path('report_dir'), clock=now_kst,
                                     require_fresh=bool(cfg.raw['free_news'].get('require_fresh', False)))

    # --- 실시간 시세 (웹소켓, 무료) ---
    rt_cfg = cfg.raw.get("realtime", {})
    if rt_cfg.get("enabled"):
        try:
            import websocket  # noqa: F401  (websocket-client 설치 확인)
            bot.feed = RealtimeFeed(client.get_ws_approval_key, str(rt_cfg["url"]),
                                    max_codes=int(rt_cfg["max_codes"]), stale_sec=float(rt_cfg["stale_sec"]))
        except ImportError:
            log.warning("websocket-client 패키지가 없어 실시간 시세를 건너뜁니다 (pip install -r requirements.txt).")
    # --- 전자공시 DART (무료, .env 의 DART_API_KEY) ---
    d_cfg = cfg.raw.get("dart", {})
    if d_cfg.get("enabled"):
        if not secrets.dart_key:
            log.info("DART_API_KEY 가 .env 에 없어 공시 감시를 건너뜁니다.")
        elif not valid_dart_key(secrets.dart_key):
            log.warning("DART_API_KEY 형식 오류(40자리 영문/숫자) → 공시 감시를 건너뜁니다.")
        else:
            bot.dart = DisclosureMonitor(secrets.dart_key, recorder, refresh_sec=float(d_cfg["refresh_sec"]),
                                         lookback_days=int(d_cfg["lookback_days"]), max_pages=int(d_cfg["max_pages"]),
                                         clock=now_kst)
    # --- AI 에 참고자료(공시) + 본인 적중률 피드백 전달, 적중률 낮은 AI 는 표결 가중치 축소 ---
    if bot.dart is not None:
        dart_mon = bot.dart
        advisor.context_provider = lambda td, codes: (
            "[최근 전자공시(DART) - 감시·보유 종목]\n" + s if (s := dart_mon.summary_for_prompt(codes, td)) else "")
    if cfg.ai.get("accuracy_feedback", True):
        advisor.feedback_provider = bot.accuracy.feedback_text
        advisor.unreliable_provider = bot.accuracy.unreliable_providers
    from runtime_evidence import record_runtime_evidence
    record_runtime_evidence(bot, os.getenv('GITHUB_SHA','unknown'), now_kst())
    return bot


def run_check(bot: TradingBot) -> int:
    """주문 없이 연결만 점검: 토큰 발급 → 잔고 조회 → 매매일지 폴더 쓰기 확인."""
    bot._require_reconciliation_state()
    print(f"[1/3] 서버 연결 ({bot.cfg.mode}: {bot.cfg.domain}) ...")
    try:
        bot.client.get_token()
        print("      접근토큰 OK")
        print("[2/3] 계좌 잔고 조회 ...")
        bal = bot.client.get_balance()
    except KISAPIError as exc:
        print(f"      실패: {exc}\n      → .env 의 앱키/시크릿/계좌번호와 MODE(모의/실전 키 구분)를 확인하세요.")
        return 1
    print(f"      예수금 {bal['cash']:,.0f}원 / 총평가 {bal['total_equity']:,.0f}원 / 보유 {len(bal['holdings'])}종목")
    print(f"[3/3] 매매일지 폴더 확인: {bot.cfg.document_dir}")
    try:
        bot.cfg.document_dir.mkdir(parents=True, exist_ok=True)
        probe = bot.cfg.document_dir / ".write_test"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
    except OSError as exc:
        print(f"      쓰기 실패: {exc}")
        return 1
    print("      쓰기 OK")
    names = [a.name for a in bot.ai.analysts] if bot.ai is not None else []
    if not bot.cfg.ai.get("enabled"):
        print("[AI] config.yaml 에서 꺼져 있음 (ai.enabled: false)")
    elif names:
        print(f"[AI] 뉴스 분석 사용: {', '.join(names)} · 분석 시각 {', '.join(bot.cfg.ai['schedule'])} "
              "(실제 호출 테스트: python main.py --ai-test, 비용 발생)")
    else:
        print("[AI] .env 에 ANTHROPIC_API_KEY / OPENAI_API_KEY 가 없어 AI 분석 없이 기술적 규칙만으로 매매합니다.")
    print(f"[AI 적중률] {bot.accuracy.summary(bot.clock().strftime('%Y%m%d'))}")
    if bot.dart is None:
        print("[공시] DART 감시 꺼짐 → .env 에 DART_API_KEY=발급받은40자리키 를 넣으면 자동 사용")
    else:
        try:
            bot.dart.set_codes(bot.cfg.watchlist)
            n = bot.dart.refresh_once()
            print(f"[공시] DART 인증키 OK · 최근 {bot.dart.lookback_days}일 상장사 공시 {n}건 수집")
        except Exception as exc:  # noqa: BLE001
            print(f"[공시] DART 조회 실패: {exc} → .env 의 DART_API_KEY 확인")
    if bot.feed is None:
        print("[실시간] 꺼짐 (realtime.enabled 또는 websocket-client 설치 확인)")
    else:
        bot.feed.set_codes(bot.cfg.watchlist[:3])
        bot.feed.start()
        end = _time.monotonic() + 30   # 첫 접속이 끊기면 자동 재접속(5초 후)까지 기다림
        while _time.monotonic() < end and not bot.feed.ticks:
            _time.sleep(0.5)
        bot.feed.stop()
        print(f"[실시간] 웹소켓 {'수신 OK (' + str(bot.feed.ticks) + '건)' if bot.feed.ticks else '수신 없음(장외 시간이면 정상)'}")
    print("점검 완료 - 주문은 하지 않았습니다.")
    return 0


def run_order_test(bot: TradingBot, code: str, fill_timeout: float = 120.0) -> int:
    """실제 모의투자 서버로 1주 시험 주문: 매수 → 체결 확인 → 매도 → 체결 확인.
    봇의 실제 주문 경로(_place / _reconcile_orders / DB / 매매일지)를 그대로 사용한다.
    결과는 reports/order_test_YYYYMMDD.md 로 저장."""
    now = bot.clock()
    td = now.strftime("%Y%m%d")
    lines: list[str] = [f"# 1주 시험 주문 결과 ({now:%Y-%m-%d %H:%M:%S}, MODE={bot.cfg.mode}, 종목 {code})", ""]

    def step(ok: bool, msg: str) -> None:
        line = f"- {'✅' if ok else '❌'} {msg}"
        print(line, flush=True)
        lines.append(line)

    def finish(code_: int) -> int:
        out = bot.cfg.path("report_dir")
        out.mkdir(parents=True, exist_ok=True)
        path = out / f"order_test_{td}.md"
        lines.append("")
        lines.append(f"**최종 결과: {'성공' if code_ == 0 else '실패'}**")
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        print(f"\n결과 저장: {path}")
        if bot.doc is not None:
            bot.doc.maybe_render(td, force=True)
        return code_

    def wait_fill(order_id: int) -> dict[str, Any] | None:
        deadline = _time.monotonic() + fill_timeout
        while _time.monotonic() < deadline:
            try:
                bot._reconcile_orders(bot.clock(), td, allow_cancel=False)
            except Exception as exc:  # noqa: BLE001
                step(False, f"체결 조회 오류(재시도): {type(exc).__name__}: {exc}")
            row = bot.db._query("SELECT * FROM orders WHERE id=?", (order_id,))
            if row and row[0]["status"] in ("FILLED", "CANCELLED", "REJECTED", "EXPIRED"):
                return dict(row[0])
            _time.sleep(3)
        row = bot.db._query("SELECT * FROM orders WHERE id=?", (order_id,))
        return dict(row[0]) if row else None

    def recover(reason: str) -> int:
        """실패 경로 정리: 미확정 주문 대사 → 시험 매수 미체결분 취소 → 시험으로 산 1주 매도 → 남은 상태를 정확히 보고."""
        step(False, reason)
        lines.append("")
        lines.append("### 자동 정리")
        try:
            bot._reconcile_orders(bot.clock(), td, allow_cancel=False)
            for o in bot.db.open_orders():
                if o["code"] == code and o["reason"] == TEST_ORDER and o["side"] == "BUY" and o["odno"]:
                    ok = bot._cancel(o["org_no"], o["odno"])
                    step(ok, f"시험 매수 미체결 취소 요청 {o['odno']}" + ("" if ok else " (취소할 잔량 없음/실패)"))
            for _ in range(5):
                bal_ = bot._sync_balance(td)
                h_ = next((x for x in bal_["holdings"] if x["code"] == code), None)
                if h_ and int(h_["ord_psbl_qty"]) > 0 and not any(
                        o["code"] == code and o["side"] == "SELL" for o in bot.db.open_orders()):
                    qty_ = min(1, int(h_["ord_psbl_qty"]))     # 시험으로 산 1주만 (시험 전 보유분은 없음을 확인함)
                    r_ = bot._place(td, code, "SELL", qty_, float(h_["current_price"] or 0), TEST_ORDER)
                    step(r_ == SUBMITTED, f"시험 매수분 {qty_}주 매도 주문 ({r_})")
                    if r_ == SUBMITTED:
                        last = bot.db._query("SELECT id FROM orders WHERE code=? AND side='SELL' AND reason=?"
                                             " ORDER BY id DESC LIMIT 1", (code, TEST_ORDER))
                        if last:
                            wait_fill(int(last[0]["id"]))
                    break
                if not h_:
                    break
                _time.sleep(3)
        except Exception as exc:  # noqa: BLE001 - 정리 실패도 결과에 기록
            step(False, f"자동 정리 중 오류: {type(exc).__name__}: {exc}")
        try:
            bot._reconcile_orders(bot.clock(), td, allow_cancel=False)
            left_orders = [o["odno"] or f"id{o['id']}" for o in bot.db.open_orders() if o["code"] == code]
            bal_ = bot._sync_balance(td)
            left_qty = sum(int(x["qty"]) for x in bal_["holdings"] if x["code"] == code)
        except Exception as exc:  # noqa: BLE001
            step(False, f"최종 상태 확인 실패: {exc} → 증권사 앱/HTS 에서 {code} 보유·미체결을 직접 확인하세요")
            return finish(1)
        if left_orders or left_qty:
            step(False, f"정리 미완료: 보유 {left_qty}주, 미확정 주문 {left_orders or '없음'} → "
                        f"매매 봇이 실행 중이면 15:15 장마감 청산이 정리하고, 아니면 증권사 앱/HTS 에서 직접 정리하세요")
        else:
            step(True, "정리 완료: 시험 종목 보유·미체결 주문 없음")
        return finish(1)

    if bot.cfg.is_real:
        step(False, "실전(real) 모드에서는 시험 주문을 실행하지 않습니다.")
        return finish(1)
    if not re.fullmatch(r"\d{6}", code):
        step(False, f"종목코드 형식 오류: {code!r}")
        return finish(1)
    if not (bot.risk.is_market_open(now) and is_entry_time(now, bot.params)):
        step(False, f"매수 가능 시간이 아닙니다 ({now:%H:%M}, 허용 {bot.params.entry_start_time:%H:%M}~"
                    f"{bot.params.entry_end_time:%H:%M}, 휴장일 제외)")
        return finish(1)
    bot.ai = None   # 주문 흐름 점검이 목적이므로 AI 필터는 끔 (손절/Kill-Switch 등 다른 안전장치는 그대로)
    try:
        bal = bot._sync_balance(td)
        bot.risk.init_day(td, bal["total_equity"])
        step(True, f"잔고 조회: 예수금 {bal['cash']:,.0f}원 / 총평가 {bal['total_equity']:,.0f}원 / 보유 {len(bal['holdings'])}종목")
        if any(h["code"] == code for h in bal["holdings"]):
            step(False, f"{code} 를 이미 보유 중이라 시험을 중단합니다 (기존 보유분은 건드리지 않음).")
            return finish(1)
        if any(o["code"] == code for o in bot.db.open_orders()):
            step(False, f"{code} 에 미체결 주문이 있어 시험을 중단합니다.")
            return finish(1)
        q = bot.client.get_current_price(code)
        step(q["price"] > 0, f"현재가 조회: {code} {q['price']:,.0f}원")
        if q["price"] <= 0 or q["trading_halt"]:
            return finish(1)
        orderable = bot.client.get_orderable_cash(code, q["price"])
        step(True, f"매수가능 조회: 주문가능현금 {orderable.get('cash')}, 매수가능수량 {orderable.get('max_qty')}")
    except KISAPIError as exc:
        step(False, f"사전 조회 실패: {exc}")
        return finish(1)

    def trade_flow() -> int:
        # 1) 매수
        res = bot._place(td, code, "BUY", 1, q["price"], TEST_ORDER)
        buy = bot.db._query("SELECT * FROM orders WHERE code=? AND side='BUY' AND reason=? ORDER BY id DESC LIMIT 1",
                            (code, TEST_ORDER))
        if res != SUBMITTED or not buy:
            msg = buy[0]["message"] if buy else ""
            fail = f"매수 주문 접수 실패 (결과 {res}): {msg}  ← TR_ID/주문 파라미터 확인 필요 (TR {bot.client.tr('buy')})"
            if buy and buy[0]["status"] in ("PENDING_SUBMIT", "UNCERTAIN", "SUBMITTED"):
                wait_fill(int(buy[0]["id"]))        # 응답 유실 → 실제로 접수/체결됐는지 대사 후 정리
                return recover(fail)
            step(False, fail)
            return finish(1)
        step(True, f"매수 주문 접수: TR {bot.client.tr('buy')}, 주문번호 {buy[0]['odno']}")
        b = wait_fill(int(buy[0]["id"]))
        if not b or b["status"] != "FILLED":
            return recover(f"매수 체결 확인 실패 (상태 {b and b['status']})")
        step(True, f"매수 체결 확인: {b['filled_qty']}주 @ {b['avg_fill_price']:,.0f}원 (체결조회 필드 파싱 정상)")

        # 2) 잔고 반영 확인 (매도가능수량)
        sellable = 0
        for _ in range(10):
            bal = bot._sync_balance(td)
            h = next((x for x in bal["holdings"] if x["code"] == code), None)
            sellable = int(h["ord_psbl_qty"]) if h else 0
            if sellable >= 1:
                break
            _time.sleep(3)
        step(sellable >= 1, f"잔고 반영 확인: 매도가능 {sellable}주")
        if sellable < 1:
            return recover("잔고에 반영되지 않아 매도를 진행하지 못했습니다")

        # 3) 매도
        res = bot._place(td, code, "SELL", 1, q["price"], TEST_ORDER)
        sell = bot.db._query("SELECT * FROM orders WHERE code=? AND side='SELL' AND reason=? ORDER BY id DESC LIMIT 1",
                             (code, TEST_ORDER))
        if res != SUBMITTED or not sell:
            msg = sell[0]["message"] if sell else ""
            if sell and sell[0]["status"] in ("PENDING_SUBMIT", "UNCERTAIN", "SUBMITTED"):
                wait_fill(int(sell[0]["id"]))
            return recover(f"매도 주문 접수 실패 (결과 {res}): {msg}  ← TR {bot.client.tr('sell')} 확인 필요")
        step(True, f"매도 주문 접수: TR {bot.client.tr('sell')}, 주문번호 {sell[0]['odno']}")
        s = wait_fill(int(sell[0]["id"]))
        if not s or s["status"] != "FILLED":
            return recover(f"매도 체결 확인 실패 (상태 {s and s['status']})")
        ex = bot.db._query("SELECT pnl FROM executions WHERE odno=? AND side='SELL'", (s["odno"],))
        pnl = ex[0]["pnl"] if ex else None
        step(True, f"매도 체결 확인: {s['filled_qty']}주 @ {s['avg_fill_price']:,.0f}원"
                   + (f", 실현손익 {pnl:+,.0f}원 (수수료 제외)" if pnl is not None else ""))
        left = bot.db.get_position(code)
        closed = left is None or int(left.get("qty") or 0) <= 0   # 수량 0 행은 잔고 확인 후 자동 정리됨
        step(closed, "포지션 정리 확인: DB 보유 수량 0주" if closed else f"포지션 잔존: {left}")
        lines.append("")
        lines.append("주문 접수 → 체결조회 → 잔고 반영 → 매도 → 체결조회 → 포지션 정리까지 실제 서버로 검증했습니다.")
        return finish(0 if closed else 1)

    # 매수 이후 어느 단계에서 예외가 나도(잔고 조회 실패 등) 시험 매수분을 정리하고 실패로 종료
    try:
        return trade_flow()
    except ReconciliationStatePersistenceError:
        raise
    except Exception as exc:  # noqa: BLE001
        return recover(f"시험 주문 진행 중 오류: {type(exc).__name__}: {exc}")


def run_ai_test(bot: TradingBot) -> int:
    """AI 뉴스 분석을 지금 1회 실행해서 결과를 보여준다 (API 비용 발생, 주문 없음)."""
    if bot.ai is None or not bot.ai.enabled:
        print("AI 분석이 꺼져 있거나 API 키가 없습니다 (.env 의 ANTHROPIC_API_KEY / OPENAI_API_KEY 확인).")
        return 1
    print(f"AI 뉴스 분석 실행 중 ({', '.join(a.name for a in bot.ai.analysts)}) - 1~5분 걸릴 수 있습니다...")
    holdings = [p["code"] for p in bot.db.all_positions()]
    c = bot.ai.run_now(bot.clock(), bot.cfg.watchlist, holdings)
    for name, err in c.errors.items():
        print(f"  ✗ {name} 실패: {err}")
    for b in c.briefings:
        print(f"\n■ {b.provider}: 시장 {b.market_outlook} (확신 {b.market_confidence:.0%}) · {b.cost_note}")
        print(f"  {b.market_summary}")
        for code, v in b.stocks.items():
            print(f"  - {code} {v['name']}: {v['stance']} ({v['confidence']:.0%}) {v['reason']}")
    if c.available:
        print(f"\n→ 합의: 신규매수 {'중단' if c.block_new_buys else '허용'}, 시장 규모계수 {c.market_size_factor:.0%}, "
              f"공통 추천 {[x['code'] for x in c.extra_candidates] or '없음'}")
        if bot.doc is not None:
            out = bot.doc.maybe_render(bot.clock().strftime("%Y%m%d"), force=True)
            if out:
                print(f"매매일지에 반영: {out}")
    return 0 if c.available else 1


def main(argv: list[str] | None = None) -> int:
    if (Path(__file__).resolve().parent / '.trading-disabled').exists():
        print('Trading is disabled in this installation: ownership transferred to another host.')
        return 3
    ap = argparse.ArgumentParser(description="KIS 국내주식 자동매매 봇")
    ap.add_argument("--config", default=None, help="config.yaml 경로")
    ap.add_argument("--once", action="store_true", help="한 사이클만 실행")
    ap.add_argument("--check", action="store_true", help="주문 없이 연결/잔고/일지 폴더만 점검")
    ap.add_argument("--ai-test", action="store_true", help="AI 뉴스 분석 1회 실행 (API 비용 발생, 주문 없음)")
    ap.add_argument("--test-order", metavar="CODE", default=None,
                    help="모의투자 1주 시험 주문 (매수→체결→매도→체결 검증, 실행 중인 봇은 먼저 중지)")
    ap.add_argument("--exit-at", default=None, metavar="HH:MM", help="당일 이 시각에 안전 종료 (예: 15:50)")
    args = ap.parse_args(argv)
    exit_at = None
    if args.exit_at:
        try:
            exit_at = parse_hhmm(args.exit_at)
        except ConfigError as exc:
            print(f"[인자 오류] {exc}")
            return 2
    try:
        bot = build_bot(args.config)
    except (ConfigError, AccountMismatchError) as exc:
        print(f"[설정 오류] {exc}")
        return 2
    except ReconciliationStatePersistenceError as exc:
        print(f"[안전 상태 오류] {exc}")
        return 1
    except KISAPIError as exc:
        print(f"[API 오류] {exc}")
        return 1
    if bot is None:
        return 1
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, bot.stop)
    try:
        if args.check:
            return run_check(bot)
        if args.ai_test:
            return run_ai_test(bot)
        today = bot.clock()
        if exit_at is not None and not bot.risk.is_trading_day(today.date()) and not bot.db.open_orders():
            # 자동 실행(로그온/스케줄)이 주말·공휴일에 걸린 경우: 창을 띄워 둘 필요 없이 바로 종료
            print(f"오늘({today:%Y-%m-%d})은 휴장일입니다 → 자동매매를 실행하지 않고 종료합니다.")
            return 0
        # 같은 계좌/DB 로 봇이 두 개 돌면 프로세스별 주문 잠금이 서로를 못 봐서 중복 주문 → 단일 실행 보장
        # 잠금 키 = MODE+계좌+상품코드 지문 (DB 경로를 바꿔도 같은 계좌의 두 번째 봇은 차단)
        if bot.account_fp and not instance_lock.acquire(lock_path_for(bot.account_fp)):
            print("[중복 실행 차단] 같은 계좌의 자동매매 봇이 이미 실행 중입니다. 기존 창을 확인하세요.")
            return 3
        if args.test_order:
            return run_order_test(bot, str(args.test_order).strip())
        if args.once:
            active = bot.run_once(bot.clock())
            print("장중 사이클 실행 완료" if active else "장 운영시간 외 → 대기 모드 (주문 없음)")
        else:
            if disable_console_quick_edit():
                bot.log.info("콘솔 빠른 편집 모드 해제 (창을 클릭/드래그해도 봇이 멈추지 않음)")
            if keep_system_awake(True):
                bot.log.info("봇 실행 중 PC 절전 방지 켜짐 (종료 시 자동 해제)")
            bot.run_forever(exit_at=exit_at)
    except ReconciliationStatePersistenceError as exc:
        # A nonzero child exit preserves the runner's durable dirty marker.
        # A safety-state write failure must never become a clean handoff.
        print(f"[안전 상태 오류] {exc}")
        return 1
    finally:
        keep_system_awake(False)
        instance_lock.release()
        bot.notifier.close()
        bot.db.close()
    return 0


def lock_path_for(fingerprint: str) -> Path:
    # Use one account lock location for all configs in this installation.
    # Windows scheduled/user/sandbox processes can have different LocalAppData ACLs.
    base = Path(__file__).resolve().parent / '.locks'
    return base / f"{fingerprint}.lock"


def keep_system_awake(enable: bool) -> bool:
    """Windows 절전 방지 (봇 프로세스가 살아 있는 동안만 유효, 시스템 설정은 바꾸지 않음).
    장중에 PC 가 절전 모드로 들어가면 봇도 멈춰 손절/매매를 못 하므로 실행 중에는 절전을 막는다.
    ※ 노트북 덮개를 닫을 때의 절전은 Windows 전원 설정이 우선할 수 있다."""
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001
        flags = ES_CONTINUOUS | (ES_SYSTEM_REQUIRED if enable else 0)
        return bool(ctypes.windll.kernel32.SetThreadExecutionState(flags))
    except Exception:  # noqa: BLE001 - 실패해도 매매에는 영향 없음
        return False


class InstanceLock:
    """OS 파일 잠금 기반 단일 실행 보장 (프로세스가 비정상 종료돼도 OS 가 잠금을 자동 해제)."""

    def __init__(self) -> None:
        self._fh: Any = None

    def acquire(self, path: Path) -> bool:
        if self._fh is not None:
            return True
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            fh = open(path, "a+b")
        except OSError:
            return False
        try:
            fh.seek(0)
            if sys.platform == "win32":
                import msvcrt
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fh.close()
            return False
        self._fh = fh
        return True

    def release(self) -> None:
        if self._fh is None:
            return
        try:
            self._fh.seek(0)
            if sys.platform == "win32":
                import msvcrt
                msvcrt.locking(self._fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            self._fh.close()
            self._fh = None


instance_lock = InstanceLock()


if __name__ == "__main__":
    sys.exit(main())
