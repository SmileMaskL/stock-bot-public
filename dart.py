"""DART(전자공시) 감시 - 금융감독원 OpenDART 무료 API.

- 백그라운드 스레드가 최신 공시 목록을 주기적으로 받아 감시·보유 종목 공시만 DB(disclosures)에 저장
- 공시 제목으로 위험도 분류:
    severe   : 상장폐지·관리종목·감사의견 거절·회생·부도·횡령/배임·거래정지 등 → 매수 금지 + 보유 시 즉시 청산
    negative : 유상증자·CB/BW 발행·소송·최대주주 변경 등 (주가 희석·불확실성) → 매수 보류
    positive : 공급계약·자사주 취득/소각·무상증자·배당 → 기록(AI 분석에 전달), 매수 규모는 늘리지 않음
- 조회 실패해도 매매는 막지 않음(fail-open). API 키는 .env 의 DART_API_KEY 에서만 읽는다.
"""
from __future__ import annotations

import re
import threading
import time as _time
from datetime import datetime, timedelta
from typing import Any, Callable

import requests

from logger import get_logger

DART_LIST_URL = "https://opendart.fss.or.kr/api/list.json"

SEVERE_KEYWORDS = ("상장폐지", "관리종목", "감사의견", "의견거절", "회생절차", "파산", "부도", "횡령", "배임",
                   "매매거래정지", "거래정지", "영업정지", "해산사유", "불성실공시법인", "감자결정", "상장적격성")
NEGATIVE_KEYWORDS = ("유상증자결정", "전환사채권발행결정", "신주인수권부사채권발행결정", "교환사채권발행결정",
                     "소송등의제기", "최대주주변경", "공급계약해지", "자기주식처분결정", "투자주의", "투자경고", "투자위험",
                     "조회공시요구")
POSITIVE_KEYWORDS = ("단일판매ㆍ공급계약체결", "단일판매·공급계약체결", "자기주식취득결정", "주식소각결정", "무상증자결정",
                     "현금ㆍ현물배당결정", "현금·현물배당결정", "자기주식취득신탁계약체결결정")
ALWAYS_SEVERE = ("정리매매", "상장폐지결정", "상장폐지에따른")   # '해제'가 붙어도 상장폐지 절차 → 중대 악재
WARNING_KEYWORDS =("투자주의", "투자경고", "투자위험")
RELIEF_KEYWORDS =("해제", "해소", "재개", "미해당", "불해당", "적정의견")
# '해소되지 않음' 류 표현 (예: 상장폐지사유미해소, 관리종목지정해제사유미충족) → 해제 공시가 아니라 위험 지속
RELIEF_NEGATIONS = ("미해소", "미해제", "미재개", "미충족", "불충족", "해소되지", "해제되지", "재개되지",
                    "해소불가", "해제불가", "재개불가", "부적정", "의견거절", "한정의견")
STATUS_OK, STATUS_NO_DATA = "000", "013"
STATUS_FATAL = {"010": "등록되지 않은 인증키", "011": "사용할 수 없는 인증키", "012": "접근할 수 없는 IP",
                "901": "인증키 보유기간 만료"}


def valid_dart_key(key: str) -> bool:
    return bool(re.fullmatch(r"[0-9A-Za-z]{40}", key or ""))


def is_relief(report_nm: str) -> bool:
    """실제로 위험이 '해제·해소·재개'됐다는 공시인지. 부정 표현(미해소·미충족 등)이 있으면 해제가 아님."""
    name = re.sub(r"\s+", "", report_nm or "")
    if any(n in name for n in RELIEF_NEGATIONS):
        return False
    return any(k in name for k in RELIEF_KEYWORDS)


