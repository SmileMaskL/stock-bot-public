"""NXT·미국 주식 수동 주문(kis_api 확장 / ext_orders / order_cli / 설정) 테스트. 실제 서버 호출 없음."""
from __future__ import annotations

import json
from copy import deepcopy
from datetime import date, datetime
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import order_cli
from config import DEFAULTS, AppConfig, ConfigError, validate_config
from ext_orders import OrderRejected, audit, execute, plan_nxt_order, plan_us_order
from kis_api import (InvalidOrderError, KISAPIError, KISClient, OrderBlockedError, OrderUncertainError,
                     UnsupportedInModeError, get_tr_id, krx_tick)
from market_sessions import KST, kr_session, us_trading_day

ROOT = Path(__file__).resolve().parents[1]


class Resp:
    def __init__(self, data: dict, status: int = 200, headers: dict | None = None) -> None:
        self.status_code, self._data, self.headers, self.text = status, data, headers or {}, json.dumps(data)

    def json(self) -> dict:
        return self._data


def make_client(tmp_path: Path, mode: str = "real") -> KISClient:
    url = "https://openapivts.koreainvestment.com:29443" if mode == "virtual" else "https://openapi.koreainvestment.com:9443"
    c = KISClient(mode=mode, base_url=url, app_key="K", app_secret="S", account_no="12345678", throttle_sec=0,
                  token_cache_path=tmp_path / "t.json", session=MagicMock(), sleeper=lambda s: None)
    c._token, c._token_expires = "TOK", datetime(2099, 1, 1, tzinfo=KST)
    return c


def ok(output) -> Resp:
    return Resp({"rt_cd": "0", "msg_cd": "OK", "msg1": "정상", "output": output})


def make_cfg(mode: str = "real", **over) -> AppConfig:
    raw = deepcopy(DEFAULTS)
    raw["MODE"] = mode
    for sec, vals in over.items():
        raw[sec].update(vals)
    validate_config(raw)
    return AppConfig(mode=mode, raw=raw)


def kst(s: str) -> datetime:
    return datetime.fromisoformat(s).replace(tzinfo=KST)


# ---------------------------------------------------------------- kis_api: 국내 거래소 지정
def test_krx_order_body_unchanged(tmp_path):
    c = make_client(tmp_path, "virtual")
    c.session.post.return_value = ok({"ODNO": "1", "KRX_FWDG_ORD_ORGNO": "9", "ORD_TMD": "100000"})
    c.place_order("005930", "BUY", 1)
    _, kw = c.session.post.call_args
    assert kw["headers"]["tr_id"] == "VTTC0802U"
    assert set(kw["json"]) == {"CANO", "ACNT_PRDT_CD", "PDNO", "ORD_DVSN", "ORD_QTY", "ORD_UNPR"}


@pytest.mark.parametrize("side,tr,sll", [("BUY", "TTTC0012U", ""), ("SELL", "TTTC0011U", "01")])
def test_nxt_order_uses_exchange_tr(tmp_path, side, tr, sll):
    c = make_client(tmp_path)
    c.session.post.return_value = ok({"ODNO": "77", "KRX_FWDG_ORD_ORGNO": "91252"})
    res = c.place_order("005930", side, 3, 70000, "LIMIT", exchange="NXT")
    args, kw = c.session.post.call_args
    assert args[0].endswith("/uapi/domestic-stock/v1/trading/order-cash")
    assert kw["headers"]["tr_id"] == tr
    assert kw["json"]["EXCG_ID_DVSN_CD"] == "NXT" and kw["json"]["SLL_TYPE"] == sll
    assert kw["json"]["ORD_DVSN"] == "00" and kw["json"]["ORD_UNPR"] == "70000" and res["odno"] == "77"


def test_nxt_rejected_in_virtual_without_sending(tmp_path):
    c = make_client(tmp_path, "virtual")
    with pytest.raises(UnsupportedInModeError):
        c.place_order("005930", "BUY", 1, 70000, "LIMIT", exchange="NXT")
    with pytest.raises(UnsupportedInModeError):
        c.cancel_order("9", "1", exchange="SOR")
    with pytest.raises(InvalidOrderError):
        c.place_order("005930", "BUY", 1, exchange="NYSE")
    c.session.post.assert_not_called()


