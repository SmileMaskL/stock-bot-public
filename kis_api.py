"""한국투자증권 KIS Developers REST API 클라이언트.

기능
- 접근토큰 발급 + token_cache.json 캐싱 (만료 1시간 전까지 재사용 → 1분당 1회 발급 제한 회피)
- 요청 간 최소 간격(throttle) 으로 초당 호출 한도 준수
- 네트워크 일시 오류/호출한도 초과 시 지수 백오프 재시도 (최대 3회)
- MODE(virtual/real) 에 따른 TR_ID 자동 매핑
- 주문(POST)은 비멱등이므로 '요청이 서버에 도달하지 않았음이 확실한 경우'에만 재시도 (중복 주문 방지)
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import tempfile
import threading
import time
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

import requests

from logger import get_logger

KST = ZoneInfo("Asia/Seoul")

# ---------------------------------------------------------------------------
# TR_ID 매핑 (실전 / 모의)
# ---------------------------------------------------------------------------
TR_IDS: dict[str, dict[str, str]] = {
    "buy":            {"real": "TTTC0012U", "virtual": "VTTC0802U"},   # 현금 매수
    "sell":           {"real": "TTTC0011U", "virtual": "VTTC0801U"},   # 현금 매도
    "cancel":         {"real": "TTTC0013U", "virtual": "VTTC0803U"},   # 정정/취소
    "balance":        {"real": "TTTC8434R", "virtual": "VTTC8434R"},   # 잔고 조회
    "orderable":      {"real": "TTTC8908R", "virtual": "VTTC8908R"},   # 매수 가능 조회
    # Official demo/inner route: examples_llm/domestic_stock/inquire_daily_ccld.
    # The desktop live session also checks for outside orders on other venues.
    "daily_ccld":     {"real": "TTTC0081R", "virtual": "VTTC0081R"},   # 일별 주문체결 조회(3개월 이내)
    "price":          {"real": "FHKST01010100", "virtual": "FHKST01010100"},  # 현재가 (시세는 공통)
    "daily_chart":    {"real": "FHKST03010100", "virtual": "FHKST03010100"},  # 기간별 일봉
    "investor":       {"real": "FHKST01010900", "virtual": "FHKST01010900"},  # 투자자별 매매동향(일별)
    "ccnl":           {"real": "FHKST01010300", "virtual": "FHKST01010300"},  # 현재가 체결(체결강도)
    "index_daily":    {"real": "FHKUP03500100", "virtual": "FHKUP03500100"},  # 업종(지수) 기간별 시세
    # --- 거래소 지정 주문 (EXCG_ID_DVSN_CD: KRX/NXT/SOR). 공식 예제(open-trading-api) 2026-12-07 확인 ---
    "buy_ex":         {"real": "TTTC0012U", "virtual": "VTTC0012U"},
    "sell_ex":        {"real": "TTTC0011U", "virtual": "VTTC0011U"},
    "cancel_ex":      {"real": "TTTC0013U", "virtual": "VTTC0013U"},
    # --- 해외주식(미국) ---
    "us_buy":         {"real": "TTTT1002U", "virtual": "VTTT1002U"},
    "us_sell":        {"real": "TTTT1006U", "virtual": "VTTT1001U"},   # 모의 매도는 문서 표기(VTTT1001U) 기준
    "us_cancel":      {"real": "TTTT1004U", "virtual": "VTTT1004U"},
    "us_day_buy":     {"real": "TTTS6036U"},    # 미국 주간(야간 세션) 주문 - 모의투자 미지원
    "us_day_sell":    {"real": "TTTS6037U"},
    "us_day_cancel":  {"real": "TTTS6038U"},
    "us_price":       {"real": "HHDFS00000300", "virtual": "HHDFS00000300"},
    "us_balance":     {"real": "TTTS3012R", "virtual": "VTTS3012R"},
    "us_nccs":        {"real": "TTTS3018R"},    # 해외 미체결내역 - 모의투자 미지원
}

DOMESTIC_EXCHANGES = ("KRX", "NXT", "SOR")
PRICE_MARKETS = {"KRX": "J", "NXT": "NX", "SOR": "UN"}   # 시세 조회 시장 구분 (J=KRX, NX=NXT, UN=통합)
US_EXCHANGES = {"NASD": "NAS", "NYSE": "NYS", "AMEX": "AMS"}          # 주문용 거래소코드 → 시세용 EXCD
US_DAYTIME_EXCD = {"NASD": "BAQ", "NYSE": "BAY", "AMEX": "BAA"}       # 주간거래 시세용 EXCD

PATHS = {
    "token": "/oauth2/tokenP",
    "order": "/uapi/domestic-stock/v1/trading/order-cash",
    "cancel": "/uapi/domestic-stock/v1/trading/order-rvsecncl",
    "balance": "/uapi/domestic-stock/v1/trading/inquire-balance",
    "orderable": "/uapi/domestic-stock/v1/trading/inquire-psbl-order",
    "daily_ccld": "/uapi/domestic-stock/v1/trading/inquire-daily-ccld",
    "price": "/uapi/domestic-stock/v1/quotations/inquire-price",
    "daily_chart": "/uapi/domestic-stock/v1/quotations/inquire-daily-itemchartprice",
    "investor": "/uapi/domestic-stock/v1/quotations/inquire-investor",
    "ccnl": "/uapi/domestic-stock/v1/quotations/inquire-ccnl",
    "index_daily": "/uapi/domestic-stock/v1/quotations/inquire-daily-indexchartprice",
    "us_order": "/uapi/overseas-stock/v1/trading/order",
    "us_cancel": "/uapi/overseas-stock/v1/trading/order-rvsecncl",
    "us_day_order": "/uapi/overseas-stock/v1/trading/daytime-order",
    "us_day_cancel": "/uapi/overseas-stock/v1/trading/daytime-order-rvsecncl",
    "us_price": "/uapi/overseas-price/v1/quotations/price",
    "us_balance": "/uapi/overseas-stock/v1/trading/inquire-balance",
    "us_nccs": "/uapi/overseas-stock/v1/trading/inquire-nccs",
}

RATE_LIMIT_CODES = {"EGW00201"}                        # 초당 거래건수 초과
TOKEN_INVALID_CODES = {"EGW00121", "EGW00123", "EGW00122"}  # 토큰 만료/유효하지 않음
TOKEN_ISSUE_LIMIT_CODES = {"EGW00133"}                  # 토큰 발급 1분당 1회 제한


ALLOWED_HOSTS = {
    "virtual": ("openapivts.koreainvestment.com", 29443),
    "real": ("openapi.koreainvestment.com", 9443),
}


def validate_base_url(base_url: str, mode: str) -> None:
    """KIS 도메인을 정확히 검증. 'https://openapivts.attacker.invalid' 같은 우회를 차단."""
    from urllib.parse import urlsplit

    if mode not in ALLOWED_HOSTS:
        raise ValueError(f"알 수 없는 MODE: {mode!r}")
    try:
        u = urlsplit(str(base_url))
        port = u.port
    except ValueError as exc:
        raise ValueError(f"API 주소 형식 오류: {base_url!r}") from exc
    host, want_port = ALLOWED_HOSTS[mode]
    if (u.scheme != "https" or (u.hostname or "").lower() != host or port != want_port
            or u.username or u.password or u.path not in ("", "/") or u.query or u.fragment):
        raise ValueError(f"{mode} 모드 API 주소는 https://{host}:{want_port} 이어야 합니다: {base_url!r}")


def get_tr_id(name: str, mode: str) -> str:
    if mode not in ("real", "virtual"):
        raise ValueError(f"알 수 없는 MODE: {mode!r}")
    try:
        by_mode = TR_IDS[name]
    except KeyError as exc:
        raise ValueError(f"알 수 없는 TR 이름: {name!r}") from exc
    if mode not in by_mode:
        raise UnsupportedInModeError(f"{name} 은(는) {'모의투자' if mode == 'virtual' else '실전투자'}에서 지원되지 않습니다.")
    return by_mode[mode]


# ---------------------------------------------------------------------------
# 예외
# ---------------------------------------------------------------------------
class KISAPIError(Exception):
    def __init__(self, msg_cd: str, message: str, *, http_status: int | None = None) -> None:
        super().__init__(f"[{msg_cd}] {message}")
        self.msg_cd = msg_cd
        self.message = message
        self.http_status = http_status


class OrderUncertainError(KISAPIError):
    """주문 요청 전송 후 응답을 받지 못함 → 체결 여부 불확실. 반드시 체결조회로 대사해야 함."""


class OrderBlockedError(KISAPIError):
    """전송 직전 검사(장 운영시간 등) 실패로 주문/취소를 보내지 않음. 서버에 도달하지 않았으므로 확정 미접수."""


class InvalidOrderError(ValueError):
    """수량 0주, 잘못된 종목코드 등 주문 전 검증 실패."""


class UnsupportedInModeError(InvalidOrderError):
    """현재 MODE(모의/실전)에서 제공되지 않는 기능 (예: 모의투자의 NXT·미국 주간거래)."""


def _to_int(v: Any, default: int = 0) -> int:
    try:
        return int(float(str(v).replace(",", "").strip() or default))
    except (TypeError, ValueError):
        return default


def _to_float(v: Any, default: float = 0.0) -> float:
    try:
        return float(str(v).replace(",", "").strip() or default)
    except (TypeError, ValueError):
        return default


def _req_num(d: dict[str, Any], key: str, kind: type = float) -> Any:
    """필수 숫자 필드. 없거나 숫자가 아니면 KISAPIError (0 으로 조용히 대체하지 않음)."""
    v = d.get(key) if isinstance(d, dict) else None
    s = str(v).replace(",", "").strip() if v is not None else ""
    if kind is int:
        # Required share counts must not be truncated or rounded via float.
        # Fractional, nonfinite and missing quantities cannot close an order.
        try:
            exact = Decimal(s)
            if not exact.is_finite() or exact != exact.to_integral_value():
                raise ValueError('Invalid integer quantity')
            return int(exact)
        except (InvalidOperation, ValueError, OverflowError):
            raise KISAPIError("BAD_RESPONSE", "필수 정수 수량 필드가 올바르지 않습니다.") from None
    try:
        num = float(s)
    except ValueError:
        raise KISAPIError("BAD_RESPONSE", f"응답 필드 {key} 가 누락되었거나 숫자가 아닙니다: {v!r}") from None
    if num != num or num in (float("inf"), float("-inf")):
        raise KISAPIError("BAD_RESPONSE", f"응답 필드 {key} 값이 유효하지 않습니다: {v!r}")
    return int(num) if kind is int else num


class Throttle:
    """요청 간 최소 간격 보장 (스레드 안전)."""

    def __init__(self, min_interval: float, clock: Callable[[], float] = time.monotonic,
                 sleeper: Callable[[float], None] = time.sleep) -> None:
        self.min_interval = max(0.0, float(min_interval))
        self._clock = clock
        self._sleep = sleeper
        self._lock = threading.Lock()
        self._last = -float("inf")

    def wait(self) -> None:
        with self._lock:
            now = self._clock()
            delay = self._last + self.min_interval - now
            if delay > 0:
                self._sleep(delay)
                now = self._clock()
            self._last = now


class KISClient:
    def __init__(self, *, mode: str, base_url: str, app_key: str, app_secret: str, account_no: str,
                 account_prdt_cd: str = "01", throttle_sec: float = 0.6, max_retries: int = 3,
                 backoff_base: float = 1.0, timeout: float = 10.0, token_cache_path: str | Path = "token_cache.json",
                 token_refresh_margin_sec: int = 3600, session: requests.Session | None = None,
                 sleeper: Callable[[float], None] = time.sleep,
                 clock: Callable[[], datetime] | None = None) -> None:
        if mode not in ("real", "virtual"):
            raise ValueError(f"MODE 는 real/virtual 이어야 합니다: {mode!r}")
        validate_base_url(base_url, mode)   # 정확한 호스트/포트만 허용 (앱키·시크릿 유출 방지)
        if not (app_key and app_secret and account_no):
            raise ValueError("app_key/app_secret/account_no 가 비어 있습니다.")
        self.mode = mode
        self.base_url = base_url.rstrip("/")
        self.app_key = app_key
        self.app_secret = app_secret
        self.account_no = account_no
        self.account_prdt_cd = account_prdt_cd
        self.max_retries = max(0, min(int(max_retries), 3))
        self.backoff_base = float(backoff_base)
        self.timeout = float(timeout)
        self.token_cache_path = Path(token_cache_path)
        self.token_refresh_margin = timedelta(seconds=int(token_refresh_margin_sec))
        self.session = session or requests.Session()
        self._sleep = sleeper
        self._clock = clock or (lambda: datetime.now(KST))
        self.throttle = Throttle(throttle_sec, sleeper=sleeper)
        self._token_lock = threading.RLock()
        self._token: str | None = None
        self._token_expires: datetime | None = None
        self.log = get_logger("kis_api")
        self.transient_retries = 0   # 자동 복구된 일시적 재시도 누적 횟수 (상태 요약에 표시)
        self.retry_kinds: dict[str, int] = {}   # 원인별 (호출한도/서버오류/네트워크)

    # ------------------------------------------------------------------
    # 토큰
    # ------------------------------------------------------------------
    @property
    def _cache_key(self) -> str:
        # 앱키 원문 대신 해시만 저장 → 다른 앱키/모드의 토큰을 잘못 재사용하는 것을 방지
        return hashlib.sha256(f"{self.mode}:{self.app_key}".encode()).hexdigest()[:24]

    def _token_valid(self, expires: datetime | None) -> bool:
        return bool(expires and expires - self._clock() > self.token_refresh_margin)

    def _load_cached_token(self) -> bool:
        try:
            with open(self.token_cache_path, encoding="utf-8") as f:
                data = json.load(f)
        except FileNotFoundError:
            return False
        except (OSError, json.JSONDecodeError) as exc:
            self.log.warning("토큰 캐시 파일을 읽을 수 없어 무시합니다: %s", exc)
            return False
        except UnicodeDecodeError as exc:
            self.log.warning("토큰 캐시 인코딩 오류로 무시합니다: %s", exc)
            return False
        if not isinstance(data, dict):   # [] 같은 '유효한 JSON 이지만 잘못된 구조' 방어
            return False
        if data.get("cache_key") != self._cache_key or data.get("mode") != self.mode:
            return False
        try:
            expires = datetime.fromisoformat(str(data["expires_at"]))
        except (KeyError, ValueError, TypeError):
            return False
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=KST)
        token = data.get("access_token")
        if isinstance(token, str) and token and self._token_valid(expires):
            self._token, self._token_expires = token, expires
            return True
        return False

    def _save_cached_token(self) -> None:
        payload = {"mode": self.mode, "cache_key": self._cache_key, "access_token": self._token,
                   "expires_at": self._token_expires.isoformat() if self._token_expires else None}
        try:   # 캐시 저장 실패(권한/디스크)는 치명적이지 않음 → 메모리 토큰으로 계속 진행
            self.token_cache_path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=str(self.token_cache_path.parent), prefix=".token_", suffix=".tmp")
        except OSError as exc:
            self.log.warning("토큰 캐시 저장 실패(동작에는 영향 없음): %s", exc)
            return
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(payload, f)
            os.replace(tmp, self.token_cache_path)
            try:
                os.chmod(self.token_cache_path, 0o600)
            except OSError:
                pass
        except OSError as exc:
            self.log.warning("토큰 캐시 저장 실패(동작에는 영향 없음): %s", exc)
            try:
                os.remove(tmp)
            except OSError:
                pass

    def get_token(self, force: bool = False) -> str:
        with self._token_lock:
            if not force:
                if self._token and self._token_valid(self._token_expires):
                    return self._token
                if not getattr(self, "memory_tokens", False) and self._load_cached_token():
                    self.log.info("캐시된 접근토큰 재사용 (만료: %s)", self._token_expires)
                    return self._token  # type: ignore[return-value]
            return self._issue_token()

    def _issue_token(self) -> str:
        body = {"grant_type": "client_credentials", "appkey": self.app_key, "appsecret": self.app_secret}
        for attempt in range(self.max_retries + 1):
            self.throttle.wait()
            try:
                resp = self.session.post(self.base_url + PATHS["token"], json=body, timeout=self.timeout, allow_redirects=False,
                                         headers={"content-type": "application/json; charset=utf-8"})
            except (requests.ConnectionError, requests.Timeout) as exc:
                if attempt >= self.max_retries:
                    raise KISAPIError("NETWORK", f"토큰 발급 네트워크 오류: {exc}") from exc
                self._backoff(attempt, f"토큰 발급 네트워크 오류: {type(exc).__name__}")
                continue
            data = self._safe_json(resp)
            token = data.get("access_token")
            if resp.status_code == 200 and token:
                expires = self._parse_token_expiry(data)
                self._token, self._token_expires = token, expires
                if not getattr(self, "memory_tokens", False):
                    self._save_cached_token()
                self.log.info("새 접근토큰 발급 완료 (만료: %s)", expires)
                return token
            code = str(data.get("error_code") or data.get("msg_cd") or resp.status_code)
            msg = str(data.get("error_description") or data.get("msg1") or "토큰 발급 실패")
            if code in TOKEN_ISSUE_LIMIT_CODES and attempt < self.max_retries:
                self.log.warning("토큰 발급 1분 제한(%s) → 61초 대기 후 재시도", code)
                self._sleep(61)
                continue
            if resp.status_code >= 500 and attempt < self.max_retries:
                self._backoff(attempt, f"토큰 발급 서버 오류 HTTP {resp.status_code}")
                continue
            raise KISAPIError(code, msg, http_status=resp.status_code)
        raise KISAPIError("TOKEN", "토큰 발급 재시도 초과")

    def _parse_token_expiry(self, data: dict[str, Any]) -> datetime:
        now = self._clock()
        raw = data.get("access_token_token_expired")
        if raw:
            try:
                return datetime.strptime(str(raw), "%Y-%m-%d %H:%M:%S").replace(tzinfo=KST)
            except ValueError:
                pass
        expires_in = _to_int(data.get("expires_in"), 86400)
        return now + timedelta(seconds=expires_in)

    # ------------------------------------------------------------------
    # 공통 요청
    # ------------------------------------------------------------------
    def _backoff(self, attempt: int, reason: str) -> None:
        delay = self.backoff_base * (2 ** attempt)
        # 일시적 거절(호출한도/서버 500)은 재시도로 대부분 자동 복구되므로 화면에 경고로 띄우지 않고 집계만 한다.
        # 재시도를 모두 실패하면 상위에서 KISAPIError → 오류(ERROR)로 기록/알림된다.
        self.transient_retries += 1
        kind = "호출한도" if "호출 한도" in reason else ("서버오류" if "서버 오류" in reason else "네트워크")
        self.retry_kinds[kind] = self.retry_kinds.get(kind, 0) + 1
        self.log.debug("%s → %.1f초 후 재시도 (%d/%d)", reason, delay, attempt + 1, self.max_retries)
        self._sleep(delay)

    @staticmethod
    def _safe_json(resp: requests.Response) -> dict[str, Any]:
        try:
            data = resp.json()
            return data if isinstance(data, dict) else {}
        except ValueError:
            return {}

    def _headers(self, tr_id: str, tr_cont: str = "") -> dict[str, str]:
        return {
            "content-type": "application/json; charset=utf-8",
            "authorization": f"Bearer {self.get_token()}",
            "appkey": self.app_key,
            "appsecret": self.app_secret,
            "tr_id": tr_id,
            "tr_cont": tr_cont,
            "custtype": "P",
        }

    def request(self, method: str, path: str, tr_id: str, *, params: dict[str, Any] | None = None,
                body: dict[str, Any] | None = None, tr_cont: str = "", idempotent: bool = True,
                guard: Callable[[], bool] | None = None) -> tuple[dict[str, Any], dict[str, str]]:
        """KIS API 호출. 성공 시 (body_json, response_headers) 반환.
        guard: 매 전송(재시도 포함) 직전에 호출. False 면 전송하지 않고 OrderBlockedError."""
        url = self.base_url + path
        token_refreshed = False
        attempt = 0
        while True:
            self.throttle.wait()
            headers = self._headers(tr_id, tr_cont)
            if method.upper() != 'GET' and (Path(__file__).resolve().parent / '.trading-disabled').exists():
                raise OrderBlockedError('HOST_DISABLED', 'Order blocked: this installation no longer owns trading.')
            # A local live session can only narrow the per-order guard. Re-evaluate
            # it after the journal/strategy guard and before every transport attempt.
            if guard is not None and not guard():
                raise OrderBlockedError("BLOCKED", f"{tr_id} 전송 직전 검사 실패(장 운영시간/진입시간 경과) - 전송 안 함")
            session_guard = getattr(self, 'session_guard', None)
            if method != 'GET' and session_guard is not None:
                if guard is None or not session_guard(method, path, tr_id, body):
                    raise OrderBlockedError('SESSION_BLOCKED', 'Order blocked by desktop session')
            try:
                if method == "GET":
                    resp = self.session.get(url, headers=headers, params=params, timeout=self.timeout, allow_redirects=False)
                else:
                    resp = self.session.post(url, headers=headers, json=body, timeout=self.timeout, allow_redirects=False)
            except requests.ConnectTimeout as exc:
                # 연결 자체가 안 됨 → 서버에 도달하지 않았으므로 주문도 재시도 안전
                if attempt >= self.max_retries:
                    raise KISAPIError("NETWORK", f"연결 시간 초과: {exc}") from exc
                self._backoff(attempt, f"{tr_id} 연결 시간 초과")
                attempt += 1
                continue
            except (requests.ConnectionError, requests.Timeout) as exc:
                if not idempotent:
                    raise OrderUncertainError("UNCERTAIN", f"주문 응답 미수신({type(exc).__name__}) - 체결조회로 확인 필요") from exc
                if attempt >= self.max_retries:
                    raise KISAPIError("NETWORK", f"네트워크 오류: {exc}") from exc
                self._backoff(attempt, f"{tr_id} 네트워크 오류 {type(exc).__name__}")
                attempt += 1
                continue
            except requests.RequestException as exc:
                # 응답 수신 중 오류(ChunkedEncodingError 등): 전송은 됐을 수 있음 → 주문은 재전송하지 않고 '불확실'
                if not idempotent:
                    raise OrderUncertainError("UNCERTAIN", f"주문 응답 수신 오류({type(exc).__name__}) - 체결조회로 확인 필요") from exc
                if attempt >= self.max_retries:
                    raise KISAPIError("NETWORK", f"응답 수신 오류: {exc}") from exc
                self._backoff(attempt, f"{tr_id} 응답 수신 오류 {type(exc).__name__}")
                attempt += 1
                continue

            data = self._safe_json(resp)
            msg_cd = str(data.get("msg_cd", ""))
            rt_cd = str(data.get("rt_cd", ""))

            # 호출 한도 초과: 서버가 처리하지 않고 거절한 것이므로 주문도 재시도 안전
            if msg_cd in RATE_LIMIT_CODES or resp.status_code == 429:
                if attempt >= self.max_retries:
                    raise KISAPIError(msg_cd or "RATE_LIMIT", "호출 한도 초과 재시도 실패", http_status=resp.status_code)
                self._backoff(attempt, f"{tr_id} 초당 호출 한도 초과")
                attempt += 1
                continue

            # 토큰 만료: 1회 강제 재발급 후 재시도
            if msg_cd in TOKEN_INVALID_CODES or (resp.status_code == 401 and not token_refreshed):
                if token_refreshed:
                    raise KISAPIError(msg_cd or "AUTH", str(data.get("msg1", "인증 실패")), http_status=resp.status_code)
                self.log.warning("접근토큰 만료/무효(%s) → 재발급", msg_cd or resp.status_code)
                self.get_token(force=True)
                token_refreshed = True
                continue

            if resp.status_code >= 500:
                if not idempotent:
                    raise OrderUncertainError(str(resp.status_code), "주문 중 서버 오류 - 체결조회로 확인 필요",
                                              http_status=resp.status_code)
                if attempt >= self.max_retries:
                    raise KISAPIError(msg_cd or str(resp.status_code), str(data.get("msg1", "서버 오류")),
                                      http_status=resp.status_code)
                self._backoff(attempt, f"{tr_id} 서버 오류 HTTP {resp.status_code}")
                attempt += 1
                continue

            if not idempotent and resp.status_code == 200 and (not data or rt_cd == ""):
                # 주문이 접수됐는지 판단할 수 없는 응답(본문 없음/rt_cd 없음) → 거절로 단정하면 중복 주문 위험
                raise OrderUncertainError("UNCERTAIN", "주문 응답 판별 불가 - 체결조회로 확인 필요", http_status=200)
            if not idempotent and rt_cd not in ("0", "") and not msg_cd:
                # 실패 코드인데 거절 사유 코드도 없음 → 명확한 거절로 볼 수 없음
                raise OrderUncertainError("UNCERTAIN", f"주문 응답 불명확(rt_cd={rt_cd}) - 체결조회로 확인 필요",
                                          http_status=resp.status_code)
            if resp.status_code != 200 or not data:
                raise KISAPIError(msg_cd or str(resp.status_code), str(data.get("msg1", resp.text[:200])),
                                  http_status=resp.status_code)
            if rt_cd != "0":
                raise KISAPIError(msg_cd or "ERROR", str(data.get("msg1", "알 수 없는 오류")), http_status=resp.status_code)
            return data, {k.lower(): v for k, v in resp.headers.items()}

    def tr(self, name: str) -> str:
        return get_tr_id(name, self.mode)

    # ------------------------------------------------------------------
    # 시세
    # ------------------------------------------------------------------
    def get_current_price(self, code: str, market: str = "J") -> dict[str, Any]:
        """market: J=KRX(기본), NX=NXT, UN=통합."""
        _validate_code(code)
        if market not in ("J", "NX", "UN"):
            raise InvalidOrderError(f"시세 시장 구분은 J/NX/UN: {market!r}")
        data, _ = self.request("GET", PATHS["price"], self.tr("price"),
                               params={"FID_COND_MRKT_DIV_CODE": market, "FID_INPUT_ISCD": code})
        o = data.get("output") or {}
        return {
            "code": code,
            "price": _to_float(o.get("stck_prpr")),
            "open": _to_float(o.get("stck_oprc")),
            "high": _to_float(o.get("stck_hgpr")),
            "low": _to_float(o.get("stck_lwpr")),
            "volume": _to_int(o.get("acml_vol")),
            "upper_limit": _to_float(o.get("stck_mxpr")),
            "trading_halt": str(o.get("temp_stop_yn", "N")).upper() == "Y",
        }

    def get_paper_orderbook(self, code: str) -> dict[str, Any]:
        """Read a bounded-age KRX paper quote, never substitute last trade price.

        Official inquire_asking_price_exp_ccn: demo FHKST01010200, output1
        askp1/bidp1/aspr_acpt_hour. The server supplies HHMMSS, not a trade
        date: observed_at binds that time to this request's current KST day.
        Session eligibility, tick size and order authorization remain caller
        checks. This method only queries; it cannot enable or submit trading.
        """
        if self.mode != "virtual":
            raise KISAPIError("PAPER_ONLY", "모의 전용 호가 조회입니다.")
        if not isinstance(code, str) or re.fullmatch(r"[0-9]{6}", code) is None:
            raise KISAPIError("BAD_PAPER_QUOTE", "모의 호가 종목코드 형식이 올바르지 않습니다.")

        def clock_kst() -> datetime:
            stamp = self._clock()
            if not isinstance(stamp, datetime) or stamp.tzinfo is None or stamp.utcoffset() is None:
                raise KISAPIError("BAD_PAPER_QUOTE", "시간대가 확인되는 모의 호가 조회 시각이 필요합니다.")
            return stamp.astimezone(KST)

        def quote_price(value: Any) -> Decimal:
            if type(value) not in (str, int, float):
                raise ValueError("Invalid quote price")
            text = str(value).strip()
            if re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", text) is None:
                raise ValueError("Invalid quote price")
            exact = Decimal(text)
            numeric = float(exact)
            if not exact.is_finite() or exact <= 0 or not math.isfinite(numeric) or numeric <= 0:
                raise ValueError("Invalid quote price")
            return exact

        started_monotonic = time.monotonic()
        started = clock_kst()
        data, _ = self.request("GET", "/uapi/domestic-stock/v1/quotations/inquire-asking-price-exp-ccn",
                               "FHKST01010200", params={"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": code})
        received = clock_kst()
        elapsed = time.monotonic() - started_monotonic
        wall_elapsed = received.timestamp() - started.timestamp()
        if (not math.isfinite(elapsed) or not 0 <= elapsed <= 5
                or not 0 <= wall_elapsed <= 5 or started.date() != received.date()):
            raise KISAPIError("STALE_PAPER_QUOTE", "모의 호가 조회의 5초 유효 시간을 확인하지 못했습니다.")
        try:
            quote = data.get("output1") if isinstance(data, dict) else None
            if not isinstance(quote, dict):
                raise ValueError("Missing order book")
            bid, ask = quote_price(quote.get("bidp1")), quote_price(quote.get("askp1"))
            server_time = quote.get("aspr_acpt_hour")
            if not isinstance(server_time, str) or re.fullmatch(r"[0-9]{6}", server_time) is None:
                raise ValueError("Missing server quote time")
            observed = received.replace(hour=int(server_time[:2]), minute=int(server_time[2:4]),
                                        second=int(server_time[4:]), microsecond=0)
            if bid > ask or ask - bid > bid * Decimal("0.002"):
                raise ValueError("Invalid or wide order book")
        except (ValueError, InvalidOperation, OverflowError):
            raise KISAPIError("BAD_PAPER_QUOTE", "서버 시각 또는 매수·매도 호가를 검증하지 못했습니다.") from None
        age = received.timestamp() - observed.timestamp()
        if not 0 <= age <= 5:
            raise KISAPIError("STALE_PAPER_QUOTE", "서버 호가 시각이 미래이거나 5초를 초과했습니다.")
        return {"code": code, "bid": float(bid), "ask": float(ask),
                "observed_at": observed.isoformat(), "received_at": received.isoformat(),
                "market": "KRX", "supported": True}

    def get_ws_approval_key(self) -> str:
        """실시간(웹소켓) 접속키 발급. 시세 수신 전용 (주문과 무관). 키는 로그에 남기지 않는다."""
        self.throttle.wait()
        try:
            resp = self.session.post(self.base_url + "/oauth2/Approval", timeout=self.timeout, allow_redirects=False,
                                     json={"grant_type": "client_credentials", "appkey": self.app_key,
                                           "secretkey": self.app_secret})
        except requests.RequestException as exc:
            raise KISAPIError("NETWORK", f"웹소켓 접속키 발급 실패: {type(exc).__name__}") from None
        data = self._safe_json(resp)
        key = data.get("approval_key") if isinstance(data, dict) else None
        if resp.status_code != 200 or not isinstance(key, str) or not key.strip():
            raise KISAPIError(str(data.get("msg_cd", resp.status_code)) if isinstance(data, dict) else "AUTH",
                              "웹소켓 접속키 발급 실패", http_status=resp.status_code)
        return key.strip()

    def get_investor_flow(self, code: str) -> list[dict[str, Any]]:
        """일별 외국인·기관·개인 순매수 대금(백만원). 최신일이 앞. 값이 비어 있는 날(장중 당일)은 제외.
        2026-11-25 모의서버 실측: 최근 30거래일, 당일 행은 장중에 빈 문자열."""
        _validate_code(code)
        data, _ = self.request("GET", PATHS["investor"], self.tr("investor"),
                               params={"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": code})
        out = data.get("output")
        if not isinstance(out, list):
            raise KISAPIError("BAD_RESPONSE", "투자자 매매동향 응답 형식 오류(output 목록 없음)")
        rows = []
        for r in out:
            if not isinstance(r, dict):
                continue
            d = str(r.get("stck_bsop_date", "")).strip()
            vals = [str(r.get(k, "")).replace(",", "").strip()
                    for k in ("frgn_ntby_tr_pbmn", "orgn_ntby_tr_pbmn", "prsn_ntby_tr_pbmn")]
            if not re.fullmatch(r"\d{8}", d) or any(v == "" for v in vals):
                continue
            try:
                foreign, inst, indiv = (float(v) for v in vals)
            except ValueError:
                continue
            if not all(math.isfinite(x) for x in (foreign, inst, indiv)):
                continue
            rows.append({"date": d, "foreign": foreign, "institution": inst, "individual": indiv})
        rows.sort(key=lambda r: r["date"], reverse=True)
        return rows

    def get_index_daily(self, index_code: str, start: str, end: str) -> dict[str, Any]:
        """지수 일봉 + 현재 등락률. index_code: 0001=KOSPI, 1001=KOSDAQ.
        반환: {"change_pct": 당일 등락률(%), "price": 현재지수, "closes": [(날짜, 종가), ...] 오름차순(당일 포함)}"""
        if not re.fullmatch(r"\d{4}", str(index_code)):
            raise InvalidOrderError(f"지수 코드는 4자리 숫자여야 합니다: {index_code!r}")
        data, _ = self.request("GET", PATHS["index_daily"], self.tr("index_daily"), params={
            "FID_COND_MRKT_DIV_CODE": "U", "FID_INPUT_ISCD": index_code, "FID_INPUT_DATE_1": start,
            "FID_INPUT_DATE_2": end, "FID_PERIOD_DIV_CODE": "D"})
        o1 = data.get("output1")
        if not isinstance(o1, dict):
            raise KISAPIError("BAD_RESPONSE", "지수 시세 응답 형식 오류(output1 없음)")
        closes = []
        for r in data.get("output2") or []:
            if not isinstance(r, dict):
                continue
            d = str(r.get("stck_bsop_date", "")).strip()
            v = _to_float(r.get("bstp_nmix_prpr"))
            if re.fullmatch(r"\d{8}", d) and math.isfinite(v) and v > 0:
                closes.append((d, v))
        closes.sort()
        return {"change_pct": _req_num(o1, "bstp_nmix_prdy_ctrt"), "price": _req_num(o1, "bstp_nmix_prpr"),
                "closes": closes}

    def get_trade_strength(self, code: str) -> float | None:
        """당일 체결강도(매수체결량/매도체결량×100). 100 초과 = 매수세 우위. 값이 없으면 None."""
        _validate_code(code)
        data, _ = self.request("GET", PATHS["ccnl"], self.tr("ccnl"),
                               params={"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": code})
        out = data.get("output")
        if not isinstance(out, list) or not out or not isinstance(out[0], dict):
            return None
        s = str(out[0].get("tday_rltv", "")).replace(",", "").strip()
        try:
            v = float(s)
        except ValueError:
            return None
        return v if math.isfinite(v) and v >= 0 else None

    def get_daily_ohlcv(self, code: str, start: str, end: str) -> list[dict[str, Any]]:
        """기간별 일봉(수정주가). 1회 최대 100건. 날짜 오름차순 반환."""
        _validate_code(code)
        data, _ = self.request("GET", PATHS["daily_chart"], self.tr("daily_chart"), params={
            "FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": code, "FID_INPUT_DATE_1": start,
            "FID_INPUT_DATE_2": end, "FID_PERIOD_DIV_CODE": "D", "FID_ORG_ADJ_PRC": "0",
        })
        rows = []
        for r in data.get("output2") or []:
            d = str(r.get("stck_bsop_date", "")).strip()
            if not re.fullmatch(r"\d{8}", d):
                continue
            rows.append({
                "date": d, "open": _to_float(r.get("stck_oprc")), "high": _to_float(r.get("stck_hgpr")),
                "low": _to_float(r.get("stck_lwpr")), "close": _to_float(r.get("stck_clpr")),
                "volume": _to_int(r.get("acml_vol")),
            })
        rows = [r for r in rows if r["close"] > 0]
        rows.sort(key=lambda r: r["date"])
        return rows

    def get_daily_ohlcv_range(self, code: str, start: str, end: str, max_pages: int = 50) -> list[dict[str, Any]]:
        """100건 제한을 넘어서는 장기간 일봉 (백테스트용)."""
        result: dict[str, dict[str, Any]] = {}
        cur_end = end
        for _ in range(max_pages):
            rows = self.get_daily_ohlcv(code, start, cur_end)
            if not rows:
                break
            for r in rows:
                result[r["date"]] = r
            first = rows[0]["date"]
            if first <= start:
                break
            prev = datetime.strptime(first, "%Y%m%d") - timedelta(days=1)
            cur_end = prev.strftime("%Y%m%d")
            if cur_end < start:
                break
        return [result[d] for d in sorted(result)]

    # ------------------------------------------------------------------
    # 계좌
    # ------------------------------------------------------------------
    def _account(self) -> dict[str, str]:
        return {"CANO": self.account_no, "ACNT_PRDT_CD": self.account_prdt_cd}

    def get_balance(self) -> dict[str, Any]:
        holdings: list[dict[str, Any]] = []
        summary: dict[str, Any] = {}
        fk, nk, tr_cont = "", "", ""
        for _ in range(20):  # 페이지 수 안전 상한
            params = {**self._account(), "AFHR_FLPR_YN": "N", "OFL_YN": "", "INQR_DVSN": "02", "UNPR_DVSN": "01",
                      "FUND_STTL_ICLD_YN": "N", "FNCG_AMT_AUTO_RDPT_YN": "N", "PRCS_DVSN": "00",
                      "CTX_AREA_FK100": fk, "CTX_AREA_NK100": nk}
            data, headers = self.request("GET", PATHS["balance"], self.tr("balance"), params=params, tr_cont=tr_cont)
            rows = data.get("output1")
            if rows is None or not isinstance(rows, list):
                raise KISAPIError("BAD_BALANCE", "잔고 응답에 보유종목(output1) 목록이 없습니다.")
            for r in rows:
                qty = _req_num(r, "hldg_qty", int)
                if qty <= 0:
                    continue
                code = str(r.get("pdno", "")).strip()
                if not re.fullmatch(r"\d{6}", code):
                    raise KISAPIError("BAD_BALANCE", f"잔고 응답의 종목코드가 올바르지 않습니다: {code!r}")
                holdings.append({
                    "code": code, "name": str(r.get("prdt_name", "")).strip(),
                    "qty": qty, "ord_psbl_qty": max(0, _req_num(r, "ord_psbl_qty", int)),
                    "avg_price": _req_num(r, "pchs_avg_pric", float), "current_price": _req_num(r, "prpr", float),
                    "eval_pnl": _to_float(r.get("evlu_pfls_amt")), "eval_pnl_pct": _to_float(r.get("evlu_pfls_rt")),
                })
            out2 = data.get("output2") or []
            if out2:
                summary = out2[0] if isinstance(out2, list) else out2
            if str(headers.get("tr_cont", "")).upper() in ("F", "M"):
                fk, nk, tr_cont = data.get("ctx_area_fk100", ""), data.get("ctx_area_nk100", ""), "N"
                continue
            break
        else:
            raise KISAPIError("BAD_BALANCE", "잔고조회 페이지 수 상한 초과 - 조회 미완료")
        # 검증되지 않은 잔고로 손실한도(Kill-Switch)/포지션 삭제를 판단하면 안 되므로 필수 필드 누락 시 오류 처리
        if not isinstance(summary, dict) or not summary:
            raise KISAPIError("BAD_BALANCE", "잔고 응답에 계좌 요약(output2)이 없습니다.")
        cash = _req_num(summary, "dnca_tot_amt", float)
        total = _req_num(summary, "tot_evlu_amt", float)
        d2_cash = _to_float(summary.get("prvs_rcdl_excc_amt"), cash)
        if cash < 0 or total < 0:
            raise KISAPIError("BAD_BALANCE", f"잔고 금액이 음수입니다: cash={cash}, total={total}")
        if total == 0 and (cash > 0 or holdings):
            raise KISAPIError("BAD_BALANCE", "총평가금액이 0 인데 예수금/보유종목이 있습니다(불완전 응답).")
        from broker_costs import daily_costs
        return {"cash": cash, "d2_cash": d2_cash, "total_equity": total, "holdings": holdings,
                "broker_costs":daily_costs(summary)}

    def get_orderable_cash(self, code: str, price: float) -> dict[str, int | None]:
        """주문가능현금 / 미수없는 매수가능수량. 필드가 없으면 None (0 과 구분)."""
        _validate_code(code)
        params = {**self._account(), "PDNO": code, "ORD_UNPR": str(int(price)) if price > 0 else "",
                  "ORD_DVSN": "00" if price > 0 else "01", "CMA_EVLU_AMT_ICLD_YN": "N", "OVRS_ICLD_YN": "N"}
        data, _ = self.request("GET", PATHS["orderable"], self.tr("orderable"), params=params)
        o = data.get("output") or {}

        def opt_int(*keys: str) -> int | None:
            for k in keys:
                v = o.get(k)
                if v is not None and str(v).strip() != "":
                    return _to_int(v)
            return None

        return {"cash": opt_int("ord_psbl_cash"), "max_qty": opt_int("nrcvb_buy_qty", "max_buy_qty")}

    def get_today_orders(self, trade_date: str | None = None) -> list[dict[str, Any]]:
        day = trade_date or self._clock().strftime("%Y%m%d")
        orders: list[dict[str, Any]] = []
        fk, nk, tr_cont = "", "", ""
        for _ in range(20):
            params = {**self._account(), "INQR_STRT_DT": day, "INQR_END_DT": day, "SLL_BUY_DVSN_CD": "00",
                      "INQR_DVSN": "00", "PDNO": "", "CCLD_DVSN": "00", "ORD_GNO_BRNO": "", "ODNO": "",
                      "INQR_DVSN_3": "00", "INQR_DVSN_1": "", "CTX_AREA_FK100": fk, "CTX_AREA_NK100": nk}
            params['EXCG_ID_DVSN_CD'] = 'KRX' if self.mode == 'virtual' else 'ALL'
            data, headers = self.request("GET", PATHS["daily_ccld"], self.tr("daily_ccld"), params=params, tr_cont=tr_cont)
            rows = data.get("output1")
            # 불완전한 조회 결과를 '주문 없음'으로 해석하면 응답유실 주문을 미접수로 오판 → 중복 주문 위험
            if rows is None or not isinstance(rows, list):
                raise KISAPIError("BAD_CCLD", "체결조회 응답에 주문 목록(output1)이 없습니다.")
            for r in rows:
                if not isinstance(r,dict):
                    raise KISAPIError('BAD_CCLD', '주문 상세 행 형식이 올바르지 않습니다.')
                odno = str(r.get("odno", "")).strip()
                side_cd = str(r.get("sll_buy_dvsn_cd", "")).strip()
                if not odno or side_cd not in ("01", "02"):
                    raise KISAPIError("BAD_CCLD", f"체결조회 응답 필드 누락: odno={odno!r}, sll_buy_dvsn_cd={side_cd!r}")
                parsed = {
                    "odno": odno, "org_no": str(r.get("ord_gno_brno", "")).strip(),
                    "code": str(r.get("pdno", "")).strip(),
                    "side": "SELL" if side_cd == "01" else "BUY",
                    "ord_qty": _req_num(r, "ord_qty", int), "filled_qty": _req_num(r, "tot_ccld_qty", int),
                    "avg_price": _to_float(r.get("avg_prvs")), "remaining_qty": _req_num(r, "rmn_qty", int),
                    "cancelled": str(r.get("cncl_yn", "N")).upper() == "Y",
                    "rejected_qty": _to_int(r.get("rjct_qty")),
                    "order_date": str(r.get("ord_dt", day)).strip() or day,
                    "order_time": str(r.get("ord_tmd", "")).strip(),   # HHMMSS
                }
                if (min(parsed['ord_qty'],parsed['filled_qty'],parsed['remaining_qty'])<0
                        or parsed['filled_qty']+parsed['remaining_qty']>parsed['ord_qty']):
                    raise KISAPIError('BAD_CCLD', '주문·체결·잔여 수량의 관계가 올바르지 않습니다.')
                if not str(r.get("ord_dt","")).strip():
                    parsed["date_inferred"] = True
                orders.append(parsed)
            if str(headers.get("tr_cont", "")).upper() in ("F", "M"):
                fk, nk, tr_cont = data.get("ctx_area_fk100", ""), data.get("ctx_area_nk100", ""), "N"
                continue
            break
        else:
            raise KISAPIError("BAD_CCLD", "체결조회 페이지 수 상한 초과 - 조회 미완료")
        return orders

    def get_order_totals(self, trade_date: str, code: str, side: str) -> dict[str, float]:
        """일별 주문체결조회의 '합계(output2)'를 종목·매수/매도 구분으로 조회.
        합계는 주문번호별 대사나 확정 수수료·세금 증거로 대체하지 않는다."""
        _validate_code(code)
        side = side.upper()
        if side not in ("BUY", "SELL"):
            raise InvalidOrderError(f"side 는 BUY/SELL: {side!r}")
        params = {**self._account(), "INQR_STRT_DT": trade_date, "INQR_END_DT": trade_date,
                  "SLL_BUY_DVSN_CD": "02" if side == "BUY" else "01", "INQR_DVSN": "00", "PDNO": code,
                  "CCLD_DVSN": "00", "ORD_GNO_BRNO": "", "ODNO": "", "INQR_DVSN_3": "00", "INQR_DVSN_1": "",
                  "CTX_AREA_FK100": "", "CTX_AREA_NK100": ""}
        params['EXCG_ID_DVSN_CD'] = 'KRX' if self.mode == 'virtual' else 'ALL'
        data, _ = self.request("GET", PATHS["daily_ccld"], self.tr("daily_ccld"), params=params)
        out2 = data.get("output2")
        if isinstance(out2, list):
            out2 = out2[0] if out2 else None
        if not isinstance(out2, dict):
            raise KISAPIError("BAD_CCLD", "체결조회 합계(output2)가 없습니다.")
        return {"ord_qty": _req_num(out2, "tot_ord_qty", int), "filled_qty": _req_num(out2, "tot_ccld_qty", int),
                "filled_amt": _req_num(out2, "tot_ccld_amt", float)}

    # ------------------------------------------------------------------
    # 주문
    # ------------------------------------------------------------------
    def place_order(self, code: str, side: str, qty: int, price: float = 0, order_type: str = "MARKET",
                    guard: Callable[[], bool] | None = None, exchange: str = "KRX") -> dict[str, Any]:
        """exchange: KRX(기본, 기존 경로 그대로) / NXT(대체거래소) / SOR(최선집행). NXT·SOR 는 실전투자 전용."""
        _validate_code(code)
        side = side.upper()
        if side not in ("BUY", "SELL"):
            raise InvalidOrderError(f"side 는 BUY/SELL: {side!r}")
        _validate_qty(qty)
        exchange = str(exchange).upper()
        if exchange not in DOMESTIC_EXCHANGES:
            raise InvalidOrderError(f"거래소는 KRX/NXT/SOR: {exchange!r}")
        if exchange != "KRX" and self.mode != "real":
            raise UnsupportedInModeError(f"{exchange} 주문은 모의투자에서 지원되지 않습니다(모의투자는 KRX 만).")
        order_type = order_type.upper()
        if self.mode == "real" and side == "BUY" and order_type != "LIMIT":
            raise InvalidOrderError("국내 실전 시장가 매수 금지")
        if order_type == "MARKET":
            ord_dvsn, unpr = "01", "0"
        elif order_type == "LIMIT":
            if (isinstance(price, bool) or not isinstance(price, (int, float))
                    or not math.isfinite(price) or price <= 0 or int(price) != price):
                raise InvalidOrderError("국내 지정가 가격은 양의 유한한 정수 원 단위여야 합니다.")
            if self.mode == "real" and side == "BUY" and price % krx_tick(price):
                raise InvalidOrderError("지정가 호가 단위 오류")
            ord_dvsn, unpr = "00", str(int(price))
        else:
            raise InvalidOrderError(f"지원하지 않는 주문 유형: {order_type}")
        body = {**self._account(), "PDNO": code, "ORD_DVSN": ord_dvsn, "ORD_QTY": str(qty), "ORD_UNPR": unpr}
        if exchange == "KRX" and self.mode == "virtual":
            tr_id = self.tr("buy" if side == "BUY" else "sell")
        else:
            body.update({"EXCG_ID_DVSN_CD": exchange, "SLL_TYPE": "01" if side == "SELL" else "", "CNDT_PRIC": ""})
            tr_id = self.tr("buy_ex" if side == "BUY" else "sell_ex")
        self.log.info("주문 요청 %s %s %d주 (%s, %s, TR=%s)", side, code, qty, order_type, exchange, tr_id)
        data, _ = self.request("POST", PATHS["order"], tr_id, body=body, idempotent=False, guard=guard)
        out = data.get("output") or {}
        odno = str(out.get("ODNO", "") if isinstance(out, dict) else "").strip()
        if not odno:
            # rt_cd=0 인데 주문번호가 없음 → 접수 여부 불확실
            raise OrderUncertainError("UNCERTAIN", f"주문번호 누락 응답: {data.get('msg1', '')}")
        return {"odno": odno, "org_no": str(out.get("KRX_FWDG_ORD_ORGNO", "")).strip(),
                "order_time": str(out.get("ORD_TMD", "")), "message": str(data.get("msg1", ""))}

    def cancel_order(self, org_no: str, odno: str, qty: int = 0,
                     guard: Callable[[], bool] | None = None, exchange: str = "KRX") -> dict[str, Any]:
        if not odno:
            raise InvalidOrderError("취소할 주문번호가 없습니다.")
        exchange = str(exchange).upper()
        if exchange not in DOMESTIC_EXCHANGES:
            raise InvalidOrderError(f"거래소는 KRX/NXT/SOR: {exchange!r}")
        if exchange != "KRX" and self.mode != "real":
            raise UnsupportedInModeError(f"{exchange} 주문 취소는 모의투자에서 지원되지 않습니다.")
        body = {**self._account(), "KRX_FWDG_ORD_ORGNO": org_no, "ORGN_ODNO": odno, "ORD_DVSN": "00",
                "RVSE_CNCL_DVSN_CD": "02", "ORD_QTY": str(int(qty)) if qty > 0 else "0", "ORD_UNPR": "0",
                "QTY_ALL_ORD_YN": "N" if qty > 0 else "Y"}
        tr_name = "cancel"
        if exchange != "KRX" or self.mode == "real":   # 원주문과 같은 거래소로 취소해야 한다
            body["EXCG_ID_DVSN_CD"] = exchange
            tr_name = "cancel_ex"
        data, _ = self.request("POST", PATHS["cancel"], self.tr(tr_name), body=body, idempotent=False, guard=guard)
        return {"odno": str((data.get("output") or {}).get("ODNO", "")), "message": str(data.get("msg1", ""))}

    # ------------------------------------------------------------------
    # 해외주식(미국) - 수동 주문 도구(order_cli.py) 전용. 자동매매 루프는 사용하지 않는다.
    # ------------------------------------------------------------------
    def get_us_price(self, symbol: str, exchange: str = "NASD", daytime: bool = False) -> dict[str, Any]:
        """미국 주식 현재가(USD). daytime=True 면 주간거래 시세(EXCD BAQ/BAY/BAA).
        무료 시세는 지연될 수 있으므로 주문 가격 보호 범위 확인용으로만 쓴다."""
        symbol, exchange = _validate_symbol(symbol), _validate_us_exchange(exchange)
        excd = (US_DAYTIME_EXCD if daytime else US_EXCHANGES)[exchange]
        data, _ = self.request("GET", PATHS["us_price"], self.tr("us_price"),
                               params={"AUTH": "", "EXCD": excd, "SYMB": symbol})
        o = data.get("output")
        if not isinstance(o, dict):
            raise KISAPIError("BAD_RESPONSE", "해외 현재가 응답 형식 오류(output 없음)")
        last = _req_num(o, "last", float)
        if last <= 0:
            raise KISAPIError("BAD_RESPONSE", f"해외 현재가가 0 이하입니다(종목/거래소 확인): {symbol} {exchange}")
        return {"symbol": symbol, "exchange": exchange, "price": last, "prev_close": _to_float(o.get("base")),
                "volume": _to_int(o.get("tvol")), "orderable": str(o.get("ordy", "")).strip()}

    def place_us_order(self, symbol: str, side: str, qty: int, price: float, exchange: str = "NASD",
                       daytime: bool = False, guard: Callable[[], bool] | None = None) -> dict[str, Any]:
        """미국 주식 지정가 주문(USD). daytime=True 면 주간(야간 세션) 주문 API - 실전 전용.
        시장가/LOO/LOC 등은 의도적으로 지원하지 않는다(시간외 호가 공백에서의 체결가 급변 방지)."""
        symbol, exchange = _validate_symbol(symbol), _validate_us_exchange(exchange)
        side = side.upper()
        if side not in ("BUY", "SELL"):
            raise InvalidOrderError(f"side 는 BUY/SELL: {side!r}")
        _validate_qty(qty)
        unpr = _us_price_str(price)
        body = {**self._account(), "OVRS_EXCG_CD": exchange, "PDNO": symbol, "ORD_QTY": str(qty),
                "OVRS_ORD_UNPR": unpr, "CTAC_TLNO": "", "MGCO_APTM_ODNO": "", "ORD_SVR_DVSN_CD": "0", "ORD_DVSN": "00"}
        if daytime:
            path, tr_id = PATHS["us_day_order"], self.tr("us_day_buy" if side == "BUY" else "us_day_sell")
        else:
            body["SLL_TYPE"] = "00" if side == "SELL" else ""
            path, tr_id = PATHS["us_order"], self.tr("us_buy" if side == "BUY" else "us_sell")
        self.log.info("미국 주문 요청 %s %s %d주 @%s USD (%s%s, TR=%s)", side, symbol, qty, unpr, exchange,
                      ", 주간" if daytime else "", tr_id)
        data, _ = self.request("POST", path, tr_id, body=body, idempotent=False, guard=guard)
        out = data.get("output") or {}
        odno = str(out.get("ODNO", "") if isinstance(out, dict) else "").strip()
        if not odno:
            raise OrderUncertainError("UNCERTAIN", f"주문번호 누락 응답: {data.get('msg1', '')}")
        return {"odno": odno, "org_no": str(out.get("KRX_FWDG_ORD_ORGNO", "")).strip(),
                "order_time": str(out.get("ORD_TMD", "")), "message": str(data.get("msg1", ""))}

    def cancel_us_order(self, symbol: str, odno: str, qty: int, exchange: str = "NASD", daytime: bool = False,
                        guard: Callable[[], bool] | None = None) -> dict[str, Any]:
        symbol, exchange = _validate_symbol(symbol), _validate_us_exchange(exchange)
        if not str(odno).strip():
            raise InvalidOrderError("취소할 주문번호가 없습니다.")
        _validate_qty(qty)
        body = {**self._account(), "OVRS_EXCG_CD": exchange, "PDNO": symbol, "ORGN_ODNO": str(odno).strip(),
                "RVSE_CNCL_DVSN_CD": "02", "ORD_QTY": str(qty), "OVRS_ORD_UNPR": "0", "MGCO_APTM_ODNO": "",
                "ORD_SVR_DVSN_CD": "0"}
        if daytime:
            body["CTAC_TLNO"] = ""
            path, tr_id = PATHS["us_day_cancel"], self.tr("us_day_cancel")
        else:
            path, tr_id = PATHS["us_cancel"], self.tr("us_cancel")
        data, _ = self.request("POST", path, tr_id, body=body, idempotent=False, guard=guard)
        out = data.get("output") or {}
        return {"odno": str(out.get("ODNO", "") if isinstance(out, dict) else ""), "message": str(data.get("msg1", ""))}

    def _us_paged(self, path: str, tr_name: str, base: dict[str, str], rows_key: str) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        fk, nk, tr_cont = "", "", ""
        tr_id = self.tr(tr_name)
        for _ in range(20):
            data, headers = self.request("GET", path, tr_id, tr_cont=tr_cont,
                                         params={**self._account(), **base, "CTX_AREA_FK200": fk, "CTX_AREA_NK200": nk})
            page = data.get(rows_key)
            if isinstance(page, dict):
                page = [page]
            if not isinstance(page, list):
                raise KISAPIError("BAD_RESPONSE", f"해외 조회 응답에 목록({rows_key})이 없습니다.")
            rows.extend(r for r in page if isinstance(r, dict))
            if str(headers.get("tr_cont", "")).upper() in ("F", "M"):
                fk, nk, tr_cont = data.get("ctx_area_fk200", ""), data.get("ctx_area_nk200", ""), "N"
                continue
            return rows
        raise KISAPIError("BAD_RESPONSE", "해외 조회 페이지 수 상한 초과 - 조회 미완료")

    def get_us_balance(self, exchange: str = "NASD") -> list[dict[str, Any]]:
        """미국 주식 보유 목록(USD). 실전에서 NASD 는 미국 전체, 모의는 거래소별 조회."""
        exchange = _validate_us_exchange(exchange)
        rows = self._us_paged(PATHS["us_balance"], "us_balance", {"OVRS_EXCG_CD": exchange, "TR_CRCY_CD": "USD"}, "output1")
        out = []
        for r in rows:
            qty = _to_int(r.get("ovrs_cblc_qty"))
            symbol = str(r.get("ovrs_pdno", "")).strip()
            if qty <= 0 or not symbol:
                continue
            out.append({"symbol": symbol, "name": str(r.get("ovrs_item_name", "")).strip(), "qty": qty,
                        "ord_psbl_qty": max(0, _to_int(r.get("ord_psbl_qty"))),
                        "avg_price": _to_float(r.get("pchs_avg_pric")), "current_price": _to_float(r.get("now_pric2")),
                        "eval_pnl": _to_float(r.get("frcr_evlu_pfls_amt")), "eval_pnl_pct": _to_float(r.get("evlu_pfls_rt")),
                        "exchange": str(r.get("ovrs_excg_cd", exchange)).strip() or exchange})
        return out

    def get_us_open_orders(self, exchange: str = "NASD") -> list[dict[str, Any]]:
        """미국 주식 미체결 주문(실전 전용)."""
        exchange = _validate_us_exchange(exchange)
        rows = self._us_paged(PATHS["us_nccs"], "us_nccs", {"OVRS_EXCG_CD": exchange, "SORT_SQN": "DS"}, "output")
        out = []
        for r in rows:
            odno = str(r.get("odno", "")).strip()
            if not odno:
                continue
            out.append({"odno": odno, "symbol": str(r.get("pdno", "")).strip(),
                        "side": "SELL" if str(r.get("sll_buy_dvsn_cd", "")).strip() == "01" else "BUY",
                        "ord_qty": _to_int(r.get("ft_ord_qty")), "filled_qty": _to_int(r.get("ft_ccld_qty")),
                        "remaining_qty": _to_int(r.get("nccs_qty")), "price": _to_float(r.get("ft_ord_unpr3")),
                        "exchange": str(r.get("ovrs_excg_cd", exchange)).strip() or exchange,
                        "order_time": str(r.get("ord_tmd", "")).strip()})
        return out


def _validate_code(code: str) -> None:
    if not isinstance(code, str) or not re.fullmatch(r"\d{6}", code):
        raise InvalidOrderError(f"종목코드는 6자리 숫자 문자열이어야 합니다: {code!r}")


def _validate_qty(qty: Any) -> None:
    if isinstance(qty, bool) or not isinstance(qty, int):
        raise InvalidOrderError(f"주문 수량은 정수여야 합니다: {qty!r}")
    if qty <= 0:
        raise InvalidOrderError(f"주문 수량이 0주 이하입니다: {qty}")


def _validate_symbol(symbol: Any) -> str:
    s = symbol.strip().upper() if isinstance(symbol, str) else ""
    if not re.fullmatch(r"[A-Z][A-Z0-9./-]{0,11}", s):
        raise InvalidOrderError(f"미국 종목 심볼 형식 오류(예: AAPL, BRK/B): {symbol!r}")
    return s


def _validate_us_exchange(exchange: Any) -> str:
    e = exchange.strip().upper() if isinstance(exchange, str) else ""
    if e not in US_EXCHANGES:
        raise InvalidOrderError(f"미국 거래소는 NASD/NYSE/AMEX: {exchange!r}")
    return e


def _us_price_str(price: Any) -> str:
    """USD 지정가 문자열. $1 이상은 소수 2자리, $1 미만은 4자리까지만 허용(호가단위 위반 주문 방지)."""
    if isinstance(price, bool) or not isinstance(price, (int, float)) or not math.isfinite(price) or price <= 0:
        raise InvalidOrderError(f"미국 주문은 0보다 큰 지정가(USD)가 필요합니다: {price!r}")
    digits = 2 if price >= 1 else 4
    if abs(round(price, digits) - price) > 1e-9:
        raise InvalidOrderError(f"가격 소수 자릿수 초과(${price} → 소수 {digits}자리까지): {price!r}")
    return f"{price:.{digits}f}"


def krx_tick(price: float) -> int:
    """국내 주식 호가단위(2023-01 개편 기준, KRX·NXT 공통)."""
    for limit, tick in ((2_000, 1), (5_000, 5), (20_000, 10), (50_000, 50), (200_000, 100), (500_000, 500)):
        if price < limit:
            return tick
    return 1_000


def build_client(config: Any, secrets: Any, **kwargs: Any) -> KISClient:
    """AppConfig + Secrets 로 클라이언트 생성 (순환 참조 방지를 위해 타입은 Any)."""
    api = config.api
    return KISClient(
        mode=config.mode, base_url=config.domain, app_key=secrets.app_key, app_secret=secrets.app_secret,
        account_no=secrets.account_no, account_prdt_cd=secrets.account_prdt_cd, throttle_sec=config.throttle_sec,
        max_retries=int(api["max_retries"]), backoff_base=float(api["backoff_base_sec"]),
        timeout=float(api["timeout_sec"]), token_cache_path=config.token_cache_path,
        token_refresh_margin_sec=int(api["token_refresh_margin_sec"]), **kwargs,
    )
