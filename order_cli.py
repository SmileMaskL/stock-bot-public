"""NXT·미국 주식 수동 주문 도구 (자동매매 봇과 별개로 한 건씩 실행).

기본은 '미리보기'다. 실제로 보내려면 --send 를 붙인다.

  python order_cli.py sessions                              현재 세션 / 허용 설정 보기
  python order_cli.py us quote AAPL                         미국 현재가
  python order_cli.py us buy AAPL 1 --limit 190.50          미리보기 (전송 안 함)
  python order_cli.py us buy AAPL 1 --limit 190.50 --send   실제 전송
  python order_cli.py us balance | us open                  미국 보유 / 미체결
  python order_cli.py us cancel AAPL 0030135009 1 --send    미체결 취소
  python order_cli.py nxt quote 005930                      NXT 현재가
  python order_cli.py nxt buy 005930 1 --limit 70000 --send NXT 지정가 주문 (실전 전용)
  python order_cli.py nxt cancel 91252 0000117057 --send    NXT 주문 취소

사용하려면 config.yaml 의 us.enabled / nxt.enabled 를 true 로 켜야 한다.
"""
from __future__ import annotations

import argparse
import sys
from datetime import date
from typing import Any

from config import AppConfig, ConfigError, confirm_real_mode, load_config, load_secrets, now_kst
from ext_orders import OrderPlan, OrderRejected, audit, execute, plan_nxt_order, plan_us_order
from kis_api import KISAPIError, KISClient, OrderBlockedError, OrderUncertainError, build_client
from market_sessions import ET, kr_session, us_reference_session, us_trading_day


def kr_trading_day_checker(cfg: AppConfig):
    from risk_manager import _kr_holidays
    extra = {str(d) for d in (cfg.market.get("extra_holidays") or [])}

    def check(d: date) -> bool:
        return d.weekday() < 5 and d not in _kr_holidays(d.year) and d.isoformat() not in extra
    return check


def cmd_sessions(cfg: AppConfig) -> int:
    now = now_kst()
    us_sess, us_day = us_reference_session(now)
    day = {True: "거래일", False: "휴장", None: "달력 미확인"}[us_trading_day(us_day)]
    kr_open = kr_trading_day_checker(cfg)(now.date())
    print(f"현재 {now:%Y-%m-%d %H:%M:%S} KST / {now.astimezone(ET):%Y-%m-%d %H:%M %Z}  (MODE={cfg.mode})")
    print(f"  미국: 세션={us_sess}, 거래일={us_day} ({day})")
    print(f"        us.enabled={cfg.us['enabled']}, 허용 세션={cfg.us['sessions']}, 1회 한도={cfg.us['max_order_usd']} USD")
    print(f"  국내: 세션={kr_session(now) if kr_open else 'closed(휴장일)'}")
    print(f"        nxt.enabled={cfg.nxt['enabled']}, 경로={cfg.nxt['route']}, 허용 세션={cfg.nxt['sessions']}, "
          f"1회 한도={cfg.nxt['max_order_krw']:,.0f}원")
    print("  ※ 통상 시간표 기준입니다. 임시 휴장·조기 폐장·증권사 지원 여부는 주문 응답으로 최종 확인됩니다.")
    return 0


def _quote(fetch, send: bool) -> float | None:
    try:
        return float(fetch()["price"])
    except (KISAPIError, ValueError) as exc:
        if send:
            raise OrderRejected(f"현재가 조회 실패 → 주문 중단: {exc}") from exc
        print(f"  (현재가 조회 실패: {exc})")
        return None