def test_cancel_exchange_and_price_market(tmp_path):
    c = make_client(tmp_path)
    c.session.post.return_value = ok({"ODNO": "78"})
    c.cancel_order("91252", "77", exchange="NXT")
    _, kw = c.session.post.call_args
    assert kw["headers"]["tr_id"] == "TTTC0013U" and kw["json"]["EXCG_ID_DVSN_CD"] == "NXT"
    assert kw["json"]["QTY_ALL_ORD_YN"] == "Y"
    c.cancel_order("91252", "77")
    _, kw = c.session.post.call_args
    assert kw["headers"]["tr_id"] == "TTTC0013U" and kw["json"]["EXCG_ID_DVSN_CD"] == "KRX"
    c.session.get.return_value = ok({"stck_prpr": "70100"})
    assert c.get_current_price("005930", market="NX")["price"] == 70100
    assert c.session.get.call_args[1]["params"]["FID_COND_MRKT_DIV_CODE"] == "NX"
    with pytest.raises(InvalidOrderError):
        c.get_current_price("005930", market="XX")


def test_tr_ids_and_ticks():
    assert get_tr_id("us_sell", "virtual") == "VTTT1001U" and get_tr_id("us_buy", "real") == "TTTT1002U"
    with pytest.raises(UnsupportedInModeError):
        get_tr_id("us_day_buy", "virtual")
    with pytest.raises(ValueError):
        get_tr_id("nope", "real")
    assert [krx_tick(p) for p in (1999, 2000, 19990, 20000, 199900, 200000, 500000)] == [1, 5, 10, 50, 100, 500, 1000]


# ---------------------------------------------------------------- kis_api: 미국
def test_us_order_regular_and_daytime(tmp_path):
    c = make_client(tmp_path)
    c.session.post.return_value = ok({"ODNO": "0030135009", "KRX_FWDG_ORD_ORGNO": "01790", "ORD_TMD": "233000"})
    assert c.place_us_order("aapl", "SELL", 2, 190.5, "NASD")["odno"] == "0030135009"
    args, kw = c.session.post.call_args
    assert args[0].endswith("/uapi/overseas-stock/v1/trading/order") and kw["headers"]["tr_id"] == "TTTT1006U"
    assert kw["json"] == {"CANO": "12345678", "ACNT_PRDT_CD": "01", "OVRS_EXCG_CD": "NASD", "PDNO": "AAPL",
                          "ORD_QTY": "2", "OVRS_ORD_UNPR": "190.50", "CTAC_TLNO": "", "MGCO_APTM_ODNO": "",
                          "ORD_SVR_DVSN_CD": "0", "ORD_DVSN": "00", "SLL_TYPE": "00"}
    c.place_us_order("AAPL", "BUY", 1, 190.5, "NASD", daytime=True)
    args, kw = c.session.post.call_args
    assert args[0].endswith("/trading/daytime-order") and kw["headers"]["tr_id"] == "TTTS6036U"
    assert "SLL_TYPE" not in kw["json"]


def test_us_order_validation_and_virtual(tmp_path):
    c = make_client(tmp_path, "virtual")
    c.session.post.return_value = ok({"ODNO": "5"})
    c.place_us_order("MSFT", "BUY", 1, 400, "NASD")
    assert c.session.post.call_args[1]["headers"]["tr_id"] == "VTTT1002U"
    c.session.post.reset_mock()
    with pytest.raises(UnsupportedInModeError):
        c.place_us_order("MSFT", "BUY", 1, 400, "NASD", daytime=True)
    for bad in [("MSFT", "BUY", 0, 400.0, "NASD"), ("MSFT", "BUY", 1, 0, "NASD"), ("MSFT", "BUY", 1, 400.123, "NASD"),
                ("ms ft", "BUY", 1, 400.0, "NASD"), ("MSFT", "HOLD", 1, 400.0, "NASD"), ("MSFT", "BUY", 1, 400.0, "KRX"),
                ("MSFT", "BUY", 1.5, 400.0, "NASD"), ("MSFT", "BUY", 1, float("nan"), "NASD")]:
        with pytest.raises(InvalidOrderError):
            c.place_us_order(*bad)
    c.session.post.assert_not_called()


def test_us_order_uncertain_cases(tmp_path):
    import requests
    c = make_client(tmp_path)
    c.session.post.return_value = ok({})
    with pytest.raises(OrderUncertainError):
        c.place_us_order("AAPL", "BUY", 1, 190.5)
    c.session.post.side_effect = requests.ReadTimeout("x")
    with pytest.raises(OrderUncertainError):
        c.place_us_order("AAPL", "BUY", 1, 190.5)
    assert c.session.post.call_count == 2   # 응답 유실 시 재전송 없음