def classify(report_nm: str) -> str:
    name = re.sub(r"\s+", "", report_nm or "")
    if "철회" in name:                     # 결정 철회 공시는 영향 판단 보류
        return "neutral"
    # 위험 '해제·해소·재개' 공시 (예: 매매거래정지해제, 관리종목지정해제, 상장폐지사유해소) → 악재 아님
    if (is_relief(name) and any(k in name for k in SEVERE_KEYWORDS + WARNING_KEYWORDS)
            and not any(k in name for k in ALWAYS_SEVERE)):
        return "neutral"
    # 자회사(종속회사) 관련 공시는 모회사 주가 영향이 간접적 → 한 단계 낮춰 판단
    subsidiary = "종속회사" in name or "자회사의주요경영사항" in name
    if any(k in name for k in SEVERE_KEYWORDS):
        return "negative" if subsidiary else "severe"
    if any(k in name for k in NEGATIVE_KEYWORDS):
        return "neutral" if subsidiary else "negative"
    if any(k in name for k in POSITIVE_KEYWORDS):
        return "positive"
    return "neutral"


def _risk_keys(report_nm: str) -> set[str]:
    name = re.sub(r"\s+", "", report_nm or "")
    return {k for k in SEVERE_KEYWORDS + WARNING_KEYWORDS if k in name}


