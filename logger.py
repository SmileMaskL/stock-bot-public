"""로깅(날짜별 파일) + SQLite 영구 기록 + 일일 리포트 CSV.

이 모듈은 다른 봇 모듈을 import 하지 않는다 (순환 참조 방지).
"""
from __future__ import annotations

import atexit
import csv
import json
import logging
import logging.handlers
import math
import queue
import re
import sqlite3
import sys
import threading
from datetime import datetime
from pathlib import Path
from contextlib import contextmanager
from typing import Any, Iterable, Iterator
from zoneinfo import ZoneInfo

KST = ZoneInfo("Asia/Seoul")
LOGGER_NAME = "stockbot"

# 로그에 토큰/키가 섞여 들어가는 사고를 막기 위한 마스킹 패턴
_SECRET_PATTERNS = [
    re.compile(r"(Bearer\s+)[A-Za-z0-9\-_.=]+"),
    # 큰따옴표·작은따옴표·따옴표 없음 모두 처리 (예: {"appsecret": "x"}, {'appsecret': 'x'}, appsecret=x)
    re.compile(r"([\"']?(?:appkey|app_key|appsecret|app_secret|access_token|authorization|secretkey|approval_key|"
               r"crtfc_key|api_key|account_no|account_number|cano)[\"']?\s*[:=]\s*[\"']?)[^\"',\s}]+", re.I),
    re.compile(r"(bot)\d+:[A-Za-z0-9_\-]+"),
    re.compile(r"(sk-)[A-Za-z0-9_\-]{8,}"),            # OpenAI / Anthropic API 키 (sk-..., sk-ant-...)
    re.compile(r"([\"']?x-api-key[\"']?\s*[:=]\s*[\"']?)[^\"',\s}]+", re.I),
]


def redact(text: str) -> str:
    for pat in _SECRET_PATTERNS:
        text = pat.sub(lambda m: m.group(1) + "***", text)
    return text


class RedactingFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record))


class DailyFileHandler(logging.Handler):
    """logs/bot_YYYYMMDD.log 로 날짜가 바뀌면 자동으로 새 파일에 기록."""

    def __init__(self, log_dir: Path, prefix: str = "bot") -> None:
        super().__init__()
        self.log_dir = Path(log_dir)
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.prefix = prefix
        self._date: str | None = None
        self._stream = None

    def _ensure_stream(self) -> None:
        today = datetime.now(KST).strftime("%Y%m%d")
        if today != self._date or self._stream is None:
            if self._stream:
                self._stream.close()
            self._date = today
            self._stream = open(self.log_dir / f"{self.prefix}_{today}.log", "a", encoding="utf-8")

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = self.format(record)
            self.acquire()
            try:
                self._ensure_stream()
                self._stream.write(msg + "\n")
                self._stream.flush()
            finally:
                self.release()
        except Exception:  # noqa: BLE001 - 로깅 실패가 봇을 죽이면 안 됨
            self.handleError(record)

    def close(self) -> None:
        self.acquire()
        try:
            if self._stream:
                self._stream.close()
                self._stream = None
        finally:
            self.release()
        super().close()


_console_listener: logging.handlers.QueueListener | None = None


def disable_console_quick_edit() -> bool:
    """Windows 콘솔 '빠른 편집 모드' 끄기.
    켜져 있으면 창에서 마우스로 글자를 드래그하는 순간 화면 출력이 멈추고, 출력하던 프로그램 전체가 일시정지된다."""
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-10)          # STD_INPUT_HANDLE
        mode = ctypes.c_uint32()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        ENABLE_QUICK_EDIT_MODE, ENABLE_EXTENDED_FLAGS = 0x0040, 0x0080
        return bool(kernel32.SetConsoleMode(handle, (mode.value & ~ENABLE_QUICK_EDIT_MODE) | ENABLE_EXTENDED_FLAGS))
    except Exception:  # noqa: BLE001 - 콘솔이 없거나 권한 문제여도 봇 동작에는 영향 없음
        return False


def _stop_console_listener() -> None:
    global _console_listener
    if _console_listener is not None:
        try:
            _console_listener.stop()   # 남은 화면 출력 flush
        except Exception:  # noqa: BLE001
            pass
        _console_listener = None


