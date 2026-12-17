"""Password-encrypted live settings. No dotenv, cloud, CLI secrets or paper paths."""
from __future__ import annotations

from copy import deepcopy
from datetime import date
from getpass import getpass
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
from dataclasses import asdict

from config import (DEFAULTS, AppConfig, Secrets, normalize_watchlist,
                    validate_config, enforce_domestic_runtime)
from dart import valid_dart_key

LIMIT_KRW = 50_000
RATES = ("buy_fee_pct", "sell_fee_pct", "sell_tax_pct")
VAULT = "live-profile.vault"


class Blocked(Exception):
    """Only fixed, non-sensitive reason strings may be displayed."""


def require(condition, message):
    if not condition:
        raise Blocked(message)


def home():
    return Path.home() / "AppData" / "Local" / "StockBot" / "domestic-live-v1"


def digest(path):
    with path.open("rb") as src:
        return hashlib.file_digest(src, "sha256").hexdigest()


def _key(password, salt):
    from cryptography.hazmat.primitives.kdf.scrypt import Scrypt
    require(len(password) >= 12, "설정 비밀번호는 12자 이상이어야 합니다.")
    return Scrypt(salt=salt, length=32, n=2**16, r=8, p=1).derive(password.encode())


def save(root, profile, password):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    salt, nonce = os.urandom(16), os.urandom(12)
    sealed = salt + nonce + AESGCM(_key(password, salt)).encrypt(
        nonce, json.dumps(profile, allow_nan=False).encode(), VAULT.encode())
    root.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=root)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(sealed)
            out.flush()
            os.fsync(out.fileno())
        os.replace(name, root / VAULT)
    finally:
        Path(name).unlink(missing_ok=True)


def load(root, password):
    path = root / VAULT
    require(path.is_file(), "실전 전용 설정이 없습니다. 먼저 prepare를 실행하세요.")
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.exceptions import InvalidTag
    data = path.read_bytes()
    require(44 <= len(data) <= 65536, "설정 파일 손상")
    try:
        return json.loads(AESGCM(_key(password, data[:16])).decrypt(
            data[16:28], data[28:], VAULT.encode()))
    except InvalidTag:
        raise Blocked("비밀번호가 다르거나 설정 파일이 변경됐습니다.") from None


def check(profile, today):
    require(set(profile) == {"credentials", "codes", "rates", "evidence", "sha256",
                             "valid_from", "valid_through"}, "실전 설정 형식 오류")
    credentials = Secrets(**profile["credentials"])
    require(re.fullmatch("[0-9]{8}", credentials.account_no)
            and credentials.account_prdt_cd == "01"
            and valid_dart_key(credentials.dart_key)
            and not credentials.anthropic_key and not credentials.openai_key
            and all(value and value.isascii() and not re.search(r"\s", value)
                    for value in (credentials.app_key, credentials.app_secret)),
            "국내 주식 전용 계좌, 실전 키 또는 DART 키를 확인하세요.")
    codes = normalize_watchlist(profile["codes"])
    require(1 <= len(codes) <= 18 and codes == profile["codes"]
            and all(code.isascii() for code in codes), "국내 보통주 감시 종목을 확인하세요.")
    rates = profile["rates"]
    require(set(rates) == set(RATES) and all(type(x) in (int, float) and 0 <= x <= 1
            for x in rates.values()) and rates["sell_tax_pct"] > 0, "비용 요율이 없거나 범위가 잘못됐습니다.")
    require(date.fromisoformat(profile["valid_from"]) <= today <= date.fromisoformat(profile["valid_through"]),
            "이 계좌의 수수료·세금 적용 기간을 다시 확인하세요.")
    evidence = Path(profile["evidence"])
    require(evidence.is_absolute() and evidence.is_file() and evidence.stat().st_size > 0
            and digest(evidence) == profile["sha256"], "요율 근거 파일이 없거나 변경됐습니다.")
    return credentials


def prepare(root, today):
    print("이 PC에만 실전 전용 설정을 보관합니다. 모의 키를 사용하지 마세요. 계좌 상품코드는 01입니다.")
    print("요율은 이 계좌의 국내 보통주 거래에 적용되는 최대 비율(%)입니다. 모르면 취소하세요.")
    print("정액·최저 수수료 등 비율만으로 계산할 수 없는 경우에는 사용하지 마세요.")
    creds = Secrets(getpass("실전 앱키 > ").strip(), getpass("실전 앱시크릿 > ").strip(),
                    getpass("전용 계좌 앞 8자리 > ").strip(), "01", dart_key=getpass("DART 키 > ").strip())
    path = Path(input("이 계좌의 요율 근거 파일 경로 > ").strip().strip('"')).resolve(strict=True)
    profile = dict(credentials=asdict(creds), codes=input("감시 종목코드 (공백 구분) > ").split(),
                   rates={k:float(input(label+" (%) > ")) for k,label in zip(
                       RATES, ("매수 수수료", "매도 수수료", "매도 세금 합계"))},
                   evidence=str(path), sha256=digest(path),
                   valid_from=input("요율 적용 시작일 (YYYY-MM-DD) > ").strip(),
                   valid_through=input("확인한 적용 마지막 날 (YYYY-MM-DD) > ").strip())
    check(profile, today)
    if (root / VAULT).exists():
        old = load(root, getpass("현재 설정 파일 비밀번호 > "))
        require(old["credentials"]["account_no"] == creds.account_no,
                "전용 계좌 변경은 원장·잔고 대사 후 별도 이관이 필요합니다.")
    require(input("위 계좌·요율을 원본과 직접 대조했다면 SAVE 입력 > ") == "SAVE", "설정 저장 취소")
    password = getpass("설정 보관용 새 비밀번호 (증권사 비밀번호 사용 금지, 12자 이상) > ")
    require(password == getpass("비밀번호 한번 더 > "), "비밀번호가 다릅니다.")
    save(root, profile, password)
    print("Windows 사용자 전용 설정을 저장했습니다. 실전 승인이나 증권사 접속은 없습니다.")


def live_config(profile, root, today):
    """Start from the reviewed reference. No caller-supplied config, path or domain."""
    credentials = check(profile, today)
    raw = deepcopy(DEFAULTS)
    raw["watchlist"] = list(profile["codes"])
    cfg = AppConfig("virtual", raw, root)
    enforce_domestic_runtime(cfg)
    raw["MODE"] = cfg.mode = "real"
    cfg.risk["session_entry_ceiling_krw"] = LIMIT_KRW
    policy = cfg.risk["capital_protection"]
    policy["max_entries_per_day"] = 1
    for key, value in profile["rates"].items():
        policy[key] = max(value, policy[key])
    cfg.risk["fee_buffer_pct"] = policy["buy_fee_pct"] + policy["slippage_each_side_pct"]
    policy["cost_basis"] = "owner_reviewed_rates_with_conservative_floors"
    # Verification is session-specific. A file digest proves no issuer identity.
    policy["broker_rates_verified"] = False
    validate_config(raw)
    return cfg, credentials
