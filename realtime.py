"""KIS 실시간 체결가(웹소켓 H0STCNT0) 수신 - 무료.

- 백그라운드 스레드가 웹소켓으로 보유·감시 종목의 체결가/체결강도를 실시간 수신
- 매매 루프는 20초마다 돌지만, 보유 종목이 손절·익절·트레일링 가격에 닿으면 즉시 깨워서 바로 점검/주문
- 체결강도는 REST 조회 대신 실시간 값 사용 → 초당 호출한도 초과(재시도) 감소
- 시세 전용 접속이며 주문은 하지 않는다. 연결이 끊기면 자동 재접속, 실패해도 기존 REST 방식으로 계속 매매.

2026-11-25 실측: 모의투자 웹소켓 포트(31000)는 접속을 거절했지만, 시세 서버 21000 포트에
모의투자 앱키로 받은 접속키(approval_key)로 실시간 체결가 수신이 정상 동작함.
"""
from __future__ import annotations

import json
import re
import threading
import time as _time
from typing import Any, Callable
from urllib.parse import urlparse

from logger import get_logger

ALLOWED_WS = {("ops.koreainvestment.com", 21000), ("ops.koreainvestment.com", 31000)}
TR_TRADE = "H0STCNT0"
FIELDS_PER_RECORD = 46          # H0STCNT0 한 건의 필드 수 (응답 길이로 검증)
IDX_CODE, IDX_TIME, IDX_PRICE, IDX_CHG_PCT, IDX_OPEN, IDX_HIGH, IDX_LOW, IDX_ACML_VOL, IDX_STRENGTH = (
    0, 1, 2, 5, 7, 8, 9, 13, 18)


def validate_ws_url(url: str) -> str:
    u = urlparse(url)
    if u.scheme != "ws" or (u.hostname, u.port) not in ALLOWED_WS or u.username or u.password:
        raise ValueError(f"허용되지 않은 웹소켓 주소: {url!r} (ws://ops.koreainvestment.com:21000 만 허용)")
    return url


def parse_trade_frame(msg: str) -> list[dict[str, Any]]:
    """'0|H0STCNT0|003|f0^f1^...' → 체결 레코드 목록. 형식이 맞지 않으면 빈 목록."""
    parts = msg.split("|", 3)
    if len(parts) != 4 or parts[0] not in ("0", "1") or parts[1] != TR_TRADE:
        return []
    try:
        count = int(parts[2])
    except ValueError:
        return []
    fields = parts[3].split("^")
    if count <= 0 or len(fields) < count * FIELDS_PER_RECORD:
        return []
    size = len(fields) // count
    out = []
    for i in range(count):
        f = fields[i * size:(i + 1) * size]
        try:
            rec = {"code": f[IDX_CODE], "time": f[IDX_TIME], "price": float(f[IDX_PRICE]),
                   "change_pct": float(f[IDX_CHG_PCT]), "open": float(f[IDX_OPEN]), "high": float(f[IDX_HIGH]),
                   "low": float(f[IDX_LOW]), "volume": int(float(f[IDX_ACML_VOL])), "strength": float(f[IDX_STRENGTH])}
        except (ValueError, IndexError):
            continue
        if re.fullmatch(r"\d{6}", rec["code"]) and rec["price"] > 0:
            out.append(rec)
    return out