def setup_logging(log_dir: str | Path = "logs", level: int = logging.INFO) -> logging.Logger:
    """파일 로그는 즉시 기록, 화면(콘솔) 출력은 별도 스레드로 분리.
    → 콘솔 창이 멈춰도(텍스트 드래그 선택 등) 매매 루프는 절대 멈추지 않는다."""
    global _console_listener
    logger = logging.getLogger(LOGGER_NAME)
    logger.setLevel(level)
    for h in list(logger.handlers):
        logger.removeHandler(h)
        h.close()
    _stop_console_listener()
    fmt = RedactingFormatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s", "%Y-%m-%d %H:%M:%S")
    fh = DailyFileHandler(Path(log_dir))
    fh.setFormatter(fmt)
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    q: queue.SimpleQueue = queue.SimpleQueue()
    _console_listener = logging.handlers.QueueListener(q, sh, respect_handler_level=True)
    _console_listener.start()
    atexit.register(_stop_console_listener)
    logger.addHandler(fh)
    logger.addHandler(logging.handlers.QueueHandler(q))
    logger.propagate = False
    return logger


def get_logger(child: str | None = None) -> logging.Logger:
    return logging.getLogger(f"{LOGGER_NAME}.{child}" if child else LOGGER_NAME)


# ---------------------------------------------------------------------------
# SQLite 기록
# ---------------------------------------------------------------------------
SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    trade_date TEXT NOT NULL,
    code TEXT NOT NULL,
    side TEXT NOT NULL,              -- BUY / SELL
    qty INTEGER NOT NULL,
    price REAL NOT NULL,             -- 주문 시점 기준가 (시장가 주문은 참고용)
    order_type TEXT NOT NULL,        -- MARKET / LIMIT
    reason TEXT,
    odno TEXT,                       -- 주문번호
    org_no TEXT,                     -- 주문조직번호(KRX_FWDG_ORD_ORGNO)
    status TEXT NOT NULL,            -- SUBMITTED / PARTIAL / UNCERTAIN / FILLED / CANCELLED / REJECTED / EXPIRED
    filled_qty INTEGER NOT NULL DEFAULT 0,
    avg_fill_price REAL NOT NULL DEFAULT 0,
    message TEXT,
    updated_ts TEXT
);
CREATE INDEX IF NOT EXISTS idx_orders_status ON orders(status);
CREATE INDEX IF NOT EXISTS idx_orders_date ON orders(trade_date);

CREATE TABLE IF NOT EXISTS executions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    trade_date TEXT NOT NULL,
    order_id INTEGER,
    odno TEXT,
    code TEXT NOT NULL,
    side TEXT NOT NULL,
    qty INTEGER NOT NULL,
    price REAL NOT NULL,
    reason TEXT
);