def test_us_price_balance_open_cancel(tmp_path):
    c = make_client(tmp_path)
    c.session.get.return_value = ok({"last": "190.1200", "base": "188.00", "tvol": "1000", "ordy": "매도불가"})
    q = c.get_us_price("AAPL", "NYSE", daytime=True)
    assert q["price"] == 190.12 and c.session.get.call_args[1]["params"] == {"AUTH": "", "EXCD": "BAY", "SYMB": "AAPL"}
    c.session.get.return_value = ok({"last": ""})
    with pytest.raises(KISAPIError):
        c.get_us_price("ZZZZ")
    page1 = Resp({"rt_cd": "0", "output1": [{"ovrs_pdno": "AAPL", "ovrs_cblc_qty": "3", "ord_psbl_qty": "3",
                                             "pchs_avg_pric": "180.5", "now_pric2": "190"}],
                  "ctx_area_fk200": "F", "ctx_area_nk200": "N"}, headers={"tr_cont": "M"})
    page2 = Resp({"rt_cd": "0", "output1": [{"ovrs_pdno": "TSLA", "ovrs_cblc_qty": "0"},
                                            {"ovrs_pdno": "MSFT", "ovrs_cblc_qty": "1"}]})
    c.session.get.side_effect = [page1, page2]
    assert [h["symbol"] for h in c.get_us_balance()] == ["AAPL", "MSFT"]
    assert c.session.get.call_args[1]["params"]["CTX_AREA_NK200"] == "N"
    c.session.get.side_effect = [Resp({"rt_cd": "0", "output": [{"odno": "11", "pdno": "AAPL", "sll_buy_dvsn_cd": "02",
                                                                 "ft_ord_qty": "2", "nccs_qty": "2"}]})]
    o = c.get_us_open_orders()[0]
    assert (o["odno"], o["side"], o["remaining_qty"]) == ("11", "BUY", 2)
    c.session.get.side_effect = [Resp({"rt_cd": "0"})]
    with pytest.raises(KISAPIError):
        c.get_us_balance()
    c.session.post.return_value = ok({"ODNO": "12"})
    c.cancel_us_order("AAPL", "11", 2)
    _, kw = c.session.post.call_args
    assert kw["headers"]["tr_id"] == "TTTT1004U" and kw["json"]["RVSE_CNCL_DVSN_CD"] == "02"
    assert kw["json"]["ORGN_ODNO"] == "11" and kw["json"]["OVRS_ORD_UNPR"] == "0"
    with pytest.raises(UnsupportedInModeError):
        make_client(tmp_path, "virtual").get_us_open_orders()


# ---------------------------------------------------------------- 세션
@pytest.mark.parametrize("stamp,expected", [
    ("2026-12-07T07:59:59", "closed"), ("2026-12-07T08:00:00", "nxt_pre"), ("2026-12-07T08:50:00", "closed"),
    ("2026-12-07T09:00:00", "regular"), ("2026-12-07T15:20:00", "krx_close_auction"),
    ("2026-12-07T15:30:00", "closed"), ("2026-12-07T15:40:00", "nxt_after"), ("2026-12-07T19:59:59", "nxt_after"),
    ("2026-12-07T20:00:00", "closed"), ("2026-12-12T10:00:00", "closed"),
])
def test_kr_session(stamp, expected):
    assert kr_session(kst(stamp)) == expected


def test_us_trading_day():
    assert us_trading_day(date(2026, 12, 25)) is False and us_trading_day(date(2026, 12, 12)) is False
    assert us_trading_day(date(2026, 12, 8)) is True
    with pytest.raises(ValueError):
        kr_session(datetime(2026, 12, 7, 9))


# ---------------------------------------------------------------- 설정
def test_defaults_disabled_and_real_only_nxt():
    cfg = make_cfg("virtual")
    assert cfg.us["enabled"] is False and cfg.nxt["enabled"] is False
    with pytest.raises(ConfigError):
        make_cfg("virtual", nxt={"enabled": True})
    assert make_cfg("real", nxt={"enabled": True}).nxt["enabled"] is True


@pytest.mark.parametrize("sec,vals", [
    ("us", {"sessions": ["lunch"]}), ("us", {"sessions": []}), ("us", {"exchanges": ["KRX"]}),
    ("us", {"max_order_usd": 0}), ("us", {"symbols": ["aapl"]}), ("us", {"enabled": "yes"}),
    ("nxt", {"route": "KRX"}), ("nxt", {"sessions": "pre"}), ("nxt", {"price_band_pct": 0}),
    ("nxt", {"max_order_krw": "1000"}),
])
def test_bad_ext_config_rejected(sec, vals):
    with pytest.raises(ConfigError):
        make_cfg("real", **{sec: vals})