def _submit(cfg: AppConfig, client: KISClient, plan: OrderPlan, send: bool) -> int:
    print(plan.describe())
    for w in plan.warnings:
        print(f"  [주의] {w}")
    log_dir = cfg.path("log_dir")
    if not send:
        print("미리보기입니다. 실제로 보내려면 같은 명령에 --send 를 붙이세요.")
        return 0
    if not confirm_real_mode(cfg):
        audit(log_dir, now_kst(), "aborted", plan, reason="real-mode confirmation declined")
        return 1
    try:
        res = execute(plan, client, now_kst)
    except OrderBlockedError as exc:
        audit(log_dir, now_kst(), "blocked", plan, error=str(exc))
        print(f"전송하지 않음(세션 변경): {exc}")
        return 1
    except OrderUncertainError as exc:
        audit(log_dir, now_kst(), "uncertain", plan, error=str(exc))
        print(f"[주의] 접수 여부 불확실: {exc}\n  → 같은 주문을 다시 보내지 말고, 미체결/체결 내역을 먼저 확인하세요.")
        return 2
    except (KISAPIError, ValueError) as exc:
        audit(log_dir, now_kst(), "rejected", plan, error=str(exc))
        print(f"주문 거절: {exc}")
        return 1
    audit(log_dir, now_kst(), "accepted", plan, odno=res["odno"], org_no=res.get("org_no", ""))
    print(f"주문 접수: 주문번호 {res['odno']} (조직번호 {res.get('org_no', '')}) {res.get('message', '')}")
    print("접수는 체결이 아닙니다. 미체결 여부를 확인하세요.")
    return 0


def cmd_us(cfg: AppConfig, client: KISClient, a: argparse.Namespace) -> int:
    daytime = us_reference_session(now_kst())[0] == "overnight"
    if a.action == "quote":
        q = client.get_us_price(a.symbol, a.exchange, daytime=daytime)
        print(f"{q['symbol']} ({q['exchange']}{', 주간시세' if daytime else ''}): {q['price']:,.4f} USD "
              f"(전일종가 {q['prev_close']:,.4f}, 거래량 {q['volume']:,}) ※ 지연 시세일 수 있음")
        return 0
    if a.action == "balance":
        rows = client.get_us_balance(a.exchange)
        for h in rows:
            print(f"{h['symbol']:<8} {h['qty']:>6}주 (주문가능 {h['ord_psbl_qty']}) 평단 {h['avg_price']:,.4f} "
                  f"현재 {h['current_price']:,.4f} 손익 {h['eval_pnl']:,.2f} USD ({h['eval_pnl_pct']:+.2f}%)")
        print(f"보유 {len(rows)}종목")
        return 0
    if a.action == "open":
        rows = client.get_us_open_orders(a.exchange)
        for o in rows:
            print(f"{o['odno']} {o['side']} {o['symbol']} {o['ord_qty']}주 @{o['price']:,.4f} "
                  f"(체결 {o['filled_qty']}, 미체결 {o['remaining_qty']}) {o['exchange']} {o['order_time']}")
        print(f"미체결 {len(rows)}건")
        return 0
    if a.action == "cancel":
        if not cfg.us["enabled"]:
            raise OrderRejected("미국 주식 주문이 꺼져 있습니다(us.enabled).")
        print(f"[US] 취소 {a.symbol} 주문번호 {a.odno} {a.qty}주 ({a.exchange}{', 주간' if a.daytime else ''})")
        if not a.send:
            print("미리보기입니다. 실제로 보내려면 --send 를 붙이세요.")
            return 0
        if not confirm_real_mode(cfg):
            return 1
        res = client.cancel_us_order(a.symbol, a.odno, a.qty, a.exchange, daytime=a.daytime)
        audit(cfg.path("log_dir"), now_kst(), "cancel", None, market="US", symbol=a.symbol, odno=a.odno, qty=a.qty)
        print(f"취소 접수: {res['message']}")
        return 0
    quote = _quote(lambda: client.get_us_price(a.symbol, a.exchange, daytime=daytime), a.send)
    plan = plan_us_order(cfg, now_kst(), a.symbol, a.action, a.qty, a.limit, a.exchange, quote, require_quote=a.send)
    return _submit(cfg, client, plan, a.send)