CREATE TABLE IF NOT EXISTS balances (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    trade_date TEXT NOT NULL,
    cash REAL NOT NULL,
    total_equity REAL NOT NULL,
    holdings_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS errors (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    source TEXT,
    message TEXT
);

CREATE TABLE IF NOT EXISTS daily_state (
    trade_date TEXT PRIMARY KEY,
    start_equity REAL,
    kill_switch INTEGER NOT NULL DEFAULT 0,
    kill_reason TEXT,
    report_done INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS positions (
    code TEXT PRIMARY KEY,
    entry_date TEXT NOT NULL,
    avg_price REAL NOT NULL,
    highest_price REAL NOT NULL,
    partial_taken INTEGER NOT NULL DEFAULT 0,
    updated_ts TEXT
);

CREATE TABLE IF NOT EXISTS daily_reports (
    trade_date TEXT PRIMARY KEY,
    start_equity REAL,
    end_equity REAL,
    pnl REAL,
    return_pct REAL,
    buy_count INTEGER,
    sell_count INTEGER,
    realized_trades INTEGER,
    wins INTEGER,
    losses INTEGER,
    kill_switch INTEGER
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    trade_date TEXT NOT NULL,
    level TEXT NOT NULL,             -- INFO / TRADE / ERROR
    message TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_date ON events(trade_date);

CREATE TABLE IF NOT EXISTS ai_briefings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    trade_date TEXT NOT NULL,
    payload TEXT NOT NULL            -- 두 AI 의 분석 결과 + 합의 (JSON)
);
CREATE INDEX IF NOT EXISTS idx_ai_date ON ai_briefings(trade_date);

CREATE TABLE IF NOT EXISTS ai_accuracy (    -- AI 판단 사후 채점 (장 마감 후 실제 등락과 비교)
    trade_date TEXT NOT NULL,
    provider TEXT NOT NULL,
    code TEXT NOT NULL,              -- 종목코드 또는 MARKET(시장 전망)
    stance TEXT NOT NULL,
    confidence REAL NOT NULL,
    ret_pct REAL NOT NULL,
    hit INTEGER NOT NULL,
    PRIMARY KEY (trade_date, provider, code)
);

CREATE TABLE IF NOT EXISTS disclosures (    -- DART 전자공시 (감시·보유 종목 판단용)
    rcept_no TEXT PRIMARY KEY,
    rcept_dt TEXT NOT NULL,
    stock_code TEXT NOT NULL,
    corp_name TEXT,
    report_nm TEXT NOT NULL,
    severity TEXT NOT NULL           -- severe / negative / positive / neutral
);
CREATE INDEX IF NOT EXISTS idx_disc_code ON disclosures(stock_code, rcept_dt);

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);
"""

# PENDING_SUBMIT: API 호출 직전에 저장한 주문 의도 (호출 중 프로세스가 죽어도 추적 가능)
OPEN_STATUSES = ("PENDING_SUBMIT", "SUBMITTED", "PARTIAL", "UNCERTAIN")


class AccountMismatchError(Exception):
    """DB 가 다른 MODE/계좌에서 사용된 것일 때."""


def _now() -> datetime:
    return datetime.now(KST)


class TradeRecorder:
    """SQLite(trades.db) 영구 기록. 스레드 안전."""

    ORDER_NEWS_GUARD_PREFIX = "order_news_guard:v1:"
    MAX_ORDER_NEWS_GUARD_BYTES = 128 * 1024

    def __init__(self, db_path: str | Path, report_dir: str | Path = "reports") -> None:
        self.db_path = str(db_path)
        self.report_dir = Path(report_dir)
        self._lock = threading.RLock()
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL" if self.db_path != ":memory:" else "PRAGMA journal_mode=MEMORY")
            self._conn.executescript(SCHEMA)
            cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(executions)").fetchall()}
            if "pnl" not in cols:  # 구버전 DB 마이그레이션
                self._conn.execute("ALTER TABLE executions ADD COLUMN pnl REAL")
            pcols = {r["name"] for r in self._conn.execute("PRAGMA table_info(positions)").fetchall()}
            for col in ("tp_target_qty", "tp_filled_qty", "qty"):  # 분할익절 목표/누적 체결 수량, 보유 수량
                if col not in pcols:
                    self._conn.execute(f"ALTER TABLE positions ADD COLUMN {col} INTEGER NOT NULL DEFAULT 0")

    def daily_order_count(self, day: str) -> int:
        return int(self._query("SELECT COUNT(*) AS n FROM orders WHERE trade_date=?",(day,))[0]["n"])

    def knows_order_number(self, odno: str) -> bool:
        return bool(self._query("SELECT 1 FROM orders WHERE odno=? LIMIT 1", (odno,)))

    def recent_fill_codes(self, day, cutoff, side=None):
        sql = "SELECT DISTINCT code FROM orders WHERE trade_date=? AND filled_qty>0 AND updated_ts>=?"
        params = (day, cutoff)
        if side:
            sql += " AND side=?"
            params += (side,)
        return {r["code"] for r in self._query(sql,params)}

    def other_order_totals(self, order, day):
        group = (day, order["code"], order["side"])
        known = self._query("SELECT COALESCE(SUM(qty),0) AS n FROM orders WHERE trade_date=? AND code=? "
                            "AND side=? AND odno<>'' AND odno IS NOT NULL",group)
        others = self._query("SELECT COALESCE(SUM(filled_qty),0) AS n, "
            "COALESCE(SUM((SELECT SUM(e.qty*e.price) FROM executions e WHERE e.order_id=o.id)),0) AS amount "
            "FROM orders o WHERE trade_date=? AND code=? AND side=? AND id<>?",group+(order["id"],))
        return int(known[0]["n"]),int(others[0]["n"]),float(others[0]["amount"])

    @property
    def in_transaction(self) -> bool:
        with self._lock:
            return self._conn.in_transaction

    def owned_shares(self, code: str, entry_date: str) -> int:
        """Quantity supported by matched broker executions, never broker holdings alone."""
        if len(entry_date) != 8 or not entry_date.isdecimal():
            return 0
        rows = self._query("""
            SELECT e.*, o.id AS matched, o.qty AS requested, o.filled_qty AS filled, o.status AS order_state,
                   o.avg_fill_price AS avg_fill, SUM(e.qty*e.price) OVER (PARTITION BY e.order_id) AS amount,
                   SUM(e.qty) OVER (PARTITION BY e.order_id) AS summed
            FROM executions e LEFT JOIN orders o ON e.order_id=o.id
              AND o.code=e.code AND o.odno=e.odno AND o.side=e.side AND o.trade_date=e.trade_date
            WHERE e.code=? AND e.trade_date>=? ORDER BY e.id
            """, (code,entry_date))
        qty = 0
        for row in rows:
            if (not row["matched"] or not row["odno"] or row["side"] not in ("BUY","SELL")
                    or row["order_state"] in ("REJECTED","PENDING_SUBMIT","UNCERTAIN")
                    or type(row["qty"]) is not int or row["qty"] <= 0
                    or row["summed"] != row["filled"] or row["filled"] > row["requested"]
                    or not math.isfinite(row["price"]) or row["price"] <= 0
                    or not math.isclose(row["amount"],row["avg_fill"]*row["filled"],rel_tol=1e-9,abs_tol=1e-6)):
                return 0
            qty += row["qty"] if row["side"] == "BUY" else -row["qty"]
            if qty < 0:
                return 0
        return qty

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """여러 기록을 하나의 원자적 트랜잭션으로 묶는다 (중간 장애 시 전부 롤백)."""
        with self._lock:
            if self._conn.in_transaction:  # 중첩 호출은 바깥 트랜잭션에 합류
                yield
                return
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield
                self._conn.execute("COMMIT")
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

    def bind_account(self, fingerprint: str) -> None:
        """DB 를 특정 MODE+계좌에 묶는다. 다른 계좌의 상태(Kill-Switch/미체결/포지션)가 섞이는 사고 방지."""
        rows = self._query("SELECT value FROM meta WHERE key='account'")
        if self.get_meta("contest_stage_v1") is not None:
            raise AccountMismatchError("Inactive contest staging data cannot be bound to a running bot.")
        if not rows:
            self._exec("INSERT INTO meta(key, value) VALUES('account', ?)", (fingerprint,))
        elif rows[0]["value"] != fingerprint:
            raise AccountMismatchError(
                f"이 DB({self.db_path})는 다른 MODE/계좌에서 사용된 DB 입니다. "
                "config.yaml 의 paths.db_file 을 다른 파일명(예: trades_real.db)으로 지정하세요.")

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _exec(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Cursor:
        with self._lock:
            return self._conn.execute(sql, tuple(params))

    def _query(self, sql: str, params: Iterable[Any] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, tuple(params)).fetchall()

    # ----- 주문 -----
    def record_order(self, *, code: str, side: str, qty: int, price: float, order_type: str,
                     reason: str, status: str, odno: str = "", org_no: str = "", message: str = "",
                     trade_date: str | None = None) -> int:
        ts = _now()
        cur = self._exec(
            "INSERT INTO orders(ts, trade_date, code, side, qty, price, order_type, reason, odno, org_no, status, message, updated_ts)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (ts.isoformat(timespec="seconds"), trade_date or ts.strftime("%Y%m%d"), code, side, int(qty), float(price),
             order_type, reason, odno, org_no, status, message, ts.isoformat(timespec="seconds")),
        )
        return int(cur.lastrowid)

    def update_order(self, order_id: int, *, status: str | None = None, filled_qty: int | None = None,
                     avg_fill_price: float | None = None, message: str | None = None) -> None:
        sets, params = ["updated_ts=?"], [_now().isoformat(timespec="seconds")]
        for col, val in (("status", status), ("filled_qty", filled_qty), ("avg_fill_price", avg_fill_price),
                         ("message", message)):
            if val is not None:
                sets.append(f"{col}=?")
                params.append(val)
        params.append(order_id)
        self._exec(f"UPDATE orders SET {', '.join(sets)} WHERE id=?", params)

    def mark_order_sent(self, order_id: int, sent: datetime) -> None:
        """실제 전송 직전 시각으로 주문 시각 갱신 (토큰 발급 대기·재시도 후 전송돼도 응답 유실 대사 기준이 맞도록)."""
        cur = self._exec("UPDATE orders SET ts=? WHERE id=?", (sent.isoformat(timespec="seconds"), order_id))
        if cur.rowcount != 1:
            raise RuntimeError("Order intent missing; refusing unjournaled transmission")

    def record_order_news_guard(self, order_id: int, sent: datetime, observation: dict[str, Any],
                                *, before_journal=None) -> None:
        """Commit one final-guard observation and send time BEFORE transport.

        Append-only metadata retains each safe retry's actual decision inputs.
        A guard pass is transmission intent, never proof of broker acceptance.
        A local reservation callback joins this owned transaction, so both
        records commit together before transport. It must not commit itself.
        """
        if before_journal is not None and not callable(before_journal):
            raise ValueError('Invalid pre-journal reservation callback')
        if (type(order_id) is not int or order_id <= 0 or not isinstance(sent, datetime)
                or sent.tzinfo is None or not isinstance(observation, dict)
                or type(observation.get('schema')) is not int or observation['schema'] != 1):
            raise ValueError('Invalid order news observation')
        checked = datetime.fromisoformat(observation['checked_at'])
        if (checked.tzinfo is None or checked > sent
                or checked.astimezone(KST).strftime('%Y%m%d') != observation.get('trade_date')
                or sent.astimezone(KST).strftime('%Y%m%d') != observation.get('trade_date')):
            raise ValueError('Invalid order news observation time')
        selection = observation.get('selection')
        if (not isinstance(selection, dict) or selection.get('status') != 'ready'
                or not any(row.get('code') == observation.get('code') for row in selection.get('candidates', []))):
            raise ValueError('Missing selected code in final news observation')
        with self._lock:
            # transaction() joins an existing transaction. That is unsuitable
            # here: transport must not run before an outer caller commits.
            if self._conn.in_transaction:
                raise RuntimeError('Cannot journal a send inside an uncommitted transaction')
            with self.transaction():
                rows = self._query('SELECT trade_date,code,side,qty,status FROM orders WHERE id=?', (order_id,))
                if (len(rows) != 1 or rows[0]['status'] != 'PENDING_SUBMIT' or rows[0]['side'] != 'BUY'
                        or rows[0]['trade_date'] != observation.get('trade_date')
                        or rows[0]['code'] != observation.get('code')):
                    raise RuntimeError('Final news observation does not match the pending order')
                if before_journal is not None:
                    if before_journal() is not True:
                        raise RuntimeError('Pre-journal reservation was not accepted')
                    if not self._conn.in_transaction:
                        raise RuntimeError('Pre-journal reservation ended the owned transaction')
                prefix = f'{self.ORDER_NEWS_GUARD_PREFIX}{order_id}:'
                keys = [row['key'] for row in self._query('SELECT key FROM meta WHERE key GLOB ?', (prefix + '*',))]
                attempt = len(keys) + 1
                if set(keys) != {prefix + str(n) for n in range(1, attempt)}:
                    raise RuntimeError('Invalid prior order news attempt sequence')
                evidence = {'schema': 1, 'phase': 'pre_dispatch_intent', 'broker_acceptance': 'unknown',
                            'execution_verified': False, 'order_id': order_id, 'attempt': attempt,
                            'trade_date': rows[0]['trade_date'], 'code': rows[0]['code'],
                            'side': rows[0]['side'], 'qty': rows[0]['qty'],
                            'send_intended_at': sent.isoformat(), 'observation': observation}
                encoded = json.dumps(evidence, ensure_ascii=False, sort_keys=True, allow_nan=False)
                if len(encoded.encode('utf-8')) > self.MAX_ORDER_NEWS_GUARD_BYTES:
                    raise ValueError('Final news observation exceeds bounded journal size')
                cur = self._exec('INSERT INTO meta(key,value) VALUES(?,?)', (prefix + str(attempt), encoded))
                if cur.rowcount != 1:
                    raise RuntimeError('Final news observation was not recorded')
                self.mark_order_sent(order_id, sent)

    def set_order_number(self, order_id: int, odno: str, org_no: str) -> None:
        self._exec("UPDATE orders SET odno=?, org_no=?, updated_ts=? WHERE id=?",
                   (odno, org_no, _now().isoformat(timespec="seconds"), order_id))

    def open_orders(self) -> list[dict[str, Any]]:
        rows = self._query(f"SELECT * FROM orders WHERE status IN ({','.join('?' * len(OPEN_STATUSES))})", OPEN_STATUSES)
        return [dict(r) for r in rows]

    def count_entries(self, code: str, trade_date: str) -> int:
        rows = self._query(
            "SELECT COUNT(*) AS c FROM orders WHERE code=? AND trade_date=? AND side='BUY'"
            " AND status NOT IN ('REJECTED')", (code, trade_date))
        return int(rows[0]["c"])

    # ----- 체결 -----
    def record_execution(self, *, order_id: int | None, odno: str, code: str, side: str, qty: int, price: float,
                         reason: str = "", trade_date: str | None = None, pnl: float | None = None) -> None:
        """pnl: 매도 체결의 실현손익(보유 평균단가 기준, 수수료 제외). 매수는 None."""
        ts = _now()
        self._exec(
            "INSERT INTO executions(ts, trade_date, order_id, odno, code, side, qty, price, reason, pnl)"
            " VALUES(?,?,?,?,?,?,?,?,?,?)",
            (ts.isoformat(timespec="seconds"), trade_date or ts.strftime("%Y%m%d"), order_id, odno, code, side,
             int(qty), float(price), reason, None if pnl is None else float(pnl)),
        )

    def used_odnos(self, trade_date: str) -> set[str]:
        """해당 거래일에 이미 DB 주문과 연결된 모든 주문번호 (상태 무관)."""
        rows = self._query("SELECT odno FROM orders WHERE trade_date=? AND odno IS NOT NULL AND odno != ''", (trade_date,))
        return {r["odno"] for r in rows}

    def executions_since(self, start_date: str) -> list[dict[str, Any]]:
        """start_date(YYYYMMDD) 이후 모든 체결 (성과 학습용, 체결 순서대로)."""
        return [dict(r) for r in self._query("SELECT * FROM executions WHERE trade_date>=? ORDER BY id", (start_date,))]

    def executions_on(self, trade_date: str) -> list[dict[str, Any]]:
        return [dict(r) for r in self._query("SELECT * FROM executions WHERE trade_date=? ORDER BY id", (trade_date,))]

    # ----- 잔고 -----
    def record_balance(self, cash: float, total_equity: float, holdings: list[dict[str, Any]],
                       trade_date: str | None = None) -> None:
        ts = _now()
        self._exec(
            "INSERT INTO balances(ts, trade_date, cash, total_equity, holdings_json) VALUES(?,?,?,?,?)",
            (ts.isoformat(timespec="seconds"), trade_date or ts.strftime("%Y%m%d"), float(cash), float(total_equity),
             json.dumps(holdings, ensure_ascii=False)),
        )

    def last_equity(self, trade_date: str) -> float | None:
        rows = self._query("SELECT total_equity FROM balances WHERE trade_date=? ORDER BY id DESC LIMIT 1", (trade_date,))
        return float(rows[0]["total_equity"]) if rows else None

    # ----- 에러 -----
    def record_error(self, source: str, message: str) -> None:
        self._exec("INSERT INTO errors(ts, source, message) VALUES(?,?,?)",
                   (_now().isoformat(timespec="seconds"), source, redact(str(message))[:2000]))

    # ----- AI 브리핑 -----
    def record_ai_briefing(self, trade_date: str, payload_json: str) -> None:
        self._exec("INSERT INTO ai_briefings(ts, trade_date, payload) VALUES(?,?,?)",
                   (_now().isoformat(timespec="seconds"), trade_date, payload_json))

    def first_ai_briefing(self, trade_date: str) -> dict[str, Any] | None:
        """당일 첫(장 시작 전) AI 분석 — 하루 전체 등락으로 채점하기에 공정한 기준."""
        rows = self._query("SELECT ts, payload FROM ai_briefings WHERE trade_date=? ORDER BY id LIMIT 1", (trade_date,))
        if not rows:
            return None
        try:
            data = json.loads(rows[0]["payload"])
        except (TypeError, ValueError):
            return None
        return dict(data, ts=rows[0]["ts"]) if isinstance(data, dict) else None

    def ai_briefing_dates(self, since: str) -> list[str]:
        rows = self._query("SELECT DISTINCT trade_date FROM ai_briefings WHERE trade_date>=? ORDER BY trade_date", (since,))
        return [r["trade_date"] for r in rows]

    def get_meta(self, key: str) -> str | None:
        rows = self._query("SELECT value FROM meta WHERE key=?", (key,))
        return rows[0]["value"] if rows else None

    def set_meta(self, key: str, value: str) -> None:
        self._exec("INSERT INTO meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                   (key, value))

    def ai_accuracy_dates(self) -> set[str]:
        return {r["trade_date"] for r in self._query("SELECT DISTINCT trade_date FROM ai_accuracy")}

    def save_ai_accuracy(self, rows: list[dict[str, Any]]) -> None:
        with self.transaction():
            for r in rows:
                self._exec("INSERT OR REPLACE INTO ai_accuracy(trade_date, provider, code, stance, confidence, ret_pct, hit)"
                           " VALUES(?,?,?,?,?,?,?)", (r["trade_date"], r["provider"], r["code"], r["stance"],
                                                      float(r["confidence"]), float(r["ret_pct"]), int(bool(r["hit"]))))

    def ai_accuracy_since(self, since: str) -> list[dict[str, Any]]:
        return [dict(r) for r in self._query("SELECT * FROM ai_accuracy WHERE trade_date>=? ORDER BY trade_date",
                                             (since,))]

    def save_disclosures(self, items: list[dict[str, Any]]) -> None:
        with self.transaction():
            for d in items:
                self._exec("INSERT OR IGNORE INTO disclosures(rcept_no, rcept_dt, stock_code, corp_name, report_nm, severity)"
                           " VALUES(?,?,?,?,?,?)", (d["rcept_no"], d["rcept_dt"], d["stock_code"], d.get("corp_name", ""),
                                                    d["report_nm"], d["severity"]))

    def disclosures_since(self, since: str, codes: list[str] | None = None) -> list[dict[str, Any]]:
        rows = [dict(r) for r in self._query("SELECT * FROM disclosures WHERE rcept_dt>=? ORDER BY rcept_dt, rcept_no",
                                             (since,))]
        return [r for r in rows if codes is None or r["stock_code"] in codes]

    def latest_ai_briefing(self, trade_date: str) -> dict[str, Any] | None:
        rows = self._query("SELECT ts, payload FROM ai_briefings WHERE trade_date=? ORDER BY id DESC LIMIT 1",
                           (trade_date,))
        if not rows:
            return None
        try:
            data = json.loads(rows[0]["payload"])
        except (ValueError, TypeError):
            return None
        data["ts"] = rows[0]["ts"]
        return data

    # ----- 알림 이벤트 (매매일지 타임라인) -----
    def record_event(self, level: str, message: str, trade_date: str | None = None) -> None:
        ts = _now()
        self._exec("INSERT INTO events(ts, trade_date, level, message) VALUES(?,?,?,?)",
                   (ts.isoformat(timespec="seconds"), trade_date or ts.strftime("%Y%m%d"), level,
                    redact(str(message))[:2000]))

    # ----- 일일 상태 (재시작해도 유지) -----
    def get_daily_state(self, trade_date: str) -> dict[str, Any]:
        rows = self._query("SELECT * FROM daily_state WHERE trade_date=?", (trade_date,))
        if rows:
            return dict(rows[0])
        self._exec("INSERT OR IGNORE INTO daily_state(trade_date) VALUES(?)", (trade_date,))
        return {"trade_date": trade_date, "start_equity": None, "kill_switch": 0, "kill_reason": None, "report_done": 0}

    def set_start_equity(self, trade_date: str, equity: float) -> None:
        self.get_daily_state(trade_date)
        self._exec("UPDATE daily_state SET start_equity=? WHERE trade_date=? AND start_equity IS NULL",
                   (float(equity), trade_date))

    def set_kill_switch(self, trade_date: str, reason: str) -> None:
        self.get_daily_state(trade_date)
        self._exec("UPDATE daily_state SET kill_switch=1, kill_reason=? WHERE trade_date=?", (reason, trade_date))

    def set_report_done(self, trade_date: str) -> None:
        self.get_daily_state(trade_date)
        self._exec("UPDATE daily_state SET report_done=1 WHERE trade_date=?", (trade_date,))

    # ----- 포지션 상태 (트레일링 고점/분할익절 여부 보존) -----
    def get_position(self, code: str) -> dict[str, Any] | None:
        rows = self._query("SELECT * FROM positions WHERE code=?", (code,))
        return dict(rows[0]) if rows else None

    def all_positions(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self._query("SELECT * FROM positions")]

    def upsert_position(self, code: str, *, entry_date: str, avg_price: float, highest_price: float,
                        partial_taken: bool) -> None:
        self._exec(
            "INSERT INTO positions(code, entry_date, avg_price, highest_price, partial_taken, updated_ts) VALUES(?,?,?,?,?,?)"
            " ON CONFLICT(code) DO UPDATE SET entry_date=excluded.entry_date, avg_price=excluded.avg_price,"
            " highest_price=excluded.highest_price, partial_taken=excluded.partial_taken, updated_ts=excluded.updated_ts",
            (code, entry_date, float(avg_price), float(highest_price), int(bool(partial_taken)),
             _now().isoformat(timespec="seconds")),
        )

    def set_tp_target(self, code: str, target_qty: int) -> None:
        """1차 익절 목표 수량을 최초 1회만 기록 (재주문 시 남은 목표 수량 계산용)."""
        self._exec("UPDATE positions SET tp_target_qty=?, updated_ts=? WHERE code=? AND tp_target_qty=0",
                   (int(target_qty), _now().isoformat(timespec="seconds"), code))

    def add_tp_fill(self, code: str, qty: int) -> bool:
        """익절 체결 누적. 목표 수량을 채우면 partial_taken=1 로 바꾸고 True 반환."""
        self._exec("UPDATE positions SET tp_filled_qty=tp_filled_qty+?, updated_ts=? WHERE code=?",
                   (int(qty), _now().isoformat(timespec="seconds"), code))
        self._exec("UPDATE positions SET partial_taken=1 WHERE code=? AND tp_target_qty>0 AND tp_filled_qty>=tp_target_qty",
                   (code,))
        st = self.get_position(code)
        return bool(st and st["partial_taken"])

    def set_position_qty(self, code: str, qty: int) -> None:
        """증권사 잔고(권위 있는 값)로 보유 수량 동기화."""
        self._exec("UPDATE positions SET qty=? WHERE code=?", (max(0, int(qty)), code))

    def reset_position(self, code: str, *, entry_date: str, avg_price: float, qty: int) -> None:
        """신규 진입: 이전 포지션의 고점/분할익절 상태를 모두 버리고 새로 시작."""
        with self.transaction():
            self._exec("DELETE FROM positions WHERE code=?", (code,))
            self._exec(
                "INSERT INTO positions(code, entry_date, avg_price, highest_price, partial_taken, updated_ts, qty)"
                " VALUES(?,?,?,?,0,?,?)",
                (code, entry_date, float(avg_price), float(avg_price), _now().isoformat(timespec="seconds"),
                 max(0, int(qty))))

    def add_buy_to_position(self, code: str, qty: int, price: float) -> None:
        """추가 매수 체결 → 가중평균 단가와 수량 갱신."""
        st = self.get_position(code)
        if st is None:
            return
        old_qty, old_avg = int(st.get("qty") or 0), float(st["avg_price"])
        new_qty = old_qty + int(qty)
        new_avg = (old_avg * old_qty + float(price) * int(qty)) / new_qty if new_qty > 0 else float(price)
        self._exec("UPDATE positions SET qty=?, avg_price=?, updated_ts=? WHERE code=?",
                   (new_qty, new_avg, _now().isoformat(timespec="seconds"), code))

    def reduce_position_qty(self, code: str, qty: int) -> int:
        """매도 체결 → 보유 수량 차감. 차감 후 수량 반환."""
        st = self.get_position(code)
        if st is None:
            return 0
        left = max(0, int(st.get("qty") or 0) - int(qty))
        self._exec("UPDATE positions SET qty=?, updated_ts=? WHERE code=?",
                   (left, _now().isoformat(timespec="seconds"), code))
        return left

    def delete_position(self, code: str) -> None:
        self._exec("DELETE FROM positions WHERE code=?", (code,))

    # ----- 일일 리포트 -----
    def build_daily_report(self, trade_date: str, end_equity: float | None = None) -> dict[str, Any]:
        state = self.get_daily_state(trade_date)
        start = state.get("start_equity")
        end = end_equity if end_equity is not None else self.last_equity(trade_date)
        execs = self.executions_on(trade_date)
        buys = [e for e in execs if e["side"] == "BUY"]
        sells = [e for e in execs if e["side"] == "SELL"]
        realized = self._realized_trades(execs)
        wins = sum(1 for p in realized if p > 0)
        losses = sum(1 for p in realized if p <= 0)
        pnl = (end - start) if (start is not None and end is not None) else None
        ret = (pnl / start * 100) if (pnl is not None and start) else None
        return {
            "trade_date": trade_date, "start_equity": start, "end_equity": end,
            "pnl": None if pnl is None else round(pnl, 2), "return_pct": None if ret is None else round(ret, 4),
            "buy_count": len(buys), "sell_count": len(sells), "realized_trades": len(realized),
            "wins": wins, "losses": losses, "kill_switch": int(state.get("kill_switch") or 0),
        }

    @staticmethod
    def _realized_trades(execs: list[dict[str, Any]]) -> list[float]:
        """매도 손익 목록. 체결 시 기록된 pnl(전일/외부 보유분 포함 평균단가 기준)을 우선 사용하고,
        없으면 당일 매수 체결의 이동평균 단가로 근사한다 (수수료 제외)."""
        book: dict[str, list[float]] = {}  # code -> [qty, avg]
        results: list[float] = []
        for e in execs:
            qty, avg = book.get(e["code"], [0, 0.0])
            if e["side"] == "SELL" and e.get("pnl") is not None:
                results.append(float(e["pnl"]))
                book[e["code"]] = [max(0, qty - e["qty"]), avg]
                continue
            if e["side"] == "BUY":
                new_qty = qty + e["qty"]
                avg = (avg * qty + e["price"] * e["qty"]) / new_qty if new_qty else 0.0
                book[e["code"]] = [new_qty, avg]
            elif qty > 0:
                sell_qty = min(qty, e["qty"])
                results.append((e["price"] - avg) * sell_qty)
                book[e["code"]] = [qty - sell_qty, avg]
        return results

    def save_daily_report(self, trade_date: str, end_equity: float | None = None, *, mark_done: bool = True) -> Path:
        """mark_done=False 이면 임시 리포트로 저장하고 다음 루프에서 다시 생성한다."""
        report = self.build_daily_report(trade_date, end_equity)
        cols = list(report.keys())
        self._exec(
            f"INSERT OR REPLACE INTO daily_reports({','.join(cols)}) VALUES({','.join('?' * len(cols))})",
            [report[c] for c in cols],
        )
        self.report_dir.mkdir(parents=True, exist_ok=True)
        path = self.report_dir / f"daily_report_{trade_date}.csv"
        with open(path, "w", newline="", encoding="utf-8-sig") as f:
            writer = csv.writer(f)
            writer.writerow(["[요약]"])
            writer.writerow(cols)
            writer.writerow([report[c] for c in cols])
            writer.writerow([])
            writer.writerow(["[체결 내역]"])
            writer.writerow(["ts", "code", "side", "qty", "price", "pnl", "reason", "odno"])
            for e in self.executions_on(trade_date):
                writer.writerow([e["ts"], e["code"], e["side"], e["qty"], e["price"], e.get("pnl"), e["reason"], e["odno"]])
            if not mark_done:
                writer.writerow([])
                writer.writerow(["[임시] 마감 잔고 조회 실패 - 마지막 기록된 평가금액 기준. 다음 루프에서 재생성됩니다."])
        if mark_done:
            self.set_report_done(trade_date)
        return path