def test_shipped_config_keeps_ext_orders_off():
    from config import load_config
    cfg = load_config(ROOT / "config.yaml")
    assert cfg.us["enabled"] is False and cfg.nxt["enabled"] is False


# ---------------------------------------------------------------- 주문 계획(미국)
US_ON = {"enabled": True, "sessions": ["overnight", "pre_market", "regular", "after_market"]}
REG = kst("2026-12-08T00:30:00")     # 미국 동부 12/07 10:30 → regular
NIGHT = kst("2026-12-07T12:00:00")   # 미국 동부 12/06 22:00 → overnight (거래일 12/07)


def test_us_plan_ok_and_sessions():
    p = plan_us_order(make_cfg(us=US_ON), REG, "aapl", "buy", 2, 190.5, quote=191.0)
    assert (p.symbol, p.side, p.session, p.daytime, p.notional) == ("AAPL", "BUY", "regular", False, 381.0)
    n = plan_us_order(make_cfg(us=US_ON), NIGHT, "AAPL", "SELL", 1, 190.5, quote=190.0)
    assert n.session == "overnight" and n.daytime and n.warnings
    assert "AAPL" in p.describe() and "주간주문" in n.describe()


@pytest.mark.parametrize("cfg_over,now,kw,msg", [
    ({"enabled": False}, REG, {}, "꺼져"),
    ({"enabled": True}, NIGHT, {}, "허용되지"),                                   # 기본은 regular 만
    (US_ON, kst("2026-12-08T10:30:00"), {}, "세션이 아닙니다"),                    # 점검 시간
    (US_ON, kst("2026-12-12T23:40:00"), {}, "세션이 아닙니다"),                    # 주말
    (US_ON, kst("2026-12-26T00:30:00"), {}, "휴장일"),                            # 성탄절
    (US_ON, REG, {"qty": 10}, "한도"),
    (US_ON, REG, {"price": 250.0}, "벗어남"),
    (US_ON, REG, {"exchange": "KRX"}, "거래소"),
    (US_ON, REG, {"symbol": "a b"}, "심볼"),
    (US_ON, REG, {"side": "hold"}, "buy/sell"),
    (US_ON, REG, {"qty": 0}, "0주"),
    (US_ON, REG, {"price": 190.555}, "자릿수"),
    ({**US_ON, "symbols": ["MSFT"]}, REG, {}, "허용 목록"),
    ({**US_ON, "exchanges": ["NYSE"]}, REG, {}, "거래소"),
])
def test_us_plan_rejections(cfg_over, now, kw, msg):
    a = {"symbol": "AAPL", "side": "buy", "qty": 1, "price": 190.5, "exchange": "NASD", "quote": 190.0, **kw}
    with pytest.raises(OrderRejected, match=msg):
        plan_us_order(make_cfg(us=cfg_over), now, a["symbol"], a["side"], a["qty"], a["price"], a["exchange"], a["quote"])


def test_us_plan_quote_requirement_and_virtual_overnight():
    cfg = make_cfg(us=US_ON)
    assert plan_us_order(cfg, REG, "AAPL", "buy", 1, 190.5).warnings      # 미리보기는 경고만
    with pytest.raises(OrderRejected, match="현재가"):
        plan_us_order(cfg, REG, "AAPL", "buy", 1, 190.5, require_quote=True)
    with pytest.raises(OrderRejected, match="모의투자"):
        plan_us_order(make_cfg("virtual", us=US_ON), NIGHT, "AAPL", "buy", 1, 190.5, quote=190.0)
    with pytest.raises(OrderRejected, match="시간대"):
        plan_us_order(cfg, datetime(2026, 12, 8, 0, 30), "AAPL", "buy", 1, 190.5, quote=190.0)


# ---------------------------------------------------------------- 주문 계획(NXT)
NXT_ON = {"enabled": True}
AFTER = kst("2026-12-07T16:00:00")


def test_nxt_plan_ok():
    p = plan_nxt_order(make_cfg(nxt=NXT_ON), AFTER, "005930", "sell", 3, 70000, quote=70100,
                       is_trading_day=lambda d: True)
    assert (p.exchange, p.session, p.notional, p.currency) == ("NXT", "after", 210000, "KRW") and p.warnings
    m = plan_nxt_order(make_cfg(nxt=NXT_ON), kst("2026-12-07T10:00:00"), "005930", "buy", 1, 70000, "sor", 70000)
    assert (m.exchange, m.session) == ("SOR", "main")


