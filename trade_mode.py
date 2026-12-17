"""Local KRX mode selector. No automatic startup or persistent live authorization."""
from __future__ import annotations

import argparse
from datetime import time
from getpass import getpass
import hashlib
import json
import math
import os
from pathlib import Path
import secrets
import sys

from config import now_kst, KST
from desktop_profile import (Blocked, LIMIT_KRW, RATES, VAULT, check, digest, home,
                             live_config, load, prepare, require)
from kis_api import PATHS, build_client
import main as runner

ROOT = Path(__file__).resolve().parent


def package_id(root):
    manifest_path = root / "manifest.json"
    require(manifest_path.is_file(), "압축을 푼 전환 패키지에서 실행하세요.")
    raw = manifest_path.read_bytes()
    manifest = json.loads(raw)
    files = manifest["files"]
    require(manifest["live_approved"] is False
            and {"trade_mode.py", "desktop_profile.py", "kis_api.py", "main.py",
                 "CANDIDATE-NOT-APPROVED.txt"} <= set(files)
            and {p.name for p in root.glob("*.py")} == {p for p in files if p.endswith(".py")}
            and all(Path(name).name == name and not (root/name).is_symlink()
                    and digest(root/name) == expected for name,expected in files.items()),
            "실행 묶음 누락 또는 변경. 검토한 패키지를 다시 확인하세요.")
    return hashlib.sha256(raw).hexdigest()


def pause_marker(root, today):
    return root / ("no-entry-" + today.isoformat())


def pause(root, today):
    root.mkdir(parents=True, exist_ok=True)
    pause_marker(root, today).touch(exist_ok=True)
    print("이 PC의 오늘 실전 신규 매수를 차단했습니다. 기존 주문은 자동으로 취소되지 않습니다.")
    print("실행 중인 창은 청산과 대사를 위해 유지하세요. 모의 실행·보호정지는 변경되지 않습니다.")


def check_window(now, today, root):
    require(now.date() == today and time(9) <= now.time() < time(15),
            "정상 거래일의 09:00~15:00 KST에만 실전을 시작할 수 있습니다.")
    require(not pause_marker(root, today).exists(), "오늘 신규 진입이 차단됐습니다.")
    import exchange_calendars as xc
    cal = xc.get_calendar("XKRX")
    session = today.isoformat()
    require(cal.is_session(session)
            and cal.session_open(session).tz_convert(KST).time() == time(9)
            and cal.session_close(session).tz_convert(KST).time() == time(15, 30),
            "휴장일 또는 특별 운영일입니다.")


class Gate:
    """Additional transport veto. Never grants permission on its own."""
    def __init__(self, root, today, cfg, credentials):
        self.root, self.today, self.cfg = root, today, cfg
        self.account = (credentials.account_no, credentials.account_prdt_cd)
        self.active = False
        self.attempted = False
        self.symbol = None

    def entry_open(self):
        now = now_kst()
        return (self.active and not self.attempted and now.date() == self.today
                and time(9) <= now.time() < time(15)
                and not pause_marker(self.root, self.today).exists()
                and self.cfg.risk["capital_protection"]["broker_rates_verified"] is True)

    def __call__(self, method, path, tr, body):
        now = now_kst()
        if (not self.active or now.date() != self.today or method != "POST"
                or not time(9) <= now.time() < time(15, 20)
                or (ROOT / ".trading-disabled").exists()
                or (self.root / ".trading-disabled").exists()
                or (self.root / "domestic-stop.request").exists()
                or not isinstance(body, dict) or body.get("EXCG_ID_DVSN_CD") != "KRX"
                or (body.get("CANO"), body.get("ACNT_PRDT_CD")) != self.account):
            return False
        if path == PATHS["cancel"]:
            return self.attempted and tr == "TTTC0013U" and body.get("RVSE_CNCL_DVSN_CD") == "02"
        if path != PATHS["order"] or body.get("PDNO") not in self.cfg.watchlist:
            return False
        if tr == "TTTC0011U":
            return self.attempted and body["PDNO"] == self.symbol and body.get("SLL_TYPE") == "01"
        if not self.entry_open() or tr != "TTTC0012U" or body.get("ORD_DVSN") != "00":
            return False
        try:
            qty, price = int(body["ORD_QTY"]), int(body["ORD_UNPR"])
        except (KeyError, TypeError, ValueError):
            return False
        if not (qty > 0 and price > 0 and
                qty * price * (1 + self.cfg.risk["fee_buffer_pct"]/100) <= LIMIT_KRW):
            return False
        # Even a timeout consumes the only attempt. Never resend an uncertain buy.
        self.attempted = True
        self.symbol = body["PDNO"]
        return True