def cmd_nxt(cfg: AppConfig, client: KISClient, a: argparse.Namespace) -> int:
    if a.action == "quote":
        q = client.get_current_price(a.code, market="NX")
        print(f"{q['code']} (NXT): {q['price']:,.0f}원 (시가 {q['open']:,.0f}, 고가 {q['high']:,.0f}, "
              f"저가 {q['low']:,.0f}, 거래량 {q['volume']:,})")
        return 0
    route = (a.route or cfg.nxt["route"]).upper()
    if a.action == "cancel":
        if not cfg.nxt["enabled"]:
            raise OrderRejected("NXT 주문이 꺼져 있습니다(nxt.enabled).")
        print(f"[NXT] 취소 주문번호 {a.odno} (조직번호 {a.org_no}, 경로 {route}, 전량)")
        if not a.send:
            print("미리보기입니다. 실제로 보내려면 --send 를 붙이세요.")
            return 0
        if not confirm_real_mode(cfg):
            return 1
        res = client.cancel_order(a.org_no, a.odno, exchange=route)
        audit(cfg.path("log_dir"), now_kst(), "cancel", None, market="NXT", odno=a.odno, route=route)
        print(f"취소 접수: {res['message']}")
        return 0
    quote = _quote(lambda: client.get_current_price(a.code, market="NX"), a.send)
    plan = plan_nxt_order(cfg, now_kst(), a.code, a.action, a.qty, a.limit, route, quote,
                          is_trading_day=kr_trading_day_checker(cfg), require_quote=a.send)
    return _submit(cfg, client, plan, a.send)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="NXT·미국 주식 수동 주문 도구 (기본: 미리보기, --send 로 실제 전송)")
    ap.add_argument("--config", default=None, help="config.yaml 경로")
    sub = ap.add_subparsers(dest="market", required=True)
    sub.add_parser("sessions", help="현재 세션과 허용 설정 보기")

    us = sub.add_parser("us", help="미국 주식").add_subparsers(dest="action", required=True)
    for name in ("buy", "sell"):
        p = us.add_parser(name)
        p.add_argument("symbol")
        p.add_argument("qty", type=int)
        p.add_argument("--limit", type=float, required=True, help="지정가(USD)")
        p.add_argument("--exchange", default="NASD", help="NASD / NYSE / AMEX")
        p.add_argument("--send", action="store_true", help="실제 전송")
    p = us.add_parser("quote")
    p.add_argument("symbol")
    p.add_argument("--exchange", default="NASD")
    for name in ("balance", "open"):
        us.add_parser(name).add_argument("--exchange", default="NASD")
    p = us.add_parser("cancel")
    p.add_argument("symbol")
    p.add_argument("odno")
    p.add_argument("qty", type=int)
    p.add_argument("--exchange", default="NASD")
    p.add_argument("--daytime", action="store_true", help="야간(주간거래) 세션에 낸 주문 취소")
    p.add_argument("--send", action="store_true")

    nx = sub.add_parser("nxt", help="국내 NXT(대체거래소)").add_subparsers(dest="action", required=True)
    for name in ("buy", "sell"):
        p = nx.add_parser(name)
        p.add_argument("code")
        p.add_argument("qty", type=int)
        p.add_argument("--limit", type=float, required=True, help="지정가(원)")
        p.add_argument("--route", default=None, help="NXT / SOR (기본: nxt.route)")
        p.add_argument("--send", action="store_true", help="실제 전송")
    nx.add_parser("quote").add_argument("code")
    p = nx.add_parser("cancel")
    p.add_argument("org_no")
    p.add_argument("odno")
    p.add_argument("--route", default=None)
    p.add_argument("--send", action="store_true")
    return ap


def main(argv: list[str] | None = None, client: Any = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        cfg = load_config(args.config)
        if args.market == "sessions":
            return cmd_sessions(cfg)
        if client is None:
            client = build_client(cfg, load_secrets())
        return cmd_us(cfg, client, args) if args.market == "us" else cmd_nxt(cfg, client, args)
    except ConfigError as exc:
        print(f"[설정 오류] {exc}")
        return 2
    except OrderRejected as exc:
        print(f"[주문 불가] {exc}")
        return 1
    except (KISAPIError, ValueError) as exc:
        print(f"[오류] {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