class RealtimeFeed:
    def __init__(self, approval_key_func: Callable[[], str], url: str, *, max_codes: int = 40,
                 stale_sec: float = 15.0, connector: Callable[..., Any] | None = None,
                 on_tick: Callable[[dict[str, Any]], None] | None = None) -> None:
        self.url = validate_ws_url(url)
        self._approval = approval_key_func
        self.max_codes = int(max_codes)
        self.stale_sec = float(stale_sec)
        self._connector = connector
        self.on_tick = on_tick
        self.log = get_logger("realtime")
        self._lock = threading.Lock()
        self._want: list[str] = []
        self._quotes: dict[str, tuple[float, dict[str, Any]]] = {}
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.connected = False
        self.ticks = 0
        self.reconnects = 0

    # ----- 외부 인터페이스 -----
    def start(self) -> None:
        if self._thread is None or not self._thread.is_alive():
            self._stop.clear()
            self._thread = threading.Thread(target=self._loop, name="realtime-feed", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def set_codes(self, codes: list[str]) -> None:
        """구독할 종목 (앞쪽 우선 = 보유 종목을 먼저 넣을 것). 최대 max_codes 개."""
        uniq: list[str] = []
        for c in codes:
            if re.fullmatch(r"\d{6}", str(c)) and c not in uniq:
                uniq.append(c)
        with self._lock:
            self._want = uniq[:self.max_codes]

    def quote(self, code: str) -> dict[str, Any] | None:
        """최근 stale_sec 이내에 받은 실시간 체결. 없거나 오래됐으면 None (→ REST 사용)."""
        with self._lock:
            item = self._quotes.get(code)
        if item is None or _time.monotonic() - item[0] > self.stale_sec:
            return None
        return dict(item[1])

    # ----- 수신 루프 -----
    def _connect(self) -> Any:
        if self._connector is not None:
            return self._connector(self.url, timeout=10)
        import websocket  # websocket-client (requirements.txt)
        return websocket.create_connection(self.url, timeout=10)

    @staticmethod
    def _sub_msg(key: str, code: str, subscribe: bool) -> str:
        return json.dumps({"header": {"approval_key": key, "custtype": "P", "tr_type": "1" if subscribe else "2",
                                      "content-type": "utf-8"},
                           "body": {"input": {"tr_id": TR_TRADE, "tr_key": code}}})

    def _loop(self) -> None:
        backoff = 5.0
        while not self._stop.is_set():
            ws = None
            began = None
            try:
                key = self._approval()
                ws = self._connect()
                ws.settimeout(1.0)
                self.connected = True
                began = _time.monotonic()
                self.log.info("실시간 시세(웹소켓) 연결")
                self._session(ws, key)
            except Exception as exc:  # noqa: BLE001 - 수신 스레드는 죽지 않게 (REST 로 계속 매매)
                # 오래 유지된 연결이 끊긴 경우만 재접속 대기를 초기화 (접속 직후 반복 끊김은 대기를 늘림)
                if began is not None and _time.monotonic() - began >= 60:
                    backoff = 5.0
                if not self._stop.is_set():
                    self.log.info("실시간 시세 연결 끊김(%s: %s) → %.0f초 후 재연결 (그동안 REST 시세로 매매)",
                                  type(exc).__name__, str(exc)[:80], backoff)
            finally:
                self.connected = False
                if ws is not None:
                    try:
                        ws.close()
                    except Exception:  # noqa: BLE001
                        pass
            if self._stop.is_set():
                break
            self.reconnects += 1
            self._stop.wait(backoff)
            backoff = min(backoff * 2, 120.0)

    def _session(self, ws: Any, key: str) -> None:
        subscribed: set[str] = set()
        while not self._stop.is_set():
            with self._lock:
                want = list(self._want)
            for code in [c for c in subscribed if c not in want]:
                ws.send(self._sub_msg(key, code, False))
                subscribed.discard(code)
            for code in [c for c in want if c not in subscribed]:
                ws.send(self._sub_msg(key, code, True))
                subscribed.add(code)
            try:
                msg = ws.recv()
            except Exception as exc:  # noqa: BLE001
                if type(exc).__name__ in ("WebSocketTimeoutException", "TimeoutError", "timeout"):
                    continue
                raise
            if not msg:
                raise ConnectionError("빈 메시지 (연결 종료)")
            if isinstance(msg, bytes):
                msg = msg.decode("utf-8", "replace")
            if msg[:1] == "{":
                self._control(ws, msg)
                continue
            now = _time.monotonic()
            for rec in parse_trade_frame(msg):
                with self._lock:
                    self._quotes[rec["code"]] = (now, rec)
                self.ticks += 1
                if self.on_tick:
                    try:
                        self.on_tick(rec)
                    except Exception as exc:  # noqa: BLE001
                        self.log.debug("실시간 시세 후처리 오류: %s", exc)

    def _control(self, ws: Any, msg: str) -> None:
        try:
            j = json.loads(msg)
        except ValueError:
            return
        header = j.get("header") or {}
        if header.get("tr_id") == "PINGPONG":
            ws.pong(msg)                              # 서버 생존 확인에 응답 (없으면 연결 종료됨)
            return
        body = j.get("body") or {}
        if str(body.get("rt_cd", "0")) not in ("0", ""):
            self.log.debug("실시간 구독 응답: %s %s", header.get("tr_key"), str(body.get("msg1", ""))[:60])