def clean_broker(client, today):
    balance = client.get_balance()
    orders = client.get_today_orders(today.strftime("%Y%m%d"))
    require(balance["holdings"] == [] and orders == []
            and all(math.isfinite(balance[k]) and balance[k] > 0 for k in ("cash","total_equity")),
            "전용 계좌의 보유·당일 주문 또는 잔고를 확인하세요. 자동 재시작하지 않습니다.")


def clean_ledger(bot, day):
    bot._require_reconciliation_state()
    require(not bot.db.open_orders() and not bot.db.all_positions()
            and not bot.db.daily_order_count(day)
            and bot.risk.capital and not bot.db.get_meta(bot.risk.capital.HALT)
            and not bot.risk.is_kill_switch(day) and bot.dart is not None and bot.market_news is not None
            and bot.feed is not None, "실전 원장·보호정지·감시 조건 미충족. 자동 해제하지 않습니다.")


def confirm(prompt, expected):
    require(input(prompt + " > ") == expected, "확인을 취소했습니다.")


def launch(action, root, today, version):
    profile = load(root, getpass("실전 설정 파일 비밀번호 > "))
    cfg, credentials = live_config(profile, root, today)
    tail = credentials.account_no[-2:]
    print(f"국내 실전 전용 계좌 끝 **{tail} / 패키지 {version[:12]}")
    print("감시 종목", " ".join(cfg.watchlist))
    print("사용자 확인 요율(%) 매수·매도·세금", *(profile["rates"][k] for k in RATES))
    print("계산 하한 포함(%)", *(cfg.risk["capital_protection"][k] for k in RATES))
    print("국내 정규장만, 지정가 매수 1회·비용 여유 포함 최대 5만원. 청산 시 시장가 가능.")
    print("손실·낙폭 목표 각각 0.5%는 보장되지 않습니다. 수익성·실거래 체결 미검증.")
    if action == "live":
        check_window(now_kst(), today, root)
    confirm("실전 계좌 조회만 먼저 허용하려면 READ 입력", "READ")
    gate = Gate(root, today, cfg, credentials)
    client = build_client(cfg, credentials)
    client.memory_tokens = True
    client.session.trust_env = False
    client.session_guard = gate
    clean_broker(client, today)
    print("전용 계좌 잔고·당일 주문 조회 통과. 아직 주문 권한이 없습니다.")
    if action == "check":
        return
    require(action == "live", "실행 모드 오류")
    check_window(now_kst(), today, root)
    challenge = f"LIVE {today:%Y%m%d} {tail} {secrets.token_hex(3)}"
    print("오늘 장 운영시간, 전용 계좌, 요율 원본, 감시 종목·한도, 다른 실행 중지를 직접 확인하세요.")
    print("보유·미체결 발생 후 이상 시 한국투자 앱에서 직접 대사해야 합니다. PC를 끄면 감시가 중단됩니다.")
    opened = now_kst()
    confirm("위 내용을 확인하고 오늘 실제 자동 매수·매도를 승인할 때만 입력 " + challenge, challenge)
    require(0 <= (now_kst() - opened).total_seconds() <= 120, "승인 입력 시간 초과")
    require(package_id(ROOT) == version, "패키지가 변경됐습니다.")
    check(profile, today)
    check_window(now_kst(), today, root)
    clean_broker(client, today)
    require(0 <= (now_kst() - opened).total_seconds() <= 120, "승인 유효 시간 초과")
    # Only the human who verified this dedicated account's schedule can attest
    # to it here. Never used to certify per-order costs or research results.
    cfg.risk["capital_protection"]["broker_rates_verified"] = True
    identity = runner.account_fingerprint("real", credentials.account_no, credentials.account_prdt_cd)
    binding = root / "ledger.binding"
    if binding.exists():
        require(binding.read_text(encoding="ascii") == identity and cfg.path("db_file").is_file()
                and cfg.path("db_file").stat().st_size > 0, "실전 원장이 없거나 계좌가 다릅니다.")
    bot = runner._assemble_bot(cfg, credentials, session_client=client)
    try:
        if not binding.exists():
            with binding.open("x", encoding="ascii") as f:
                f.write(identity)
        day = today.strftime("%Y%m%d")
        clean_ledger(bot, day)
        check_window(now_kst(), today, root)
        require(bot.risk.is_market_open(now_kst()) and now_kst().date() == today,
                "주문 가능 시간이 아닙니다.")
        bot.db.set_meta("live_session:" + day, json.dumps({
            "package_sha256": version, "time": now_kst().isoformat(), "entry_krw": LIMIT_KRW,
            "cost_basis": "owner_review", "source_sha256": profile["sha256"],
            "rates": profile["rates"], "per_order_verified": False,
        }))
        print("당일 실전 자동매매 시작. 신규 매수 차단은 별도 창에서 paper 선택.")
        runner.keep_system_awake(True)
        require(0 <= (now_kst() - opened).total_seconds() <= 120, "승인 유효 시간 초과")
        gate.active = True
        bot.run_forever(exit_at=time(15, 50))
    finally:
        gate.active = False
        runner.keep_system_awake(False)
        try:
            if bot.db.open_orders() or bot.db.all_positions():
                print("경고! 미처리 주문 또는 보유가 남았습니다.")
            print("실전 승인 만료. 한국투자 앱에서 보유·미체결·체결 내역을 확인하세요.")
        finally:
            bot.notifier.close()
            bot.db.close()