def _drop_relieved(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """시간순으로 보아, 같은 위험 유형의 '해제·해소·재개' 공시가 나중에 나온 악재 공시는 제외.
    (예: 매매거래정지 → 매매거래정지해제 이후엔 거래정지를 더 이상 위험으로 보지 않음. 다른 악재는 유지)"""
    ordered = sorted(rows, key=lambda r: (str(r.get("rcept_dt", "")), str(r.get("rcept_no", ""))))
    keep: list[dict[str, Any]] = []
    for i, r in enumerate(ordered):
        if r.get("severity") in ("severe", "negative"):
            name = re.sub(r"\s+", "", r.get("report_nm", ""))
            keys = _risk_keys(name)
            # 위험 유형별로 판단: 공시에 담긴 '모든' 위험 유형이 이후 해제돼야 제외
            # (예: '상장폐지결정 및 매매거래정지' → '매매거래정지해제'만으로는 상장폐지 위험이 남음)
            released: set[str] = set()
            for later in ordered[i + 1:]:
                if (later.get("stock_code") == r.get("stock_code") and later.get("severity") == "neutral"
                        and is_relief(later.get("report_nm", ""))):
                    released |= _risk_keys(later.get("report_nm", ""))
            if keys and keys <= released and not any(k in name for k in ALWAYS_SEVERE):
                continue
        keep.append(r)
    return keep


class DartError(Exception):
    pass


class DisclosureMonitor:
    def __init__(self, api_key: str, recorder: Any, *, refresh_sec: float = 180, lookback_days: int = 4,
                 max_pages: int = 40, timeout: float = 10.0, session: Any = None,
                 clock: Callable[[], datetime] | None = None,
                 on_new: Callable[[list[dict[str, Any]]], None] | None = None) -> None:
        if not valid_dart_key(api_key):
            raise ValueError("DART_API_KEY 형식 오류 (40자리 영문/숫자)")
        self._key = api_key
        self.db = recorder
        self.refresh_sec = float(refresh_sec)
        self.lookback_days = int(lookback_days)
        self.max_pages = int(max_pages)
        self.timeout = float(timeout)
        self.session = session or requests.Session()
        self.clock = clock or datetime.now
        self.on_new = on_new
        self.log = get_logger("dart")
        self._codes: set[str] = set()
        self._seen: set[str] = set()       # 저장(커밋) 완료한 공시
        self._boundary: set[str] = set()   # 마지막 '성공한' 수집까지 본 공시 (증분 수집 종료 기준)
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._full_done_for = ""
        self._resume: tuple[tuple[str, str], int] | None = None   # 페이지 상한으로 끊긴 수집의 다음 시작 페이지
        self.disabled_reason = ""
        self.last_ok: datetime | None = None

    # ----- 외부 인터페이스 -----
    def set_codes(self, codes: set[str] | list[str]) -> None:
        with self._lock:
            self._codes = {c for c in codes if re.fullmatch(r"\d{6}", str(c))}

    def start(self) -> None:
        if self._thread is None or not self._thread.is_alive():
            self._stop.clear()
            self._thread = threading.Thread(target=self._loop, name="dart-monitor", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def since(self, trade_date: str) -> str:
        return (datetime.strptime(trade_date, "%Y%m%d") - timedelta(days=self.lookback_days)).strftime("%Y%m%d")

    def check(self, code: str, trade_date: str) -> tuple[str, str]:
        """(위험도, 사유). 최근 lookback 기간의 가장 나쁜 공시 기준. 공시 없으면 ("neutral", "")."""
        try:
            rows = self.db.disclosures_since(self.since(trade_date), [code])
        except Exception as exc:  # noqa: BLE001 - fail-open
            self.log.debug("공시 DB 조회 실패: %s", exc)
            return "neutral", ""
        rows = _drop_relieved(rows)
        for level in ("severe", "negative", "positive"):
            hit = [r for r in rows if r["severity"] == level]
            if hit:
                r = hit[-1]
                return level, f"{r['rcept_dt'][4:6]}/{r['rcept_dt'][6:]} 공시 '{r['report_nm']}'"
        return "neutral", ""

    def summary_for_prompt(self, codes: list[str], trade_date: str, limit: int = 30) -> str:
        try:
            rows = self.db.disclosures_since(self.since(trade_date), list(codes))
        except Exception:  # noqa: BLE001
            return ""
        rows = [r for r in rows if r["severity"] != "neutral"][-limit:] or rows[-limit:]
        return "\n".join(f"- {r['stock_code']} {r['corp_name']}: {r['report_nm']} ({r['rcept_dt']})" for r in rows)

    # ----- 수집 -----
    def _loop(self) -> None:
        backoff = 30.0
        while not self._stop.is_set():
            try:
                self.refresh_once()
                backoff = 30.0
                wait = self.refresh_sec
            except DartError as exc:
                if self.disabled_reason:
                    self.log.warning("DART 공시 감시 중단: %s (.env 의 DART_API_KEY 확인)", self.disabled_reason)
                    return
                self.log.debug("DART 조회 실패(%s) → %.0f초 후 재시도", exc, backoff)
                wait, backoff = backoff, min(backoff * 2, 900.0)
            except Exception as exc:  # noqa: BLE001 - 감시 스레드는 죽지 않게
                self.log.debug("DART 감시 오류(%s) → %.0f초 후 재시도", exc, backoff)
                wait, backoff = backoff, min(backoff * 2, 900.0)
            self._stop.wait(wait)

    def _fetch(self, bgn: str, end: str, page: int) -> dict[str, Any]:
        params = {"crtfc_key": self._key, "bgn_de": bgn, "end_de": end, "page_no": page, "page_count": 100}
        try:
            resp = self.session.get(DART_LIST_URL, params=params, timeout=self.timeout, allow_redirects=False)
        except requests.RequestException as exc:
            raise DartError(f"네트워크 오류 {type(exc).__name__}") from None   # URL(키 포함)을 메시지에 남기지 않음
        if resp.status_code != 200:
            raise DartError(f"HTTP {resp.status_code}")
        try:
            data = resp.json()
        except ValueError:
            raise DartError("응답이 JSON 이 아님") from None
        if not isinstance(data, dict):
            raise DartError("응답 형식 오류")
        status = str(data.get("status", ""))
        if status in STATUS_FATAL:
            self.disabled_reason = STATUS_FATAL[status]
            raise DartError(self.disabled_reason)
        if status == STATUS_NO_DATA:
            return {"list": [], "total_page": 0}
        if status != STATUS_OK:
            raise DartError(f"status {status} {str(data.get('message', ''))[:60]}")
        return data

    def refresh_once(self) -> int:
        """새 공시를 받아 저장. 하루 첫 실행은 lookback 기간 전체, 이후엔 최신 페이지부터 이미 본 공시까지만."""
        today = self.clock().strftime("%Y%m%d")
        full = self._full_done_for != today
        bgn = self.since(today) if full else today
        with self._lock:
            codes = set(self._codes)
        new_items: list[dict[str, Any]] = []
        # 직전 수집이 페이지 상한에서 끊겼으면 그 다음(1페이지 겹침) 페이지부터 이어서 → 뒤쪽 공시 누락 방지
        start_page = self._resume[1] if self._resume and self._resume[0] == (bgn, today) else 1
        page, reached_seen, complete = start_page, False, False
        while page < start_page + self.max_pages and not reached_seen and not self._stop.is_set():
            data = self._fetch(bgn, today, page)
            items = data.get("list") or []
            page_rows: list[dict[str, Any]] = []
            page_seen: list[str] = []
            for it in items:
                if not isinstance(it, dict):
                    continue
                rno = str(it.get("rcept_no", "")).strip()
                if not re.fullmatch(r"\d{14}", rno):
                    continue
                if rno in self._boundary and not full:
                    reached_seen = True          # 최신순 정렬 → 직전 '성공한 수집'의 경계 도달
                    break
                if rno in self._seen:
                    continue                     # 실패한 수집에서 이미 저장한 공시 → 저장만 생략하고 계속 탐색
                page_seen.append(rno)
                code = str(it.get("stock_code", "")).strip()
                if re.fullmatch(r"\d{6}", code):   # 상장사 공시는 모두 저장 (나중에 추가되는 AI 후보 종목 대비)
                    nm = str(it.get("report_nm", "")).strip()
                    page_rows.append({"rcept_no": rno, "rcept_dt": str(it.get("rcept_dt", today))[:8],
                                      "stock_code": code, "corp_name": str(it.get("corp_name", ""))[:40],
                                      "report_nm": nm[:200], "severity": classify(nm)})
            if page_rows:
                self.db.save_disclosures(page_rows)    # 실패 시 예외 → '본 공시' 표시 안 함 → 다음 조회에서 재시도
            self._seen.update(page_seen)               # 저장(커밋) 성공 후에만 처리 완료로 표시
            new_items.extend(page_rows)
            try:
                total_page = int(data.get("total_page") or 0)
            except (TypeError, ValueError):
                total_page = 0
            if page >= total_page:
                complete = True
                break
            page += 1
            _time.sleep(0.2)   # 서버 배려 (일일 한도 20,000건 대비 매우 적음)
        done = complete or reached_seen
        if done:
            # 끝까지(또는 이전 경계까지) 빠짐없이 수집한 경우에만 다음 증분 수집의 종료 경계를 갱신
            self._boundary = set(self._seen)
            self._resume = None
        elif page >= start_page + self.max_pages:
            # 1페이지 겹쳐서 이어 수집하되, 매 주기 최소 1페이지는 전진 (max_pages=1 에서 영구 정체 방지)
            self._resume = ((bgn, today), max(start_page + 1, page - 1))
        if full and complete:
            self._full_done_for = today   # 모든 페이지를 끝까지 처리한 경우에만 '전체 수집 완료'
        elif self._resume is not None:
            self.log.debug("DART 페이지 상한(%d) 도달 → 다음 주기에 %d페이지부터 이어서 수집", self.max_pages, self._resume[1])
        if new_items:
            for d in new_items:
                if d["severity"] != "neutral" and d["stock_code"] in codes:
                    self.log.info("[공시] %s %s: %s → %s", d["stock_code"], d["corp_name"], d["report_nm"], d["severity"])
            watched = [d for d in new_items if d["stock_code"] in codes]
            if self.on_new and watched:
                try:
                    self.on_new(watched)
                except Exception as exc:  # noqa: BLE001
                    self.log.debug("공시 후처리 실패: %s", exc)
        if done:
            self.last_ok = self.clock()   # 빠짐없이 수집한 경우에만 '정상' (불완전 수집과 구분)
        return len(new_items)
