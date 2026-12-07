"""알림: 텔레그램 대신 '매매일지 문서'에 기록.

알림이 발생하면
  1) 콘솔에 출력
  2) DB(events 테이블)에 저장
  3) 매매일지 HTML 을 즉시 갱신 (on_event 콜백)
알림 기록이 실패해도 매매 루프는 멈추지 않는다.
"""
from __future__ import annotations

import logging
from datetime import datetime
from typing import Callable
from zoneinfo import ZoneInfo

from logger import TradeRecorder, get_logger

KST = ZoneInfo("Asia/Seoul")


class Notifier:
    def __init__(self, recorder: TradeRecorder | None = None, *, prefix: str = "[KIS-BOT]",
                 on_event: Callable[[str], None] | None = None,
                 clock: Callable[[], datetime] | None = None) -> None:
        self.db = recorder
        self.prefix = prefix
        self.on_event = on_event          # trade_date 를 받아 문서를 갱신하는 콜백
        self.clock = clock or (lambda: datetime.now(KST))
        self.log = get_logger("notifier")

    def send(self, message: str, level: str = "INFO") -> bool:
        now = self.clock()
        # print 대신 로거 사용: 화면 출력은 별도 스레드라 콘솔 창이 멈춰도 매매 루프가 막히지 않음
        self.log.log(logging.WARNING if level == "ERROR" else logging.INFO, "[알림] %s %s", self.prefix, message)
        trade_date = now.strftime("%Y%m%d")
        ok = True
        if self.db is not None:
            try:
                self.db.record_event(level, message, trade_date)
            except Exception as exc:  # noqa: BLE001
                self.log.warning("알림 DB 기록 실패: %s", exc)
                ok = False
        if self.on_event is not None:
            try:
                self.on_event(trade_date)
            except Exception as exc:  # noqa: BLE001
                self.log.warning("매매일지 갱신 실패: %s", exc)
                ok = False
        return ok

    def info(self, message: str) -> bool:
        return self.send(message, "INFO")

    def trade(self, message: str) -> bool:
        return self.send(message, "TRADE")

    def error(self, message: str) -> bool:
        return self.send(message, "ERROR")

    def close(self, timeout: float = 0) -> None:  # 이전 버전과 호환용
        return None