def command(action):
    root, today = home(), now_kst().date()
    if action == "menu":
        print("국내주식 실행 모드  |  기본값은 상태 확인입니다.")
        print("1  상태 확인 (오프라인)    2  실전 전용 설정 저장 (오프라인)")
        print("3  실전 잔고·주문 조회     4  오늘 실전 자동매매 승인 절차")
        print("5  오늘 실전 신규 매수 중지 (기존 모의 운영 유지)")
        choice = input("선택 [1] > ").strip()
        action = {"2":"prepare", "3":"check", "4":"live", "5":"paper"}.get(choice,"status")
    if action == "status":
        print("모의 운영 설정 유지. 이 명령으로 실전이 시작되지 않습니다.")
        print("실전 전용 설정 파일", "있음 (미검증)" if (root / VAULT).is_file() else "미등록")
        print("오늘 신규 매수 차단 요청", "있음" if pause_marker(root, today).exists() else "없음")
        print("현재 실행 여부와 잔고는 별도 확인이 필요합니다.")
        return
    if action == "paper":
        pause(root, today)
        return
    require(action in ("prepare", "check", "live") and sys.stdin.isatty() and sys.stdout.isatty()
            and not any(os.getenv(k) for k in ("CI", "GITHUB_ACTIONS", "GITHUB_RUN_ID")),
            "로컬 대화형 터미널에서만 가능합니다.")
    require(not any((d / flag).exists() for d in (ROOT,root)
                    for flag in (".trading-disabled","domestic-stop.request")),
            "이 설치에는 실행 중지 요청이 있습니다.")
    version = package_id(ROOT)
    lock = runner.InstanceLock()
    require(lock.acquire(root/"desktop.lock"), "다른 실전 실행 또는 설정 작업이 진행 중입니다.")
    try:
        if action == "prepare":
            prepare(root, today)
        else:
            launch(action, root, today, version)
    finally:
        lock.release()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", nargs="?", default="status",
                        choices=["menu","status","prepare","check","live","paper"])
    try:
        command(parser.parse_args().action)
        return 0
    except Blocked as exc:
        print("중단 —", exc)
    except (KeyboardInterrupt, EOFError):
        print("사용자 취소. 주문·잔고는 앱에서 확인하세요.")
    except Exception as exc:
        print("실행 중단 —", type(exc).__name__, "설정·연결·실전 원장을 확인하세요. 자동 재시작하지 않습니다.")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