@pytest.mark.parametrize("now,kw,msg", [
    (kst("2026-12-07T15:35:00"), {}, "가능 시간"),            # KRX 종가 처리 ~ NXT 애프터 사이
    (kst("2026-12-07T09:00:10"), {}, "가능 시간"),            # NXT 메인은 09:00:30 부터
    (kst("2026-12-07T20:00:00"), {}, "가능 시간"),
    (AFTER, {"route": "SOR"}, "SOR"),
    (AFTER, {"price": 70010}, "호가단위"),
    (AFTER, {"price": 0}, "지정가"),
    (AFTER, {"price": 70000.5}, "호가단위"),
    (AFTER, {"qty": 100}, "한도"),
    (AFTER, {"price": 80000}, "벗어남"),
    (AFTER, {"code": "AAPL"}, "6자리"),
    (AFTER, {"route": "KRX"}, "NXT 또는 SOR"),
    (AFTER, {"holiday": True}, "휴장일"),
])
def test_nxt_plan_rejections(now, kw, msg):
    a = {"code": "005930", "qty": 1, "price": 70000, "route": None, **kw}
    with pytest.raises(OrderRejected, match=msg):
        plan_nxt_order(make_cfg(nxt=NXT_ON), now, a["code"], "buy", a["qty"], a["price"], a["route"], 70000,
                       is_trading_day=lambda d: not kw.get("holiday"))


def test_nxt_plan_requires_enabled_real_and_allowed_session():
    with pytest.raises(OrderRejected, match="꺼져"):
        plan_nxt_order(make_cfg(), AFTER, "005930", "buy", 1, 70000, quote=70000)
    with pytest.raises(OrderRejected, match="허용되지"):
        plan_nxt_order(make_cfg(nxt={"enabled": True, "sessions": ["main"]}), AFTER, "005930", "buy", 1, 70000, quote=70000)
    cfg = make_cfg(nxt=NXT_ON)
    cfg.mode = "virtual"     # 설정 검증을 우회해도 계획 단계에서 한 번 더 막는다
    with pytest.raises(OrderRejected, match="모의투자"):
        plan_nxt_order(cfg, AFTER, "005930", "buy", 1, 70000, quote=70000)


# ---------------------------------------------------------------- 실행 / 감사 로그
def test_execute_routes_and_guards(tmp_path):
    c = make_client(tmp_path)
    c.session.post.return_value = ok({"ODNO": "1"})
    up = plan_us_order(make_cfg(us=US_ON), NIGHT, "AAPL", "buy", 1, 190.5, quote=190.0)
    execute(up, c, lambda: NIGHT)
    assert c.session.post.call_args[1]["headers"]["tr_id"] == "TTTS6036U"
    np_ = plan_nxt_order(make_cfg(nxt=NXT_ON), AFTER, "005930", "buy", 1, 70000, quote=70000)
    execute(np_, c, lambda: AFTER)
    assert c.session.post.call_args[1]["json"]["EXCG_ID_DVSN_CD"] == "NXT"
    c.session.post.reset_mock()
    with pytest.raises(OrderBlockedError):          # 전송 직전 세션이 바뀌면 보내지 않음
        execute(np_, c, lambda: kst("2026-12-07T20:00:01"))
    with pytest.raises(OrderBlockedError):
        execute(up, c, lambda: REG)
    c.session.post.assert_not_called()


def test_audit_writes_jsonl_without_account(tmp_path):
    p = plan_us_order(make_cfg(us=US_ON), REG, "AAPL", "buy", 1, 190.5, quote=190.0)
    audit(tmp_path / "logs", REG, "accepted", p, odno="9")
    rec = json.loads((tmp_path / "logs" / "manual_orders.jsonl").read_text(encoding="utf-8"))
    assert rec["action"] == "accepted" and rec["plan"]["symbol"] == "AAPL" and rec["odno"] == "9"
    assert "12345678" not in json.dumps(rec)
    audit(tmp_path / "logs" / "manual_orders.jsonl" / "x", REG, "noop")   # 기록 실패는 예외 없이 무시


# ---------------------------------------------------------------- CLI
def write_cfg(tmp_path: Path, body: str) -> str:
    p = tmp_path / "config.yaml"
    p.write_text(f'watchlist: ["005930"]\npaths: {{log_dir: "logs", db_file: "t.db", report_dir: "r"}}\n{body}',
                 encoding="utf-8")
    return str(p)


def test_cli_preview_never_sends_and_send_places_once(tmp_path, monkeypatch, capsys):
    cfg = write_cfg(tmp_path, 'us: {enabled: true}\n')
    monkeypatch.setattr(order_cli, "now_kst", lambda: REG)
    c = MagicMock()
    c.get_us_price.return_value = {"price": 190.0}
    c.place_us_order.return_value = {"odno": "42", "org_no": "1", "message": "ok"}
    assert order_cli.main(["--config", cfg, "us", "buy", "AAPL", "1", "--limit", "190.5"], client=c) == 0
    c.place_us_order.assert_not_called()
    assert "미리보기" in capsys.readouterr().out
    assert order_cli.main(["--config", cfg, "us", "buy", "AAPL", "1", "--limit", "190.5", "--send"], client=c) == 0
    assert c.place_us_order.call_count == 1 and "42" in capsys.readouterr().out
    log = (tmp_path / "logs" / "manual_orders.jsonl").read_text(encoding="utf-8")
    assert '"accepted"' in log and '"42"' in log


def test_cli_rejections_and_errors(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(order_cli, "now_kst", lambda: REG)
    c = MagicMock()
    c.get_us_price.return_value = {"price": 190.0}
    off = write_cfg(tmp_path, "")
    assert order_cli.main(["--config", off, "us", "buy", "AAPL", "1", "--limit", "190.5", "--send"], client=c) == 1
    assert order_cli.main(["--config", off, "nxt", "buy", "005930", "1", "--limit", "70000", "--send"], client=c) == 1
    assert order_cli.main(["--config", off, "us", "cancel", "AAPL", "11", "1", "--send"], client=c) == 1
    assert order_cli.main(["--config", off, "nxt", "cancel", "9", "11", "--send"], client=c) == 1
    on = write_cfg(tmp_path, 'us: {enabled: true}\n')
    c.get_us_price.side_effect = KISAPIError("X", "시세 오류")
    assert order_cli.main(["--config", on, "us", "buy", "AAPL", "1", "--limit", "190.5", "--send"], client=c) == 1
    assert order_cli.main(["--config", on, "us", "buy", "AAPL", "1", "--limit", "190.5"], client=c) == 0   # 미리보기는 계속
    c.get_us_price.side_effect = None
    c.place_us_order.side_effect = OrderUncertainError("UNCERTAIN", "응답 없음")
    assert order_cli.main(["--config", on, "us", "sell", "AAPL", "1", "--limit", "190.5", "--send"], client=c) == 2
    assert "다시 보내지" in capsys.readouterr().out
    c.place_us_order.side_effect = KISAPIError("APBK0000", "거절")
    assert order_cli.main(["--config", on, "us", "sell", "AAPL", "1", "--limit", "190.5", "--send"], client=c) == 1
    assert c.place_order.call_count == 0 and c.cancel_us_order.call_count == 0 and c.cancel_order.call_count == 0
    bad = write_cfg(tmp_path, 'nxt: {enabled: true}\n')     # 모의투자에서 NXT 켜기 → 설정 오류
    assert order_cli.main(["--config", bad, "sessions"]) == 2


def test_cli_sessions_and_queries(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(order_cli, "now_kst", lambda: REG)
    cfg = write_cfg(tmp_path, "")
    assert order_cli.main(["--config", cfg, "sessions"]) == 0
    assert "regular" in capsys.readouterr().out
    c = MagicMock()
    c.get_us_price.return_value = {"symbol": "AAPL", "exchange": "NASD", "price": 190.0, "prev_close": 188.0, "volume": 5}
    c.get_us_balance.return_value = [{"symbol": "AAPL", "qty": 1, "ord_psbl_qty": 1, "avg_price": 1.0,
                                      "current_price": 2.0, "eval_pnl": 1.0, "eval_pnl_pct": 100.0}]
    c.get_us_open_orders.return_value = []
    c.get_current_price.return_value = {"code": "005930", "price": 70000, "open": 1, "high": 2, "low": 1, "volume": 3}
    for argv in (["us", "quote", "AAPL"], ["us", "balance"], ["us", "open"], ["nxt", "quote", "005930"]):
        assert order_cli.main(["--config", cfg, *argv], client=c) == 0
    c.get_current_price.assert_called_with("005930", market="NX")
    assert "AAPL" in capsys.readouterr().out
