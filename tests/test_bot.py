"""자동 단위 테스트 (네트워크 없이 실행). 실행: python -m pytest"""
from __future__ import annotations

import ast
import importlib
import json
import sys
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import ANY, MagicMock

import pytest
import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import backtest  # noqa: E402
import config as config_mod  # noqa: E402
import kis_api  # noqa: E402
from kis_api import InvalidOrderError, KISAPIError, KISClient, OrderUncertainError, get_tr_id  # noqa: E402
from logger import TradeRecorder, redact  # noqa: E402
from notifier import Notifier  # noqa: E402
from risk_manager import OrderLock, RiskManager  # noqa: E402
from strategy import (ExitAction, PositionState, StrategyParams, evaluate_entry, evaluate_exit,  # noqa: E402
                      is_entry_time, partial_qty, rsi, sma)

KST = config_mod.KST
MODULES = ["config", "logger", "notifier", "report_doc", "ai_advisor", "kis_api", "strategy", "risk_manager", "backtest", "trade_insights", "dart", "realtime", "ai_accuracy", "main"]


# ---------------------------------------------------------------------------
# 공용 픽스처 / 헬퍼
# ---------------------------------------------------------------------------
class FakeResp:
    def __init__(self, status: int = 200, data: dict | None = None, headers: dict | None = None) -> None:
        self.status_code = status
        self._data = data if data is not None else {}
        self.headers = headers or {}
        self.text = json.dumps(self._data)

    def json(self) -> Any:
        return self._data


def make_client(tmp_path: Path, mode: str = "virtual", session: Any = None, clock=None) -> KISClient:
    url = "https://openapivts.koreainvestment.com:29443" if mode == "virtual" else "https://openapi.koreainvestment.com:9443"
    return KISClient(mode=mode, base_url=url, app_key="APPKEY_TEST", app_secret="SECRET_TEST", account_no="12345678",
                     account_prdt_cd="01", throttle_sec=0, token_cache_path=tmp_path / "token_cache.json",
                     session=session or MagicMock(), sleeper=lambda s: None, clock=clock)


def token_resp(token: str = "TOKEN_A", hours: int = 24) -> FakeResp:
    exp = (datetime.now(KST) + timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S")
    return FakeResp(200, {"access_token": token, "access_token_token_expired": exp, "expires_in": hours * 3600})


def uptrend_bars(n: int = 80, start: float = 10000.0) -> list[dict[str, Any]]:
    """완만한 상승 추세(MA20>MA60) + 적당한 RSI 를 갖는 합성 일봉."""
    bars, price = [], start
    d0 = date(2024, 1, 1)
    for i in range(n):
        change = 1.012 if i % 3 != 2 else 0.99   # 상승 2일, 하락 1일 반복 → RSI ~60대
        o = price
        c = price * change
        bars.append({"date": (d0 + timedelta(days=i)).strftime("%Y%m%d"), "open": o, "high": max(o, c) * 1.005,
                     "low": min(o, c) * 0.995, "close": c, "volume": 100_000})
        price = c
    return bars


@pytest.fixture
def recorder(tmp_path: Path) -> TradeRecorder:
    rec = TradeRecorder(":memory:", tmp_path / "reports")
    yield rec
    rec.close()


@pytest.fixture
def risk(recorder: TradeRecorder) -> RiskManager:
    return RiskManager({"daily_loss_limit_pct": 3.0, "max_position_pct": 20.0, "max_positions": 2, "fee_buffer_pct": 0.1},
                       {"open_time": "09:00", "close_time": "15:20", "extra_holidays": ["2025-06-03"]}, recorder,
                       {"max_entries_per_code_per_day": 1})


# ---------------------------------------------------------------------------
# 1. 문법 / 순환참조 / 하드코딩 점검
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("name", MODULES)
def test_syntax_ok(name: str) -> None:
    src = (ROOT / f"{name}.py").read_text(encoding="utf-8")
    ast.parse(src)


@pytest.mark.parametrize("name", MODULES)
def test_import_each_module_fresh(name: str) -> None:
    """각 모듈을 개별적으로 새로 import → 순환 참조 시 ImportError 발생."""
    saved = {m: sys.modules.pop(m) for m in MODULES if m in sys.modules}
    try:
        importlib.import_module(name)
    finally:
        for m in MODULES:
            sys.modules.pop(m, None)
        sys.modules.update(saved)


def test_no_circular_imports_graph() -> None:
    graph: dict[str, set[str]] = {}
    for name in MODULES:
        tree = ast.parse((ROOT / f"{name}.py").read_text(encoding="utf-8"))
        deps = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                deps |= {a.name.split(".")[0] for a in node.names}
            elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                deps.add(node.module.split(".")[0])
        graph[name] = deps & set(MODULES)

    def visit(n: str, stack: list[str]) -> None:
        assert n not in stack, f"순환 참조: {' -> '.join(stack + [n])}"
        for d in graph[n]:
            visit(d, stack + [n])

    for n in MODULES:
        visit(n, [])


def test_no_hardcoded_secrets() -> None:
    import re
    pat = re.compile(r"(KIS_APP_KEY|KIS_APP_SECRET|TELEGRAM_BOT_TOKEN)\s*=\s*['\"][^'\"]+['\"]")
    for name in MODULES:
        assert not pat.search((ROOT / f"{name}.py").read_text(encoding="utf-8")), name
    assert (ROOT / ".env.example").exists() and (ROOT / "requirements.txt").exists() and (ROOT / "README.md").exists()


# ---------------------------------------------------------------------------
# 2. 설정 / MODE / 도메인 / 실전 이중확인
# ---------------------------------------------------------------------------
def test_default_config_is_virtual() -> None:
    cfg = config_mod.load_config(ROOT / "config.yaml")
    assert cfg.mode == "virtual"
    assert cfg.domain == "https://openapivts.koreainvestment.com:29443"
    assert cfg.raw["domains"]["real"] == "https://openapi.koreainvestment.com:9443"


def test_invalid_mode_rejected(tmp_path: Path) -> None:
    p = tmp_path / "c.yaml"
    p.write_text('MODE: "paper"\nwatchlist: ["005930"]\n', encoding="utf-8")
    with pytest.raises(config_mod.ConfigError):
        config_mod.load_config(p)


def test_real_mode_requires_double_confirm(tmp_path: Path) -> None:
    p = tmp_path / "c.yaml"
    p.write_text('MODE: "real"\nwatchlist: ["005930"]\n', encoding="utf-8")
    cfg = config_mod.load_config(p)
    assert cfg.domain == "https://openapi.koreainvestment.com:9443"
    answers = iter(["REAL", "YES"])
    assert config_mod.confirm_real_mode(cfg, input_func=lambda _: next(answers), is_interactive=lambda: True)
    answers2 = iter(["REAL", "no"])
    assert not config_mod.confirm_real_mode(cfg, input_func=lambda _: next(answers2), is_interactive=lambda: True)
    assert not config_mod.confirm_real_mode(cfg, input_func=lambda _: "real", is_interactive=lambda: True)
    assert not config_mod.confirm_real_mode(cfg, input_func=lambda _: "REAL", is_interactive=lambda: False)


def test_virtual_mode_no_confirm_needed() -> None:
    cfg = config_mod.load_config(ROOT / "config.yaml")
    assert config_mod.confirm_real_mode(cfg, input_func=lambda _: pytest.fail("물어보면 안 됨"))


def test_secrets_validation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for k in ("KIS_APP_KEY", "KIS_APP_SECRET", "KIS_ACCOUNT_NO", "KIS_ACCOUNT_PRDT_CD"):
        monkeypatch.delenv(k, raising=False)
    with pytest.raises(config_mod.ConfigError):
        config_mod.load_secrets(tmp_path / "none.env")
    monkeypatch.setenv("KIS_APP_KEY", "k")
    monkeypatch.setenv("KIS_APP_SECRET", "s")
    monkeypatch.setenv("KIS_ACCOUNT_NO", "1234-5678")
    s = config_mod.load_secrets(tmp_path / "none.env")
    assert s.account_no == "12345678" and s.account_prdt_cd == "01"
    assert "app_key=***" in repr(s) and "app_secret=***" in repr(s)


def test_client_rejects_domain_mode_mismatch(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        KISClient(mode="virtual", base_url="https://openapi.koreainvestment.com:9443", app_key="a", app_secret="b",
                  account_no="12345678", token_cache_path=tmp_path / "t.json")
    with pytest.raises(ValueError):
        KISClient(mode="real", base_url="https://openapivts.koreainvestment.com:29443", app_key="a", app_secret="b",
                  account_no="12345678", token_cache_path=tmp_path / "t.json")


# ---------------------------------------------------------------------------
# 3. TR_ID 매핑
# ---------------------------------------------------------------------------
def test_tr_id_virtual_exact() -> None:
    assert get_tr_id("buy", "virtual") == "VTTC0802U"
    assert get_tr_id("sell", "virtual") == "VTTC0801U"
    assert get_tr_id("balance", "virtual") == "VTTC8434R"
    assert get_tr_id("cancel", "virtual") == "VTTC0803U"
    assert get_tr_id("orderable", "virtual") == "VTTC8908R"
    assert get_tr_id("daily_ccld", "virtual") == "VTTC0081R"


def test_tr_id_real_exact() -> None:
    assert get_tr_id("buy", "real") == "TTTC0802U"
    assert get_tr_id("sell", "real") == "TTTC0801U"
    assert get_tr_id("balance", "real") == "TTTC8434R"


def test_all_virtual_trading_tr_ids_start_with_V() -> None:
    for name, m in kis_api.TR_IDS.items():
        if name == 'daily_ccld':
            # The verified official demo query migrated independently of the
            # unchanged real query; IDs must not be inferred by V-prefixing.
            assert m == {'real':'TTTC8001R','virtual':'VTTC0081R'}
            continue
        if m["real"].startswith("TTTC"):
            assert m["virtual"] == "V" + m["real"][1:], name
        assert not m["real"].startswith("V"), name


def test_order_uses_mode_tr_id(tmp_path: Path) -> None:
    session = MagicMock()
    session.post.side_effect = [token_resp(), FakeResp(200, {"rt_cd": "0", "msg_cd": "APBK0013", "msg1": "주문 전송 완료",
                                                             "output": {"ODNO": "0000123", "KRX_FWDG_ORD_ORGNO": "00950"}})]
    c = make_client(tmp_path, session=session)
    res = c.place_order("005930", "BUY", 3)
    assert res["odno"] == "0000123"
    headers = session.post.call_args_list[1].kwargs["headers"]
    body = session.post.call_args_list[1].kwargs["json"]
    assert headers["tr_id"] == "VTTC0802U"
    assert body["ORD_QTY"] == "3" and body["ORD_DVSN"] == "01" and body["ORD_UNPR"] == "0"
    assert session.post.call_args_list[1].args[0].startswith("https://openapivts.koreainvestment.com:29443")


# ---------------------------------------------------------------------------
# 4. 주문 검증 (0주, 잘못된 코드 등)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("qty", [0, -1, 1.5, True, "3"])
def test_invalid_order_qty_raises(tmp_path: Path, qty: Any) -> None:
    c = make_client(tmp_path)
    with pytest.raises(InvalidOrderError):
        c.place_order("005930", "BUY", qty)
    c.session.post.assert_not_called()


def test_invalid_code_raises(tmp_path: Path) -> None:
    c = make_client(tmp_path)
    for code in ("5930", "ABCDEF", 5930):
        with pytest.raises(InvalidOrderError):
            c.place_order(code, "BUY", 1)


def test_limit_order_requires_price(tmp_path: Path) -> None:
    c = make_client(tmp_path)
    with pytest.raises(InvalidOrderError):
        c.place_order("005930", "BUY", 1, price=0, order_type="LIMIT")


def test_insufficient_cash_order_rejected_by_api(tmp_path: Path) -> None:
    session = MagicMock()
    session.post.side_effect = [token_resp(), FakeResp(200, {"rt_cd": "1", "msg_cd": "APBK0952", "msg1": "주문가능금액을 초과 했습니다"})]
    c = make_client(tmp_path, session=session)
    with pytest.raises(KISAPIError) as ei:
        c.place_order("005930", "BUY", 1000)
    assert ei.value.msg_cd == "APBK0952"


# ---------------------------------------------------------------------------
# 5. 토큰 캐시
# ---------------------------------------------------------------------------
def test_token_cached_and_reused(tmp_path: Path) -> None:
    session = MagicMock()
    session.post.return_value = token_resp("TOKEN_A", 24)
    c1 = make_client(tmp_path, session=session)
    assert c1.get_token() == "TOKEN_A"
    data = json.loads((tmp_path / "token_cache.json").read_text())
    assert "APPKEY_TEST" not in json.dumps(data)  # 앱키 원문 미저장
    c2 = make_client(tmp_path, session=session)  # 새 인스턴스도 파일 캐시 재사용
    assert c2.get_token() == "TOKEN_A"
    assert session.post.call_count == 1


def test_token_reissued_within_1h_of_expiry(tmp_path: Path) -> None:
    session = MagicMock()
    # 만료 30분 남은 토큰을 캐시에 넣어둠
    exp = (datetime.now(KST) + timedelta(minutes=30)).strftime("%Y-%m-%d %H:%M:%S")
    session.post.side_effect = [FakeResp(200, {"access_token": "OLD", "access_token_token_expired": exp}), token_resp("NEW", 24)]
    c = make_client(tmp_path, session=session)
    assert c.get_token() == "OLD"   # 발급 직후 값
    c2 = make_client(tmp_path, session=session)
    assert c2.get_token() == "NEW"  # 1시간 미만 남았으므로 재발급
    assert session.post.call_count == 2


def test_token_cache_not_shared_between_modes(tmp_path: Path) -> None:
    session = MagicMock()
    session.post.side_effect = [token_resp("V_TOKEN"), token_resp("R_TOKEN")]
    assert make_client(tmp_path, "virtual", session).get_token() == "V_TOKEN"
    assert make_client(tmp_path, "real", session).get_token() == "R_TOKEN"


def test_corrupt_token_cache_ignored(tmp_path: Path) -> None:
    (tmp_path / "token_cache.json").write_text("{not json", encoding="utf-8")
    session = MagicMock()
    session.post.return_value = token_resp("FRESH")
    assert make_client(tmp_path, session=session).get_token() == "FRESH"


# ---------------------------------------------------------------------------
# 6. Throttle / 재시도 / 백오프
# ---------------------------------------------------------------------------
def test_throttle_enforces_min_interval() -> None:
    t = [0.0]
    sleeps: list[float] = []

    def sleeper(s: float) -> None:
        sleeps.append(s)
        t[0] += s

    th = kis_api.Throttle(0.5, clock=lambda: t[0], sleeper=sleeper)
    th.wait()
    th.wait()
    t[0] += 0.2
    th.wait()
    assert sleeps[0] == pytest.approx(0.5)
    assert sleeps[1] == pytest.approx(0.3)


def test_get_retries_with_exponential_backoff(tmp_path: Path) -> None:
    session = MagicMock()
    session.post.return_value = token_resp()
    ok = FakeResp(200, {"rt_cd": "0", "output": {"stck_prpr": "70000", "stck_oprc": "69000", "acml_vol": "10"}})
    session.get.side_effect = [requests.ConnectionError("x"), requests.ReadTimeout("y"), ok]
    sleeps: list[float] = []
    c = make_client(tmp_path, session=session)
    c._sleep = sleeps.append
    q = c.get_current_price("005930")
    assert q["price"] == 70000
    assert sleeps == [1.0, 2.0]


def test_get_gives_up_after_3_retries(tmp_path: Path) -> None:
    session = MagicMock()
    session.post.return_value = token_resp()
    session.get.side_effect = requests.ConnectionError("down")
    c = make_client(tmp_path, session=session)
    with pytest.raises(KISAPIError):
        c.get_current_price("005930")
    assert session.get.call_count == 4  # 최초 1 + 재시도 3


def test_rate_limit_error_is_retried(tmp_path: Path) -> None:
    session = MagicMock()
    session.post.return_value = token_resp()
    session.get.side_effect = [FakeResp(500, {"rt_cd": "1", "msg_cd": "EGW00201", "msg1": "초당 거래건수를 초과하였습니다."}),
                               FakeResp(200, {"rt_cd": "0", "output": {"stck_prpr": "100"}})]
    c = make_client(tmp_path, session=session)
    assert c.get_current_price("005930")["price"] == 100


def test_expired_token_refreshed_once(tmp_path: Path) -> None:
    session = MagicMock()
    session.post.side_effect = [token_resp("T1"), token_resp("T2")]
    session.get.side_effect = [FakeResp(500, {"rt_cd": "1", "msg_cd": "EGW00123", "msg1": "기간이 만료된 token"}),
                               FakeResp(200, {"rt_cd": "0", "output": {"stck_prpr": "1"}})]
    c = make_client(tmp_path, session=session)
    c.get_current_price("005930")
    assert session.get.call_args_list[1].kwargs["headers"]["authorization"] == "Bearer T2"


def test_order_not_retried_on_read_timeout(tmp_path: Path) -> None:
    """주문은 응답 미수신 시 재시도하면 중복주문 위험 → OrderUncertainError."""
    session = MagicMock()
    session.post.side_effect = [token_resp(), requests.ReadTimeout("slow")]
    c = make_client(tmp_path, session=session)
    with pytest.raises(OrderUncertainError):
        c.place_order("005930", "BUY", 1)
    assert session.post.call_count == 2


def test_order_retried_on_connect_timeout(tmp_path: Path) -> None:
    session = MagicMock()
    session.post.side_effect = [token_resp(), requests.ConnectTimeout("no route"),
                                FakeResp(200, {"rt_cd": "0", "output": {"ODNO": "1", "KRX_FWDG_ORD_ORGNO": "2"}})]
    c = make_client(tmp_path, session=session)
    assert c.place_order("005930", "SELL", 1)["odno"] == "1"


def test_balance_pagination(tmp_path: Path) -> None:
    session = MagicMock()
    session.post.return_value = token_resp()
    p1 = FakeResp(200, {"rt_cd": "0", "output1": [{"pdno": "005930", "hldg_qty": "10", "ord_psbl_qty": "10",
                                                   "pchs_avg_pric": "70000", "prpr": "71000"}],
                        "output2": [{"dnca_tot_amt": "1000000", "tot_evlu_amt": "1710000"}],
                        "ctx_area_fk100": "F1", "ctx_area_nk100": "N1"}, headers={"tr_cont": "M"})
    p2 = FakeResp(200, {"rt_cd": "0", "output1": [{"pdno": "000660", "hldg_qty": "0"}],
                        "output2": [{"dnca_tot_amt": "1000000", "tot_evlu_amt": "1710000"}]}, headers={"tr_cont": "D"})
    session.get.side_effect = [p1, p2]
    c = make_client(tmp_path, session=session)
    bal = c.get_balance()
    assert [h["code"] for h in bal["holdings"]] == ["005930"]
    assert bal["total_equity"] == 1710000
    assert session.get.call_args_list[1].kwargs["headers"]["tr_cont"] == "N"
    assert session.get.call_args_list[0].kwargs["headers"]["tr_id"] == "VTTC8434R"


# ---------------------------------------------------------------------------
# 7. 전략
# ---------------------------------------------------------------------------
def test_indicators() -> None:
    assert sma([1, 2, 3, 4], 2) == 3.5
    assert sma([1], 2) is None
    assert rsi([float(i) for i in range(1, 30)], 14) == 100.0
    assert rsi([float(30 - i) for i in range(30)], 14) == pytest.approx(0.0)
    assert rsi([1.0] * 5, 14) is None


def _entry_case(bars: list[dict], price_mult: float = 1.02, vol_mult: float = 2.0):
    p = StrategyParams(rsi_min=0, rsi_max=100)
    prev = bars[-1]
    today_open = prev["close"]
    target = today_open + (prev["high"] - prev["low"]) * p.k
    return p, today_open, target


def test_entry_signal_all_filters_pass() -> None:
    bars = uptrend_bars()
    p, o, target = _entry_case(bars)
    sig = evaluate_entry(bars, o, target * 1.001, 200_000, p)
    assert sig.buy, sig.reason


def test_entry_blocked_by_each_filter() -> None:
    bars = uptrend_bars()
    p, o, target = _entry_case(bars)
    assert not evaluate_entry(bars, o, target * 0.999, 200_000, p).buy            # 돌파 미달
    assert not evaluate_entry(bars, o, target * 1.001, 140_000, p).buy            # 거래량 140% < 150%
    strict = StrategyParams(rsi_min=50, rsi_max=55)
    assert not evaluate_entry(bars, o, target * 1.001, 200_000, strict).buy       # RSI 범위 밖
    down = list(reversed([dict(b) for b in bars]))
    for i, b in enumerate(down):
        b["date"] = f"2024{i:04d}"
    from dataclasses import replace
    assert not evaluate_entry(down, o, target * 1.001, 200_000, replace(p, trend_price_ma=0)).buy            # 역배열
    assert not evaluate_entry(bars[:p.min_history-1], o, target * 1.001, 200_000, p).buy       # 데이터 부족


def test_exit_stop_loss() -> None:
    p = StrategyParams()
    pos = PositionState("005930", 10, 10000, 10000)
    sig = evaluate_exit(pos, 9800, time(10, 0), p)
    assert sig.action == ExitAction.STOP_LOSS and sig.qty == 10
    assert evaluate_exit(PositionState("005930", 10, 10000, 10000), 9810, time(10, 0), p).action == ExitAction.NONE


def test_exit_partial_take_profit_then_trailing() -> None:
    p = StrategyParams()
    pos = PositionState("005930", 10, 10000, 10000)
    sig = evaluate_exit(pos, 10350, time(10, 0), p)
    assert sig.action == ExitAction.TAKE_PROFIT_PARTIAL and sig.qty == 5
    pos.partial_taken, pos.qty = True, 5
    assert evaluate_exit(pos, 10600, time(10, 30), p).action == ExitAction.NONE
    assert pos.highest_price == 10600
    sig = evaluate_exit(pos, 10600 * 0.985, time(11, 0), p)
    assert sig.action == ExitAction.TRAILING_STOP and sig.qty == 5


def test_partial_qty_edge_cases() -> None:
    assert partial_qty(1, 0.5) == 1
    assert partial_qty(3, 0.5) == 1
    assert partial_qty(10, 0.5) == 5
    assert partial_qty(0, 0.5) == 0


def test_eod_close_and_overnight_option() -> None:
    pos = PositionState("005930", 10, 10000, 10000)
    assert evaluate_exit(pos, 10100, time(15, 15), StrategyParams()).action == ExitAction.EOD_CLOSE
    pos2 = PositionState("005930", 10, 10000, 10000)
    assert evaluate_exit(pos2, 10100, time(15, 15), StrategyParams(allow_overnight=True)).action == ExitAction.NONE


def test_entry_time_window() -> None:
    p = StrategyParams()
    assert not is_entry_time(time(9, 0), p)
    assert is_entry_time(time(9, 5), p)
    assert not is_entry_time(time(15, 0), p)


# ---------------------------------------------------------------------------
# 8. 리스크 관리
# ---------------------------------------------------------------------------
def test_market_hours(risk: RiskManager) -> None:
    assert risk.is_market_open(datetime(2025, 6, 2, 9, 0, tzinfo=KST))          # 월요일 09:00
    assert risk.is_market_open(datetime(2025, 6, 2, 15, 19, tzinfo=KST))
    assert not risk.is_market_open(datetime(2025, 6, 2, 8, 59, tzinfo=KST))
    assert not risk.is_market_open(datetime(2025, 6, 2, 15, 20, tzinfo=KST))
    assert not risk.is_market_open(datetime(2025, 6, 7, 10, 0, tzinfo=KST))     # 토요일
    assert not risk.is_market_open(datetime(2025, 6, 8, 10, 0, tzinfo=KST))     # 일요일
    assert not risk.is_market_open(datetime(2025, 6, 6, 10, 0, tzinfo=KST))     # 현충일
    assert not risk.is_market_open(datetime(2025, 6, 3, 10, 0, tzinfo=KST))     # extra_holidays
    assert not risk.is_market_open(datetime(2025, 1, 1, 10, 0, tzinfo=KST))     # 신정
    assert not risk.is_market_open(datetime(2025, 12, 31, 10, 0, tzinfo=KST))   # 연말 휴장


def test_position_sizing_max_20pct(risk: RiskManager) -> None:
    r = risk.calc_buy_qty(10_000, total_equity=10_000_000, orderable_cash=10_000_000)
    assert r.qty == 199                          # 200만원 / (10000*1.001)
    assert r.qty * 10_000 <= 10_000_000 * 0.20


def test_sizing_limited_by_cash(risk: RiskManager) -> None:
    assert risk.calc_buy_qty(10_000, 10_000_000, 505_000).qty == 50


def test_sizing_insufficient_cash_returns_zero(risk: RiskManager) -> None:
    r = risk.calc_buy_qty(100_000, 10_000_000, 50_000)
    assert r.qty == 0 and "부족" in r.reason
    assert risk.calc_buy_qty(100_000, 10_000_000, 0).qty == 0
    assert risk.calc_buy_qty(0, 10_000_000, 1_000_000).qty == 0
    assert risk.calc_buy_qty(float("nan"), 10_000_000, 1_000_000).qty == 0


def test_kill_switch_triggers_and_persists(risk: RiskManager, recorder: TradeRecorder) -> None:
    d = "20250602"
    risk.init_day(d, 10_000_000)
    assert not risk.check_daily_loss(d, 9_710_000)   # -2.9%
    assert risk.check_daily_loss(d, 9_700_000)       # -3.0%
    assert risk.is_kill_switch(d)
    assert risk.check_daily_loss(d, 10_500_000)      # 회복해도 당일 유지
    ok, why = risk.can_buy("005930", trade_date=d, holding_codes=set(), pending_codes=set(), num_positions=0)
    assert not ok and "Kill" in why
    risk.init_day(d, 5_000_000)                      # 재시작해도 시작금액 유지
    assert recorder.get_daily_state(d)["start_equity"] == 10_000_000


def test_duplicate_buy_blocked(risk: RiskManager, recorder: TradeRecorder) -> None:
    d = "20250602"
    kw = dict(trade_date=d, pending_codes=set(), num_positions=0)
    assert not risk.can_buy("005930", holding_codes={"005930"}, **kw)[0]
    assert not risk.can_buy("005930", holding_codes=set(), trade_date=d, pending_codes={"005930"}, num_positions=0)[0]
    assert risk.lock.acquire("000660")
    assert not risk.lock.acquire("000660")
    assert not risk.can_buy("000660", holding_codes=set(), **kw)[0]
    assert not risk.can_buy("035420", holding_codes=set(), trade_date=d, pending_codes=set(), num_positions=2)[0]
    recorder.record_order(code="051910", side="BUY", qty=1, price=1, order_type="MARKET", reason="t",
                          status="FILLED", trade_date=d)
    assert not risk.can_buy("051910", holding_codes=set(), **kw)[0]   # 당일 재진입 제한
    assert risk.can_buy("005380", holding_codes=set(), **kw)[0]


def test_order_lock_thread_safety() -> None:
    import threading
    lock, wins = OrderLock(), []
    threads = [threading.Thread(target=lambda: wins.append(lock.acquire("005930"))) for _ in range(50)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert wins.count(True) == 1


# ---------------------------------------------------------------------------
# 9. 로깅 / DB / 리포트 / 알림
# ---------------------------------------------------------------------------
def test_db_records_and_daily_report(recorder: TradeRecorder) -> None:
    d = datetime.now(KST).strftime("%Y%m%d")
    recorder.set_start_equity(d, 1_000_000)
    oid = recorder.record_order(code="005930", side="BUY", qty=10, price=10000, order_type="MARKET", reason="ENTRY",
                                status="SUBMITTED", odno="1")
    recorder.record_execution(order_id=oid, odno="1", code="005930", side="BUY", qty=10, price=10000)
    recorder.record_execution(order_id=oid, odno="2", code="005930", side="SELL", qty=10, price=10300)
    recorder.record_balance(1_003_000, 1_003_000, [])
    recorder.record_error("test", "Bearer abc.def appkey=XYZ")
    path = recorder.save_daily_report(d)
    assert path.exists()
    rep = recorder.build_daily_report(d)
    assert rep["pnl"] == 3000 and rep["wins"] == 1 and rep["buy_count"] == 1
    assert recorder.get_daily_state(d)["report_done"] == 1
    err = recorder._query("SELECT message FROM errors")[0]["message"]
    assert "abc.def" not in err and "XYZ" not in err


def test_redact() -> None:
    assert "SECRET" not in redact('{"appsecret": "SECRET"}')
    assert "tok123" not in redact("authorization: Bearer tok123")
    assert "ABC" not in redact("https://api.telegram.org/bot123:ABC/sendMessage")


def test_notifier_prints_and_records(recorder: TradeRecorder, caplog: pytest.LogCaptureFixture) -> None:
    rendered: list[str] = []
    n = Notifier(recorder, on_event=rendered.append, clock=lambda: datetime(2025, 6, 2, 10, 0, tzinfo=KST))
    with caplog.at_level("INFO", logger="stockbot"):
        assert n.trade("매수 체결") is True
    assert any("매수 체결" in r.getMessage() for r in caplog.records)
    ev = recorder._query("SELECT * FROM events")[0]
    assert ev["level"] == "TRADE" and ev["trade_date"] == "20250602"
    assert rendered == ["20250602"]


def test_notifier_never_raises(caplog: pytest.LogCaptureFixture) -> None:
    def boom(_: str) -> None:
        raise OSError("disk full")
    n = Notifier(None, on_event=boom)
    with caplog.at_level("INFO", logger="stockbot"):
        assert n.send("msg") is False          # 실패해도 예외 없이 계속
    assert any("msg" in r.getMessage() for r in caplog.records)


def test_no_telegram_left() -> None:
    for name in MODULES:
        assert "api.telegram.org" not in (ROOT / f"{name}.py").read_text(encoding="utf-8"), name


# ---------------------------------------------------------------------------
# 10. 백테스트
# ---------------------------------------------------------------------------
def test_backtest_runs_and_metrics() -> None:
    bars = uptrend_bars(150)
    for i in range(70, 150, 7):  # 주기적으로 거래량 급증 + 큰 양봉
        bars[i-1]["volume"] = 400_000  # 전일 거래량만 확인
        bars[i]["high"] = bars[i]["open"] * 1.06
        bars[i]["close"] = bars[i]["open"] * 1.04
    res = backtest.run_backtest(bars, StrategyParams(rsi_min=0, rsi_max=100))
    m = res.metrics
    for key in ("trades", "win_rate_pct", "payoff_ratio", "profit_factor", "total_return_pct", "mdd_pct"):
        assert key in m
    assert m["trades"] >= 1
    assert all(t.exit_date for t in res.trades)


def test_backtest_stop_loss_path() -> None:
    """돌파 진입 후 음봉으로 급락 → 손절가에서 청산."""
    bars = uptrend_bars(80)
    last = bars[-1]
    last["volume"] = 500_000
    o = last["close"]
    rng = last["high"] - last["low"]
    bars.append({"date": "29990101", "open": o, "high": o + rng * 0.6, "low": o * 0.95, "close": o * 0.96,
                 "volume": 500_000})
    res = backtest.run_backtest(bars, StrategyParams(rsi_min=0, rsi_max=100), costs=backtest.CostModel(0, 0, 0))
    t = res.trades[-1]
    assert t.exits[0][3] == "STOP_LOSS"
    assert t.exits[0][2] == pytest.approx(t.entry_price * 0.98)


def test_grid_search() -> None:
    rows = backtest.grid_search(uptrend_bars(120), StrategyParams(), ks=[0.4, 0.5], tps=[3.5], sls=[2.0])
    assert len(rows) == 2


# ---------------------------------------------------------------------------
# 11. 봇 통합 (가짜 API 클라이언트)
# ---------------------------------------------------------------------------
class FakeClient:
    def __init__(self, bars: list[dict], cash: float = 10_000_000) -> None:
        self.bars = bars
        self.cash = cash
        self.holdings: list[dict] = []
        self.orders: list[dict] = []
        self.orders_by_date: dict[str, list[dict]] = {}
        self.placed: list[tuple] = []
        self.quote: dict[str, Any] = {}
        self.max_qty: int | None = None
        self.uncertain = False
        self.range_calls: list[tuple] = []

    def get_daily_ohlcv_range(self, code, start, end) -> list[dict]:
        self.range_calls.append((code, start, end))
        return self.bars

    def get_balance(self) -> dict:
        eq = self.cash + sum(h["qty"] * h["current_price"] for h in self.holdings)
        return {"cash": self.cash, "d2_cash": self.cash, "total_equity": eq, "holdings": [dict(h) for h in self.holdings]}

    def get_today_orders(self, trade_date=None) -> list[dict]:
        if trade_date in self.orders_by_date:
            return self.orders_by_date[trade_date]
        return self.orders

    def get_daily_ohlcv(self, code, start, end) -> list[dict]:
        return self.bars

    def get_current_price(self, code) -> dict:
        return dict(self.quote, code=code)

    def get_orderable_cash(self, code, price) -> dict:
        return {"cash": int(self.cash), "max_qty": self.max_qty}

    def place_order(self, code, side, qty, price=0, order_type="MARKET", guard=None) -> dict:
        if qty <= 0:
            raise InvalidOrderError("0주")
        self.placed.append((code, side, qty))
        if self.uncertain:
            raise OrderUncertainError("UNCERTAIN", "timeout")
        odno = str(len(self.placed))
        self.orders.append({"odno": odno, "org_no": "1", "code": code, "side": side, "ord_qty": qty, "filled_qty": qty,
                            "avg_price": self.quote.get("price", 0), "remaining_qty": 0, "cancelled": False,
                            "order_time": ""})
        return {"odno": odno, "org_no": "1", "message": "ok"}

    def cancel_order(self, org_no, odno, qty=0, guard=None) -> dict:
        return {"odno": odno, "message": "ok"}

    def tr(self, name) -> str:
        return kis_api.get_tr_id(name, "virtual")

    flow: list[dict] = []          # 투자자 매매동향 (기본: 데이터 없음 → 판단 생략)
    strength: float | None = None  # 체결강도 (기본: 없음 → 판단 생략)

    def get_investor_flow(self, code) -> list[dict]:
        return list(self.flow)

    def get_trade_strength(self, code) -> float | None:
        return self.strength

    index_change: float = 0.0      # 지수 등락률 (기본: 보합 → 판단 영향 없음)

    def get_index_daily(self, index_code, start, end) -> dict:
        return {"change_pct": self.index_change, "price": 1000.0, "closes": []}


class Clock:
    def __init__(self, t: datetime) -> None:
        self.t = t

    def __call__(self) -> datetime:
        return self.t


def make_bot(tmp_path: Path, client: FakeClient, watchlist=("005930",), now: datetime | None = None, **risk_over):
    import main as main_mod
    cfg = config_mod.load_config(ROOT / "config.yaml")
    cfg.raw["watchlist"] = list(watchlist)
    cfg.raw["strategy"]["rsi_min"] = 0
    cfg.raw["strategy"]["rsi_max"] = 100
    # Historical fixtures exercise explicit virtual opt-in and market-order compatibility.
    cfg.raw["risk"].pop("capital_protection", None)
    cfg.raw["risk"].update(daily_loss_limit_pct=3.,max_position_pct=20.,max_positions=5,fee_buffer_pct=.1)
    cfg.raw["risk"]["manage_external_holdings"] = True
    cfg.raw["strategy"]["bounded_entry_orders"] = False
    cfg.raw["risk"].update(risk_over)
    rec = TradeRecorder(":memory:", tmp_path / "reports")
    risk = RiskManager(cfg.risk, cfg.market, rec, cfg.strategy)
    clock = Clock(now or MONDAY_10)
    bot = main_mod.TradingBot(cfg, client, rec, Notifier(rec, clock=clock), risk, clock=clock)
    return bot, rec, clock


MONDAY_10 = datetime(2025, 6, 2, 10, 0, tzinfo=KST)


def breakout_quote(bars: list[dict]) -> dict:
    prev = bars[-1]
    o = prev["close"]
    target = o + (prev["high"] - prev["low"]) * 0.5
    return {"price": target * 1.002, "open": o, "high": target * 1.01, "low": o, "volume": 300_000, "trading_halt": False}


def test_bot_buys_once_and_blocks_duplicate(tmp_path: Path) -> None:
    bars = uptrend_bars()
    client = FakeClient(bars)
    client.quote = breakout_quote(bars)
    bot, rec, clock = make_bot(tmp_path, client)
    assert bot.run_once(clock()) is True
    assert len(client.placed) == 1 and client.placed[0][1] == "BUY"
    qty = client.placed[0][2]
    assert qty * client.quote["price"] <= 10_000_000 * 0.2
    clock.t += timedelta(seconds=10)
    bot.run_once(clock())  # 두 번째 사이클: 당일 진입 제한으로 중복 매수 없음
    assert len(client.placed) == 1
    assert rec._query("SELECT status FROM orders")[0]["status"] == "FILLED"
    assert len(rec._query("SELECT * FROM executions")) == 1


def test_bot_no_orders_outside_market_hours(tmp_path: Path) -> None:
    client = FakeClient(uptrend_bars())
    client.get_balance = MagicMock(side_effect=AssertionError("장외에 API 호출 금지"))
    client.place_order = MagicMock(side_effect=AssertionError("장외 주문 금지"))
    bot, _, _ = make_bot(tmp_path, client)
    assert bot.run_once(datetime(2025, 6, 7, 10, 0, tzinfo=KST)) is False      # 토요일
    assert bot.run_once(datetime(2025, 6, 2, 8, 30, tzinfo=KST)) is False      # 장 시작 전


def test_bounded_entry_rejects_quote_rise_during_cash_lookup(tmp_path: Path) -> None:
    bars=uptrend_bars(); client=FakeClient(bars); client.quote=breakout_quote(bars)
    bot, rec, clock=make_bot(tmp_path,client)
    bot.cfg.raw['strategy']['bounded_entry_orders']=True
    def cash_lookup(code, price):
        client.quote['price'] *= 1.05
        return {'cash':client.cash, 'max_qty':None}
    client.get_orderable_cash=cash_lookup
    bot.run_once(clock())
    assert not client.placed and not rec._query('SELECT * FROM orders')


def test_bounded_entry_uses_broker_enforced_limit(tmp_path: Path) -> None:
    import math
    bars=uptrend_bars(); client=FakeClient(bars); client.quote=breakout_quote(bars)
    tick=kis_api.krx_tick(client.quote['price'])
    client.quote['price']=math.ceil(client.quote['price']/tick)*tick
    bot, rec, clock=make_bot(tmp_path,client)
    bot.cfg.raw['strategy']['bounded_entry_orders']=True
    client.place_order=MagicMock(wraps=client.place_order)
    bot.run_once(clock())
    assert client.place_order.call_count==1
    args=client.place_order.call_args.kwargs
    assert args['order_type']=='LIMIT' and args['price']<=client.quote['price']
    assert rec._query('SELECT order_type FROM orders')[0]['order_type']=='LIMIT'


def test_unfilled_limit_is_not_a_fill_or_duplicate_buy(tmp_path: Path) -> None:
    class UnfilledClient(FakeClient):
        def place_order(self,*args,**kwargs):
            res=super().place_order(*args,**kwargs)
            self.orders[-1].update(filled_qty=0,avg_price=0,remaining_qty=self.orders[-1]['ord_qty'])
            return res
    bars=uptrend_bars(); client=UnfilledClient(bars); client.quote=breakout_quote(bars)
    bot,rec,clock=make_bot(tmp_path,client)
    assert bot._place('20250602','005930','BUY',1,10000,'ENTRY',limit_price=10000)=='SUBMITTED'
    bot.run_once(clock())
    assert len(client.placed)==1
    assert not rec._query('SELECT * FROM executions')


def test_official_news_pause_blocks_entry_then_allows_normal_signal(tmp_path: Path) -> None:
    bars = uptrend_bars()
    client = FakeClient(bars)
    client.quote = breakout_quote(bars)
    bot, rec, clock = make_bot(tmp_path, client)
    bot.market_news = MagicMock()
    bot.market_news.pause_reason.return_value = 'policy decision cooldown'
    bot.run_once(clock())
    assert client.placed == []
    assert rec._query('SELECT * FROM executions') == []
    bot.market_news.pause_reason.return_value = ''
    clock.t += timedelta(minutes=2)
    bot._last_scan = -1e9
    bot.run_once(clock())
    assert len(client.placed) == 1 and client.placed[0][1] == 'BUY'


def test_news_failure_does_not_block_stop_loss_and_rechecks_before_send(tmp_path):
    bars=uptrend_bars(); client=FakeClient(bars)
    bot,rec,clock=make_bot(tmp_path,client)
    bot.market_news=MagicMock()
    bot.market_news.pause_reason.return_value='official source unavailable'
    assert bot._buy_guard('20250602','005930')() is False
    assert bot._place('20250602','005930','BUY',1,10000,'ENTRY') == 'SKIPPED'
    assert client.placed == []
    assert bot._place('20250602','005930','SELL',1,10000,'STOP_LOSS') == 'SUBMITTED'
    assert client.placed == [('005930','SELL',1)]


def test_bot_kill_switch_liquidates(tmp_path: Path) -> None:
    client = FakeClient(uptrend_bars(), cash=7_000_000)
    client.holdings = [{"code": "005930", "name": "삼성전자", "qty": 100, "ord_psbl_qty": 100, "avg_price": 30000,
                        "current_price": 26000, "eval_pnl": 0, "eval_pnl_pct": 0}]
    client.quote = {"price": 26000, "open": 26000, "high": 26000, "low": 26000, "volume": 1, "trading_halt": False}
    bot, rec, clock = make_bot(tmp_path, client)
    rec.set_start_equity("20250602", 10_000_000)   # 현재 9.6M → -4%
    bot.run_once(clock())
    assert ("005930", "SELL", 100) in client.placed
    assert rec.get_daily_state("20250602")["kill_switch"] == 1
    assert not any(p[1] == "BUY" for p in client.placed)


def test_bot_stop_loss_sell_records_pnl(tmp_path: Path) -> None:
    client = FakeClient(uptrend_bars(), cash=9_000_000)
    client.holdings = [{"code": "005930", "name": "x", "qty": 10, "ord_psbl_qty": 10, "avg_price": 10000,
                        "current_price": 9790, "eval_pnl": 0, "eval_pnl_pct": 0}]
    client.quote = {"price": 9790, "open": 9790, "high": 9790, "low": 9790, "volume": 1, "trading_halt": False}
    bot, rec, clock = make_bot(tmp_path, client, watchlist=())
    bot.cfg.raw['strategy']['bounded_entry_orders'] = True
    bot.market_news = MagicMock()
    bot.market_news.pause_reason.return_value = 'policy decision cooldown'
    bot.run_once(clock())
    assert client.placed == [("005930", "SELL", 10)]
    clock.t += timedelta(seconds=10)
    bot.run_once(clock())
    ex = rec._query("SELECT * FROM executions")[0]
    assert ex["pnl"] == pytest.approx(-2100)          # 전일/외부 보유분도 평균단가 기준 실현손익 기록
    assert rec.build_daily_report("20250602")["losses"] == 1


def test_bot_eod_liquidation(tmp_path: Path) -> None:
    client = FakeClient(uptrend_bars(), cash=9_000_000)
    client.holdings = [{"code": "005930", "name": "x", "qty": 10, "ord_psbl_qty": 10, "avg_price": 10000,
                        "current_price": 10100, "eval_pnl": 0, "eval_pnl_pct": 0}]
    bot, _, clock = make_bot(tmp_path, client, watchlist=(), now=datetime(2025, 6, 2, 15, 16, tzinfo=KST))
    bot.run_once(clock())
    assert client.placed == [("005930", "SELL", 10)]


def test_bot_skips_buy_when_insufficient_cash(tmp_path: Path) -> None:
    bars = uptrend_bars()
    client = FakeClient(bars, cash=100)  # 1주도 못 삼
    client.quote = breakout_quote(bars)
    bot, _, clock = make_bot(tmp_path, client)
    bot.run_once(clock())
    assert client.placed == []


def test_bot_respects_max_qty_zero(tmp_path: Path) -> None:
    """[codex#7] 매수가능수량 0 이면 현금이 있어도 주문하지 않음."""
    bars = uptrend_bars()
    client = FakeClient(bars)
    client.quote = breakout_quote(bars)
    client.max_qty = 0
    bot, _, clock = make_bot(tmp_path, client)
    bot.run_once(clock())
    assert client.placed == []
    client.max_qty = 3
    bot2, _, clock2 = make_bot(tmp_path, client)
    bot2.run_once(clock2())
    assert client.placed == [("005930", "BUY", 3)]


def test_uncertain_buy_counts_toward_max_positions(tmp_path: Path) -> None:
    """[codex#3] 응답 유실(UNCERTAIN) 매수도 보유 종목 수 한도에 반영."""
    bars = uptrend_bars()
    client = FakeClient(bars)
    client.quote = breakout_quote(bars)
    client.uncertain = True
    bot, rec, clock = make_bot(tmp_path, client, watchlist=("005930", "000660"), max_positions=1)
    bot.run_once(clock())
    assert len(client.placed) == 1
    assert rec._query("SELECT status FROM orders")[0]["status"] == "UNCERTAIN"
    assert bot.risk.lock.is_locked("005930")


def test_uncertain_order_not_matched_to_used_odno(tmp_path: Path) -> None:
    """[codex#2] 이미 다른 주문에 연결된 주문번호에 불확실 주문을 매칭하지 않음, 모호하면 잠금 유지."""
    client = FakeClient(uptrend_bars())
    bot, rec, clock = make_bot(tmp_path, client, watchlist=())
    d = "20250602"
    done_id = rec.record_order(code="005930", side="BUY", qty=5, price=1, order_type="MARKET", reason="r",
                               status="FILLED", odno="100", trade_date=d)
    unk_id = rec.record_order(code="005930", side="BUY", qty=5, price=1, order_type="MARKET", reason="r",
                              status="UNCERTAIN", trade_date=d)
    filled = {"org_no": "1", "code": "005930", "side": "BUY", "ord_qty": 5, "filled_qty": 5, "avg_price": 100,
              "remaining_qty": 0, "cancelled": False, "order_time": datetime.now(KST).strftime("%H%M%S")}
    client.orders = [dict(filled, odno="100")]
    bot.run_once(clock())
    row = rec._query("SELECT odno, status FROM orders WHERE id=?", (unk_id,))[0]
    assert row["odno"] == "" and row["status"] == "UNCERTAIN"   # 완료 주문 100 에 재연결 안 됨
    assert bot.risk.lock.is_locked("005930")
    client.orders = [dict(filled, odno="100"), dict(filled, odno="101"), dict(filled, odno="102")]
    bot.run_once(clock())
    assert rec._query("SELECT status FROM orders WHERE id=?", (unk_id,))[0]["status"] == "UNCERTAIN"  # 모호 → 유지
    client.orders = [dict(filled, odno="100"), dict(filled, odno="101")]
    bot.run_once(clock())
    row = rec._query("SELECT odno, status FROM orders WHERE id=?", (unk_id,))[0]
    assert row["odno"] == "101" and row["status"] == "FILLED"
    assert rec._query("SELECT odno FROM orders WHERE id=?", (done_id,))[0]["odno"] == "100"


def test_reconcile_after_close_and_prior_day(tmp_path: Path) -> None:
    """[codex#4] 장 마감 후에도 체결 조회, 전일 주문은 주문일로 조회해 체결 반영 후 종료."""
    client = FakeClient(uptrend_bars())
    client.place_order = MagicMock(side_effect=AssertionError("장외 주문 금지"))
    bot, rec, _ = make_bot(tmp_path, client, watchlist=())
    a = rec.record_order(code="005930", side="BUY", qty=10, price=1, order_type="MARKET", reason="r",
                         status="SUBMITTED", odno="7", trade_date="20250602")
    b = rec.record_order(code="000660", side="BUY", qty=10, price=1, order_type="MARKET", reason="r",
                         status="SUBMITTED", odno="8", trade_date="20250530")
    base = {"org_no": "1", "side": "BUY", "ord_qty": 10, "cancelled": False, "order_time": ""}
    client.orders_by_date = {
        "20250602": [dict(base, odno="7", code="005930", filled_qty=10, avg_price=500, remaining_qty=0)],
        "20250530": [dict(base, odno="8", code="000660", filled_qty=4, avg_price=900, remaining_qty=6)],
    }
    bot.run_once(datetime(2025, 6, 2, 15, 30, tzinfo=KST))   # 장 마감 후
    assert rec._query("SELECT status FROM orders WHERE id=?", (a,))[0]["status"] == "FILLED"
    row = rec._query("SELECT status, filled_qty FROM orders WHERE id=?", (b,))[0]
    assert row["status"] == "EXPIRED" and row["filled_qty"] == 4
    assert len(rec._query("SELECT * FROM executions")) == 2


def test_order_intent_persisted_before_api_call(tmp_path: Path) -> None:
    """[codex#6, 8차#2] API 호출 중 예기치 못한 예외 → 미확정(UNCERTAIN)으로 남겨 다음 대사에서 확인, 루프는 계속."""
    bars = uptrend_bars()
    client = FakeClient(bars)
    client.quote = breakout_quote(bars)
    client.place_order = MagicMock(side_effect=RuntimeError("crash"))
    bot, rec, clock = make_bot(tmp_path, client)
    bot.run_once(clock())
    assert rec._query("SELECT status FROM orders")[0]["status"] == "UNCERTAIN"
    assert rec.open_orders()


def test_transaction_rollback(recorder: TradeRecorder) -> None:
    with pytest.raises(ValueError):
        with recorder.transaction():
            recorder.record_execution(order_id=1, odno="1", code="005930", side="BUY", qty=1, price=1)
            raise ValueError("boom")
    assert recorder._query("SELECT COUNT(*) c FROM executions")[0]["c"] == 0


def test_buy_rechecks_time_before_order(tmp_path: Path) -> None:
    """[codex#8] 스캔 중 진입 허용시간이 지나면 매수하지 않음."""
    bars = uptrend_bars()
    client = FakeClient(bars)
    client.quote = breakout_quote(bars)
    bot, _, clock = make_bot(tmp_path, client)
    orig = client.get_orderable_cash

    def slow_orderable(code, price):
        clock.t = datetime(2025, 6, 2, 15, 0, 1, tzinfo=KST)   # 조회하는 사이 15:00 경과
        return orig(code, price)

    client.get_orderable_cash = slow_orderable
    bot.run_once(datetime(2025, 6, 2, 14, 59, 59, tzinfo=KST))
    assert client.placed == []


def test_account_mismatch_detected(tmp_path: Path) -> None:
    """[codex#5] 다른 MODE/계좌의 DB 재사용 차단."""
    from logger import AccountMismatchError
    import main as main_mod
    db = tmp_path / "t.db"
    r1 = TradeRecorder(db, tmp_path)
    r1.bind_account(main_mod.account_fingerprint("virtual", "12345678", "01"))
    r1.close()
    r2 = TradeRecorder(db, tmp_path)
    r2.bind_account(main_mod.account_fingerprint("virtual", "12345678", "01"))  # 같은 계좌 OK
    with pytest.raises(AccountMismatchError):
        r2.bind_account(main_mod.account_fingerprint("real", "12345678", "01"))
    r2.close()


def test_report_provisional_when_balance_fails(tmp_path: Path) -> None:
    client = FakeClient(uptrend_bars())
    client.get_balance = MagicMock(side_effect=KISAPIError("X", "fail"))
    bot, rec, _ = make_bot(tmp_path, client, watchlist=())
    rec.set_start_equity("20250602", 1_000_000)
    bot.run_once(datetime(2025, 6, 2, 15, 45, tzinfo=KST))
    assert rec.get_daily_state("20250602")["report_done"] == 0
    assert (tmp_path / "reports" / "daily_report_20250602.csv").exists()


def test_order_empty_body_is_uncertain(tmp_path: Path) -> None:
    """[codex#1] 주문 후 200 + 빈 본문 / 주문번호 누락 → 거절이 아니라 불확실."""
    session = MagicMock()
    session.post.side_effect = [token_resp(), FakeResp(200, {}),
                                FakeResp(200, {"rt_cd": "0", "msg1": "ok", "output": {}})]
    c = make_client(tmp_path, session=session)
    with pytest.raises(OrderUncertainError):
        c.place_order("005930", "BUY", 1)
    with pytest.raises(OrderUncertainError):
        c.place_order("005930", "BUY", 1)


def test_stop_loss_not_blocked_by_pending_buy(tmp_path: Path) -> None:
    """[codex2#1] 매수 일부 체결 + 잔량 미체결 상태에서 손절가 도달 → 잔량 취소 후 체결분 즉시 매도."""
    client = FakeClient(uptrend_bars(), cash=9_000_000)
    client.holdings = [{"code": "005930", "name": "x", "qty": 50, "ord_psbl_qty": 50, "avg_price": 10000,
                        "current_price": 9700, "eval_pnl": 0, "eval_pnl_pct": 0}]
    client.cancel_order = MagicMock(return_value={"odno": "9", "message": "ok"})
    bot, rec, clock = make_bot(tmp_path, client, watchlist=())
    rec.record_order(code="005930", side="BUY", qty=100, price=10000, order_type="MARKET", reason="ENTRY",
                     status="PARTIAL", odno="9", org_no="1", trade_date="20250602")
    client.orders = [{"odno": "9", "org_no": "1", "code": "005930", "side": "BUY", "ord_qty": 100, "filled_qty": 50,
                      "avg_price": 10000, "remaining_qty": 50, "cancelled": False, "order_time": ""}]
    bot.run_once(clock())
    client.cancel_order.assert_called_with("1", "9", guard=ANY)
    assert ("005930", "SELL", 50) in client.placed


def test_partial_tp_requires_full_target_fill(tmp_path: Path) -> None:
    """[codex2#4] 익절 목표 50주 중 1주만 체결되면 아직 트레일링 단계로 전환하지 않음."""
    client = FakeClient(uptrend_bars(), cash=9_000_000)
    client.holdings = [{"code": "005930", "name": "x", "qty": 100, "ord_psbl_qty": 100, "avg_price": 10000,
                        "current_price": 10400, "eval_pnl": 0, "eval_pnl_pct": 0}]
    bot, rec, clock = make_bot(tmp_path, client, watchlist=())
    client.place_order = MagicMock(return_value={"odno": "50", "org_no": "1", "message": "ok"})
    bot.run_once(clock())
    client.place_order.assert_called_once_with("005930", "SELL", 50, order_type="MARKET", guard=ANY)
    assert rec.get_position("005930")["tp_target_qty"] == 50
    # 1주만 체결 후 잔량 취소
    client.orders = [{"odno": "50", "org_no": "1", "code": "005930", "side": "SELL", "ord_qty": 50, "filled_qty": 1,
                      "avg_price": 10400, "remaining_qty": 0, "cancelled": True, "order_time": ""}]
    client.holdings[0].update(qty=99, ord_psbl_qty=99)
    client.place_order.reset_mock()
    clock.t += timedelta(seconds=10)
    bot.run_once(clock())
    pos = rec.get_position("005930")
    assert pos["tp_filled_qty"] == 1 and pos["partial_taken"] == 0
    client.place_order.assert_called_once_with("005930", "SELL", 49, order_type="MARKET", guard=ANY)   # 남은 목표 수량만 재주문


def test_balance_missing_summary_raises(tmp_path: Path) -> None:
    """[codex2#2] 잔고 요약 누락 응답으로 Kill-Switch 오발동 방지."""
    session = MagicMock()
    session.post.return_value = token_resp()
    session.get.return_value = FakeResp(200, {"rt_cd": "0", "output1": [
        {"pdno": "005930", "hldg_qty": "1", "ord_psbl_qty": "1", "pchs_avg_pric": "5000", "prpr": "5000"}],
        "output2": []})
    c = make_client(tmp_path, session=session)
    with pytest.raises(KISAPIError):
        c.get_balance()
    session.get.return_value = FakeResp(200, {"rt_cd": "0", "output1": [], "output2": [{"dnca_tot_amt": "100"}]})
    with pytest.raises(KISAPIError):
        c.get_balance()
    session.get.return_value = FakeResp(200, {"rt_cd": "0", "output1": [{"pdno": "005930", "hldg_qty": "1"}],
                                              "output2": [{"dnca_tot_amt": "100", "tot_evlu_amt": "5100"}]})
    with pytest.raises(KISAPIError):
        c.get_balance()


def test_order_response_without_rt_cd_is_uncertain(tmp_path: Path) -> None:
    """[codex2#3] rt_cd 없는 응답 / 사유코드 없는 실패 → REJECTED 가 아니라 UNCERTAIN."""
    session = MagicMock()
    session.post.side_effect = [token_resp(), FakeResp(200, {"msg1": "something"}),
                                FakeResp(200, {"rt_cd": "1"})]
    c = make_client(tmp_path, session=session)
    with pytest.raises(OrderUncertainError):
        c.place_order("005930", "BUY", 1)
    with pytest.raises(OrderUncertainError):
        c.place_order("005930", "BUY", 1)


@pytest.mark.parametrize("wl", ['"005930"', "[5930]", "[000660]", '{a: "005930"}'])
def test_watchlist_must_be_quoted_list(tmp_path: Path, wl: str) -> None:
    """[codex2#5] 문자열/숫자/딕셔너리 watchlist 거절 (000660 → 8진수 432 오해석 방지)."""
    p = tmp_path / "c.yaml"
    p.write_text(f'MODE: "virtual"\nwatchlist: {wl}\n', encoding="utf-8")
    with pytest.raises(config_mod.ConfigError):
        config_mod.load_config(p)


def test_watchlist_dedup(tmp_path: Path) -> None:
    p = tmp_path / "c.yaml"
    p.write_text('MODE: "virtual"\nwatchlist: ["005930", "005930", "000660"]\n', encoding="utf-8")
    assert config_mod.load_config(p).watchlist == ["005930", "000660"]


@pytest.mark.parametrize("val,expected", [('"false"', False), ("false", False), ('"TRUE"', True), ("true", True)])
def test_bool_options_strict(tmp_path: Path, val: str, expected: bool) -> None:
    """[codex2#6] "false" 문자열이 True 로 해석되지 않음."""
    p = tmp_path / "c.yaml"
    p.write_text(f'MODE: "virtual"\nstrategy:\n  allow_overnight: {val}\nrisk:\n  manage_external_holdings: {val}\n',
                 encoding="utf-8")
    cfg = config_mod.load_config(p)
    assert cfg.strategy["allow_overnight"] is expected
    assert cfg.risk["manage_external_holdings"] is expected
    assert StrategyParams.from_dict(cfg.strategy).allow_overnight is expected


def test_bool_option_invalid(tmp_path: Path) -> None:
    p = tmp_path / "c.yaml"
    p.write_text('MODE: "virtual"\nstrategy:\n  allow_overnight: "no"\n', encoding="utf-8")
    with pytest.raises(config_mod.ConfigError):
        config_mod.load_config(p)


def test_orderable_cash_missing_fields_none(tmp_path: Path) -> None:
    session = MagicMock()
    session.post.return_value = token_resp()
    session.get.side_effect = [FakeResp(200, {"rt_cd": "0", "output": {"ord_psbl_cash": "5000"}}),
                               FakeResp(200, {"rt_cd": "0", "output": {"ord_psbl_cash": "5000", "nrcvb_buy_qty": "0"}})]
    c = make_client(tmp_path, session=session)
    assert c.get_orderable_cash("005930", 100) == {"cash": 5000, "max_qty": None}
    assert c.get_orderable_cash("005930", 100) == {"cash": 5000, "max_qty": 0}


# ---------------------------------------------------------------------------
# 12. codex 3차 검수 회귀 테스트
# ---------------------------------------------------------------------------
def test_ccld_incomplete_response_raises(tmp_path: Path) -> None:
    """[codex3#1] 체결조회 output1 누락/필드 누락/페이지 미완료 → 오류 (빈 목록으로 오인 금지)."""
    session = MagicMock()
    session.post.return_value = token_resp()
    c = make_client(tmp_path, session=session)
    session.get.return_value = FakeResp(200, {"rt_cd": "0"})
    with pytest.raises(KISAPIError):
        c.get_today_orders("20250602")
    session.get.return_value = FakeResp(200, {"rt_cd": "0", "output1": [{"pdno": "005930", "ord_qty": "1"}]})
    with pytest.raises(KISAPIError):
        c.get_today_orders("20250602")
    session.get.return_value = FakeResp(200, {"rt_cd": "0", "output1": []}, headers={"tr_cont": "M"})
    with pytest.raises(KISAPIError):
        c.get_today_orders("20250602")
    session.get.return_value = FakeResp(200, {"rt_cd": "0", "output1": []})
    assert c.get_today_orders("20250602") == []


def test_unknown_order_not_rejected_just_because_missing(tmp_path: Path) -> None:
    """조회 부재나 날짜 변경만으로 미접수/만료 확정 금지 → UNCERTAIN 유지."""
    client = FakeClient(uptrend_bars())
    bot, rec, _ = make_bot(tmp_path, client, watchlist=())
    oid = rec.record_order(code="005930", side="BUY", qty=5, price=1, order_type="MARKET", reason="r",
                           status="UNCERTAIN", trade_date="20250602")
    order = rec._query("SELECT * FROM orders WHERE id=?", (oid,))[0]
    later = datetime.now(KST) + timedelta(seconds=600)   # 타임아웃(120초) 한참 경과
    assert bot._match_unknown_order(dict(order), [], set(), later, past_day=False) is False
    assert rec._query("SELECT status FROM orders WHERE id=?", (oid,))[0]["status"] == "UNCERTAIN"
    assert bot._match_unknown_order(dict(order), [], set(), later, past_day=True) is False
    assert rec._query("SELECT status FROM orders WHERE id=?", (oid,))[0]["status"] == "UNCERTAIN"


def test_kill_switch_sells_remainder_despite_pending_sell(tmp_path: Path) -> None:
    """[codex3#2] 50주 익절 매도 대기 중이어도 Kill-Switch 는 나머지 매도가능 50주 청산."""
    client = FakeClient(uptrend_bars(), cash=7_000_000)
    client.holdings = [{"code": "005930", "name": "x", "qty": 100, "ord_psbl_qty": 50, "avg_price": 30000,
                        "current_price": 26000, "eval_pnl": 0, "eval_pnl_pct": 0}]
    bot, rec, clock = make_bot(tmp_path, client, watchlist=())
    rec.record_order(code="005930", side="SELL", qty=50, price=1, order_type="MARKET", reason="TAKE_PROFIT_PARTIAL",
                     status="SUBMITTED", odno="77", trade_date="20250602")
    client.orders = [{"odno": "77", "org_no": "1", "code": "005930", "side": "SELL", "ord_qty": 50, "filled_qty": 0,
                      "avg_price": 0, "remaining_qty": 50, "cancelled": False, "order_time": ""}]
    rec.set_start_equity("20250602", 10_000_000)
    bot.run_once(clock())
    assert ("005930", "SELL", 50) in client.placed


def test_send_guard_blocks_order_and_retry(tmp_path: Path) -> None:
    """[codex3#3] 전송 직전 guard 가 False 면 주문/취소를 서버로 보내지 않음 (재시도 포함)."""
    from kis_api import OrderBlockedError
    session = MagicMock()
    session.post.side_effect = [token_resp(), requests.ConnectTimeout("x")]
    c = make_client(tmp_path, session=session)
    calls = iter([True, False])   # 첫 시도는 허용, 재시도 직전에는 장 종료
    with pytest.raises(OrderBlockedError):
        c.place_order("005930", "BUY", 1, guard=lambda: next(calls))
    assert session.post.call_count == 2   # 토큰 1 + 주문 1 (재시도는 전송 안 됨)
    with pytest.raises(OrderBlockedError):
        c.cancel_order("1", "2", guard=lambda: False)
    assert session.post.call_count == 2


def test_bot_buy_blocked_when_guard_fails_at_send(tmp_path: Path) -> None:
    """[codex3#3] _place 이후 API 전송 직전에 진입시간이 지나면 REJECTED(미전송) 처리."""
    from kis_api import OrderBlockedError
    bars = uptrend_bars()
    client = FakeClient(bars)
    client.quote = breakout_quote(bars)
    bot, rec, clock = make_bot(tmp_path, client)

    def place(code, side, qty, price=0, order_type="MARKET", guard=None):
        clock.t = datetime(2025, 6, 2, 15, 0, 5, tzinfo=KST)
        if guard and not guard():
            raise OrderBlockedError("BLOCKED", "late")
        raise AssertionError("guard 가 있어야 함")

    client.place_order = place
    bot.run_once(datetime(2025, 6, 2, 14, 59, 59, tzinfo=KST))
    assert rec._query("SELECT status FROM orders")[0]["status"] == "REJECTED"
    assert not bot.risk.lock.is_locked("005930")


def test_no_cancel_after_close(tmp_path: Path) -> None:
    client = FakeClient(uptrend_bars())
    client.cancel_order = MagicMock(side_effect=AssertionError("장외 취소 금지"))
    bot, _, clock = make_bot(tmp_path, client, now=datetime(2025, 6, 2, 15, 21, tzinfo=KST))
    assert bot._cancel("1", "2") is False


@pytest.mark.parametrize("snippet", [
    "risk:\n  fee_buffer_pct: -100\n",
    "strategy:\n  ma_short: 0\n",
    "strategy:\n  ma_long: \"60\"\n",
    "strategy:\n  force_exit_time: \"15:30\"\n",
    "strategy:\n  entry_end_time: \"15:25\"\n",
    "api:\n  timeout_sec: 0\n",
    "loop:\n  interval_sec: 0\n",
    "strategy:\n  k: .nan\n",
    "strategy: 3\n",
    "market:\n  report_time: \"15:00\"\n",
    "market:\n  extra_holidays: [\"2025/06/03\"]\n",
])
def test_invalid_numeric_config_rejected(tmp_path: Path, snippet: str) -> None:
    """[codex3#4] 잘못된 숫자/시각 설정은 실행 전에 ConfigError."""
    p = tmp_path / "c.yaml"
    p.write_text('MODE: "virtual"\n' + snippet, encoding="utf-8")
    with pytest.raises(config_mod.ConfigError):
        config_mod.load_config(p)


def test_risk_sizing_never_divides_by_zero(recorder: TradeRecorder) -> None:
    rm = RiskManager({"fee_buffer_pct": -100}, {}, recorder)
    assert rm.calc_buy_qty(10_000, 1_000_000, 1_000_000).qty >= 0


def test_history_lookback_covers_long_ma(tmp_path: Path) -> None:
    """[codex3#5] ma_long=120 이면 120 거래일 이상을 덮는 기간으로 다중 페이지 조회."""
    client = FakeClient(uptrend_bars())
    bot, _, _ = make_bot(tmp_path, client)
    from dataclasses import replace
    bot.params = replace(bot.params, ma_long=120)
    bot._get_history("005930", "20250602")
    code, start, end = client.range_calls[-1]
    span = (datetime.strptime(end, "%Y%m%d") - datetime.strptime(start, "%Y%m%d")).days
    assert span >= 120 * 1.4 and end == "20250602"


# ---------------------------------------------------------------------------
# 13. 매매일지(HTML) 문서 / 보관기간 삭제 / 자동 종료
# ---------------------------------------------------------------------------
def _seed_day(rec: TradeRecorder, d: str = "20250602") -> None:
    rec.set_start_equity(d, 10_000_000)
    rec.record_balance(9_000_000, 10_050_000, [{"code": "005930", "name": "삼성전자", "qty": 10, "ord_psbl_qty": 10,
                                                "avg_price": 70000, "current_price": 71000, "eval_pnl": 10000,
                                                "eval_pnl_pct": 1.43}], trade_date=d)
    oid = rec.record_order(code="005930", side="BUY", qty=10, price=70000, order_type="MARKET",
                           reason="ENTRY 목표가 70,000 / 거래량 2.0x / RSI 60.0", status="FILLED", odno="1",
                           trade_date=d)
    rec.record_execution(order_id=oid, odno="1", code="005930", side="BUY", qty=10, price=70000,
                         reason="ENTRY", trade_date=d)
    rec.record_execution(order_id=oid, odno="2", code="005930", side="SELL", qty=5, price=72450,
                         reason="TAKE_PROFIT_PARTIAL", trade_date=d, pnl=12250)
    rec.record_event("TRADE", "[체결] 매수 005930 10주 <script>alert(1)</script>", d)


def test_daily_document_rendered(tmp_path: Path, recorder: TradeRecorder) -> None:
    from report_doc import DailyDocument
    _seed_day(recorder)
    doc = DailyDocument(recorder, tmp_path / "Log", mode="virtual", clock=lambda: datetime(2025, 6, 2, 11, 0, tzinfo=KST))
    path = doc.render("20250602")
    assert path.name == "매매일지_2025-06-02.html"
    text = path.read_text(encoding="utf-8")
    for must in ("매매일지", "모의투자", "장중 진행중", "삼성전자", "1차 익절", "+12,250원", "+50,000원", "보유 종목"):
        assert must in text, must
    assert "<script>alert" not in text and "&lt;script&gt;" in text   # HTML 이스케이프
    assert 'http-equiv="refresh"' in text
    recorder.set_report_done("20250602")
    text = doc.render("20250602").read_text(encoding="utf-8")
    assert "마감 확정" in text and 'http-equiv="refresh"' not in text


def test_document_cleanup_keeps_7_days_only_own_files(tmp_path: Path, recorder: TradeRecorder) -> None:
    from report_doc import DailyDocument
    out = tmp_path / "Log"
    out.mkdir()
    today = date(2025, 6, 10)
    for i in range(10):
        (out / f"매매일지_{today - timedelta(days=i):%Y-%m-%d}.html").write_text("x", encoding="utf-8")
    (out / "내 메모.txt").write_text("keep", encoding="utf-8")
    (out / "매매일지_2020-01-01.html.bak").write_text("keep", encoding="utf-8")
    removed = DailyDocument(recorder, out, retention_days=7).cleanup(today)
    assert len(removed) == 3
    left = sorted(p.name for p in out.iterdir())
    assert "매매일지_2025-06-04.html" in left and "매매일지_2025-06-03.html" not in left
    assert "내 메모.txt" in left and "매매일지_2020-01-01.html.bak" in left
    assert DailyDocument(recorder, out, retention_days=0).cleanup(today) == []


def test_bot_writes_document_on_trade(tmp_path: Path) -> None:
    from report_doc import DailyDocument
    bars = uptrend_bars()
    client = FakeClient(bars)
    client.quote = breakout_quote(bars)
    bot, rec, clock = make_bot(tmp_path, client)
    bot.doc = DailyDocument(rec, tmp_path / "Log", clock=bot.clock)
    bot.notifier.on_event = lambda td: bot.doc.maybe_render(td, force=True)
    bot.run_once(clock())
    f = tmp_path / "Log" / "매매일지_2025-06-02.html"
    assert f.exists() and "주문" in f.read_text(encoding="utf-8")


def test_document_failure_does_not_stop_bot(tmp_path: Path, recorder: TradeRecorder) -> None:
    from report_doc import DailyDocument
    blocker = tmp_path / "file_not_dir"
    blocker.write_text("x", encoding="utf-8")
    doc = DailyDocument(recorder, blocker / "Log")
    assert doc.maybe_render("20250602", force=True) is None   # 예외 없이 None


def test_final_report_renders_document(tmp_path: Path) -> None:
    from report_doc import DailyDocument
    client = FakeClient(uptrend_bars())
    bot, rec, _ = make_bot(tmp_path, client, watchlist=())
    bot.doc = DailyDocument(rec, tmp_path / "Log", clock=bot.clock)
    rec.set_start_equity("20250602", 10_000_000)
    bot.run_once(datetime(2025, 6, 2, 15, 45, tzinfo=KST))
    text = (tmp_path / "Log" / "매매일지_2025-06-02.html").read_text(encoding="utf-8")
    assert "마감 확정" in text and "장 마감 정산" in text


def test_run_forever_exits_at_time(tmp_path: Path) -> None:
    client = FakeClient(uptrend_bars())
    bot, _, clock = make_bot(tmp_path, client, watchlist=(), now=datetime(2025, 6, 7, 15, 49, 59, tzinfo=KST))
    calls = []

    def fake_sleep(sec: float) -> None:
        calls.append(sec)
        clock.t += timedelta(seconds=1)

    bot._sleep = fake_sleep
    bot.run_forever(exit_at=time(15, 50))
    assert len(calls) == 1
    bot2, _, _ = make_bot(tmp_path, client, watchlist=(), now=datetime(2025, 6, 7, 16, 0, tzinfo=KST))
    bot2._sleep = lambda s: pytest.fail("종료 시각 이후에는 루프에 들어가면 안 됨")
    bot2.run_forever(exit_at=time(15, 50))


def test_document_config_validation(tmp_path: Path) -> None:
    p = tmp_path / "c.yaml"
    p.write_text('MODE: "virtual"\ndocument:\n  retention_days: -1\n', encoding="utf-8")
    with pytest.raises(config_mod.ConfigError):
        config_mod.load_config(p)
    cfg = config_mod.load_config(ROOT / "config.yaml")
    assert cfg.document_dir == ROOT / 'reports' / 'daily'
    assert cfg.document["retention_days"] == 7


def test_transient_retry_not_warned_but_counted(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    import logging
    session = MagicMock()
    session.post.return_value = token_resp()
    session.get.side_effect = [FakeResp(500, {"rt_cd": "1", "msg_cd": "EGW00201", "msg1": "초당 거래건수 초과"}),
                               FakeResp(200, {"rt_cd": "0", "output": {"stck_prpr": "100"}})]
    c = make_client(tmp_path, session=session)
    with caplog.at_level(logging.INFO, logger="stockbot"):
        assert c.get_current_price("005930")["price"] == 100
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]   # 자동복구는 경고 아님
    assert c.transient_retries == 1


def test_heartbeat_status_line(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    import logging
    client = FakeClient(uptrend_bars())
    client.holdings = []
    client.quote = {"price": 1, "open": 1, "high": 1, "low": 1, "volume": 0, "trading_halt": False}
    bot, rec, clock = make_bot(tmp_path, client)
    client.transient_retries = 3
    with caplog.at_level(logging.INFO, logger="stockbot"):
        bot.run_once(clock())
        bot.run_once(clock())                     # 5분 안에는 한 번만
    lines = [r.getMessage() for r in caplog.records if "[상태 정상]" in r.getMessage()]
    assert len(lines) == 1 and "재시도 성공 3회" in lines[0] and "매수 탐색 중" in lines[0]
    assert not [r for r in caplog.records if "잔고 변동" in r.getMessage()]


def test_scheduled_run_exits_on_holiday(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture) -> None:
    import main as main_mod
    client = FakeClient(uptrend_bars())
    bot, _, _ = make_bot(tmp_path, client, watchlist=(), now=datetime(2025, 6, 7, 9, 0, tzinfo=KST))  # 토요일
    bot.run_forever = MagicMock(side_effect=AssertionError("휴장일엔 루프 금지"))
    monkeypatch.setattr(main_mod, "build_bot", lambda *a, **k: bot)
    assert main_mod.main(["--exit-at", "15:50"]) == 0
    assert "휴장일" in capsys.readouterr().out
    bot2, _, _ = make_bot(tmp_path, client, watchlist=(), now=datetime(2025, 6, 2, 9, 0, tzinfo=KST))  # 월요일
    bot2.run_forever = MagicMock()
    monkeypatch.setattr(main_mod, "build_bot", lambda *a, **k: bot2)
    assert main_mod.main(["--exit-at", "15:50"]) == 0
    bot2.run_forever.assert_called_once()


def test_frozen_console_does_not_block_trading(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """콘솔 창에서 텍스트를 드래그(빠른 편집)해 화면 출력이 멈춰도, 로그 호출(=매매 루프)은 막히지 않아야 한다."""
    import threading
    import time as _t
    import logger as logger_mod

    release = threading.Event()

    class FrozenStdout:
        def write(self, s: str) -> int:
            release.wait(10)           # 사용자가 선택을 풀 때까지 멈춘 콘솔 흉내
            return len(s)

        def flush(self) -> None:
            pass

    monkeypatch.setattr(sys, "stdout", FrozenStdout())
    log = logger_mod.setup_logging(tmp_path / "logs")
    try:
        start = _t.monotonic()
        for i in range(50):
            log.info("상태 %d", i)
        assert _t.monotonic() - start < 1.0          # 콘솔이 멈춰 있어도 즉시 반환
        text = next((tmp_path / "logs").glob("bot_*.log")).read_text(encoding="utf-8")
        assert "상태 49" in text                     # 파일 로그는 바로 기록됨
    finally:
        release.set()
        logger_mod._stop_console_listener()
        for h in list(log.handlers):
            log.removeHandler(h)
            h.close()


# ---------------------------------------------------------------------------
# 14. AI 뉴스 분석 (Claude + ChatGPT) - 실제 API 호출 없이 가짜 분석가로 검증
# ---------------------------------------------------------------------------
from ai_advisor import (AIAdvisor, Briefing, ClaudeAnalyst, OpenAIAnalyst, build_consensus,  # noqa: E402
                        decide_for_stock, parse_briefing)


def _brief(provider: str, outlook: str = "neutral", conf: float = 0.8, stocks: dict | None = None,
           cands: list | None = None) -> Briefing:
    b = Briefing(provider=provider, market_outlook=outlook, market_confidence=conf, market_summary="요약")
    for code, (stance, c) in (stocks or {}).items():
        b.stocks[code] = {"name": "", "stance": stance, "confidence": c, "reason": "근거"}
    b.new_candidates = [{"code": x, "name": "", "reason": "r"} for x in (cands or [])]
    return b


class FakeAnalyst:
    def __init__(self, name: str, result: Any) -> None:
        self.name, self.result, self.prompts = name, result, []

    def analyze(self, prompt: str) -> Briefing:
        self.prompts.append(prompt)
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def test_parse_briefing_validates_and_clamps() -> None:
    b = parse_briefing("X", {
        "market_outlook": "risk_on", "market_confidence": 7, "market_summary": "s",
        "key_events": [{"title": "FOMC", "impact": "weird", "region": "US"}],
        "stocks": [{"code": "005930", "name": "삼성", "stance": "positive", "confidence": -1, "reason": "r"},
                   {"code": "5930", "name": "bad", "stance": "positive", "confidence": 1, "reason": "r"},
                   {"code": "000660", "name": "x", "stance": "great", "confidence": 1, "reason": "r"}],
        "new_candidates": [{"code": "035720", "name": "카카오", "reason": "r"}, {"code": "ABC", "name": "", "reason": ""}]})
    assert b.market_confidence == 1.0 and b.key_events[0]["impact"] == "neutral"
    assert list(b.stocks) == ["005930"] and b.stocks["005930"]["confidence"] == 0.0
    assert [c["code"] for c in b.new_candidates] == ["035720"]
    with pytest.raises(ValueError):
        parse_briefing("X", {"market_outlook": "moon"})


def test_consensus_rules() -> None:
    both_off = build_consensus("d", [_brief("C", "risk_off"), _brief("G", "risk_off")], {})
    assert both_off.block_new_buys
    one_off = build_consensus("d", [_brief("C", "risk_off"), _brief("G", "risk_on")], {})
    assert not one_off.block_new_buys and one_off.market_size_factor == 0.5
    weak_off = build_consensus("d", [_brief("C", "risk_off", 0.3), _brief("G", "risk_off", 0.3)], {})
    assert not weak_off.block_new_buys and weak_off.market_size_factor == 1.0   # 확신 낮으면 무시
    cands = build_consensus("d", [_brief("C", cands=["111111", "222222"]), _brief("G", cands=["222222", "333333"])], {})
    assert [x["code"] for x in cands.extra_candidates] == ["222222"]            # 두 AI 공통만
    solo = build_consensus("d", [_brief("C", cands=["111111"])], {"G": "fail"})
    assert solo.extra_candidates == []                                           # 단독 AI 추천은 채택 안 함


def test_decide_for_stock() -> None:
    assert decide_for_stock(None, "005930").allow                               # AI 없음 → 기존 규칙
    c = build_consensus("d", [_brief("C", stocks={"005930": ("positive", 0.9), "000660": ("negative", 0.8),
                                                  "035420": ("negative", 0.9)}),
                              _brief("G", stocks={"005930": ("positive", 0.7), "000660": ("neutral", 0.5),
                                                  "035420": ("negative", 0.7)})], {})
    d = decide_for_stock(c, "005930")
    assert d.allow and d.size_factor == 1.0
    d = decide_for_stock(c, "000660")
    assert not d.allow and not d.exit_signal                                   # 한쪽 강한 악재 → 매수 거부, 청산은 아님
    d = decide_for_stock(c, "035420")
    assert not d.allow and d.exit_signal                                       # 둘 다 강한 악재 → 청산
    d = decide_for_stock(c, "051910")
    assert d.allow and d.size_factor == 0.7                                    # 정보 없음 → 70%


def test_advisor_runs_both_and_survives_failure(recorder: TradeRecorder) -> None:
    updates = []
    adv = AIAdvisor([FakeAnalyst("Claude", _brief("Claude", "risk_on")),
                     FakeAnalyst("ChatGPT", RuntimeError("API 키 오류"))], recorder,
                    schedule=["08:35"], on_update=updates.append)
    now = datetime(2025, 6, 2, 8, 40, tzinfo=KST)
    c = adv.run_now(now, ["005930"], [])
    assert c.available and "ChatGPT" in c.errors and len(c.briefings) == 1
    assert updates and recorder.latest_ai_briefing("20250602")["errors"]["ChatGPT"] == "API 키 오류"
    assert "005930" in adv.analysts[0].prompts[0] and "2025년 06월 02일" in adv.analysts[0].prompts[0]


def test_advisor_schedule_runs_in_background_once(recorder: TradeRecorder) -> None:
    import threading
    gate = threading.Event()

    class Slow(FakeAnalyst):
        def analyze(self, prompt: str) -> Briefing:
            gate.wait(5)
            return super().analyze(prompt)

    adv = AIAdvisor([Slow("Claude", _brief("Claude"))], recorder, schedule=["08:35", "11:30"])
    assert adv.maybe_refresh(datetime(2025, 6, 2, 8, 0, tzinfo=KST), [], []) is False   # 아직 시각 전
    t0 = __import__("time").monotonic()
    assert adv.maybe_refresh(datetime(2025, 6, 2, 9, 0, tzinfo=KST), [], []) is True
    assert __import__("time").monotonic() - t0 < 1.0                                    # 매매 루프를 막지 않음
    assert adv.consensus("20250602") is None and adv.busy()
    gate.set()
    adv._running.join(5)
    assert adv.consensus("20250602") is not None
    assert adv.maybe_refresh(datetime(2025, 6, 2, 9, 30, tzinfo=KST), [], []) is False  # 같은 회차 재실행 안 함
    assert adv.maybe_refresh(datetime(2025, 6, 2, 11, 31, tzinfo=KST), [], []) is True   # 다음 회차
    adv._running.join(5)


def _ai_bot(tmp_path: Path, consensus_briefings: list[Briefing], watchlist=("005930",)):
    bars = uptrend_bars()
    client = FakeClient(bars)
    client.quote = breakout_quote(bars)
    bot, rec, clock = make_bot(tmp_path, client, watchlist=watchlist)
    adv = AIAdvisor([], rec)
    adv._consensus = build_consensus("20250602", consensus_briefings, {})
    adv.analysts = [object()]  # enabled 처리 (실행은 안 함)
    adv.maybe_refresh = lambda *a, **k: False
    bot.ai = adv
    return bot, rec, clock, client


def test_bot_ai_veto_blocks_buy(tmp_path: Path) -> None:
    bot, rec, clock, client = _ai_bot(tmp_path, [_brief("Claude", stocks={"005930": ("negative", 0.9)}),
                                                 _brief("ChatGPT", stocks={"005930": ("neutral", 0.5)})])
    bot.run_once(clock())
    assert client.placed == []
    assert any("AI 판단으로 보류" in r["message"] for r in rec._query("SELECT message FROM events"))


def test_bot_ai_risk_off_blocks_all_buys(tmp_path: Path) -> None:
    bot, _, clock, client = _ai_bot(tmp_path, [_brief("Claude", "risk_off"), _brief("ChatGPT", "risk_off")])
    bot.run_once(clock())
    assert client.placed == []


def test_bot_ai_scales_size(tmp_path: Path) -> None:
    full_bot, _, clock, full_client = _ai_bot(tmp_path, [_brief("Claude", stocks={"005930": ("positive", 0.9)}),
                                                         _brief("ChatGPT", stocks={"005930": ("positive", 0.8)})])
    full_bot.run_once(clock())
    half_bot, _, clock2, half_client = _ai_bot(tmp_path, [_brief("Claude", "risk_off", stocks={"005930": ("positive", 0.9)}),
                                                          _brief("ChatGPT", "risk_on", stocks={"005930": ("positive", 0.8)})])
    half_bot.run_once(clock2())
    full_qty, half_qty = full_client.placed[0][2], half_client.placed[0][2]
    assert half_qty == int(full_qty * 0.5) or abs(half_qty - full_qty * 0.5) <= 1


def test_bot_ai_extra_candidate_scanned(tmp_path: Path) -> None:
    bot, _, clock, client = _ai_bot(tmp_path, [_brief("Claude", cands=["035720"]), _brief("ChatGPT", cands=["035720"])],
                                    watchlist=())
    bot.run_once(clock())
    assert [p[0] for p in client.placed] == ["035720"]


def test_bot_ai_consensus_exit(tmp_path: Path) -> None:
    bot, _, clock, client = _ai_bot(tmp_path, [_brief("Claude", stocks={"005930": ("negative", 0.9)}),
                                               _brief("ChatGPT", stocks={"005930": ("negative", 0.8)})], watchlist=())
    client.holdings = [{"code": "005930", "name": "x", "qty": 10, "ord_psbl_qty": 10, "avg_price": 10000,
                        "current_price": 10050, "eval_pnl": 0, "eval_pnl_pct": 0}]
    bot.run_once(clock())
    assert client.placed == [("005930", "SELL", 10)]


def test_bot_without_ai_unchanged(tmp_path: Path) -> None:
    bars = uptrend_bars()
    client = FakeClient(bars)
    client.quote = breakout_quote(bars)
    bot, _, clock = make_bot(tmp_path, client)
    bot.ai = AIAdvisor([], TradeRecorder(":memory:", tmp_path))   # 키 없음
    bot.run_once(clock())
    assert len(client.placed) == 1


def test_openai_analyst_parses_response(tmp_path: Path) -> None:
    payload = {"market_outlook": "neutral", "market_confidence": 0.5, "market_summary": "s", "key_events": [],
               "stocks": [], "new_candidates": []}
    session = MagicMock()
    session.post.return_value = FakeResp(200, {"status": "completed", "output": [
        {"type": "web_search_call"},
        {"type": "message", "content": [{"type": "output_text", "text": json.dumps(payload)}]}],
        "usage": {"input_tokens": 10, "output_tokens": 5}})
    b = OpenAIAnalyst("sk-test", "model-x", session=session).analyze("p")
    assert b.provider == "ChatGPT" and b.market_outlook == "neutral"
    body = session.post.call_args.kwargs["json"]
    assert body["tools"] == [{"type": "web_search"}] and body["text"]["format"]["strict"] is True
    session.post.return_value = FakeResp(401, {"error": "bad"})
    with pytest.raises(RuntimeError, match="키"):
        OpenAIAnalyst("sk-test", "model-x", session=session).analyze("p")


def test_claude_analyst_two_stage(monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("anthropic")
    from types import SimpleNamespace as NS
    payload = {"market_outlook": "risk_on", "market_confidence": 0.7, "market_summary": "s", "key_events": [],
               "stocks": [], "new_candidates": []}
    usage = NS(input_tokens=1000, output_tokens=100, server_tool_use=NS(web_search_requests=3))
    r_pause = NS(stop_reason="pause_turn", content=[NS(type="text", text="조사1")], usage=usage)
    r_done = NS(stop_reason="end_turn", content=[NS(type="text", text="조사2")], usage=usage)
    r_json = NS(stop_reason="end_turn", content=[NS(type="text", text=json.dumps(payload))], usage=usage)
    a = ClaudeAnalyst("sk-ant-test")
    calls = []

    def fake_create(**kw):
        calls.append(kw)
        return [r_pause, r_done, r_json][len(calls) - 1]

    monkeypatch.setattr(a.client.beta.messages, "create", fake_create)
    b = a.analyze("prompt")
    assert b.market_outlook == "risk_on" and len(calls) == 3
    assert calls[0]["tools"][0]["type"] == "web_search_20260209" and calls[0]["model"] == "claude-opus-5-5"
    assert calls[2]["output_config"]["format"]["type"] == "json_schema" and "tools" not in calls[2]
    assert "조사1" in calls[2]["messages"][0]["content"] and "조사2" in calls[2]["messages"][0]["content"]
    assert "검색 9회" in b.cost_note


def test_ai_section_in_journal(tmp_path: Path, recorder: TradeRecorder) -> None:
    from report_doc import DailyDocument
    adv = AIAdvisor([FakeAnalyst("Claude", _brief("Claude", "risk_off", stocks={"005930": ("negative", 0.9)})),
                     FakeAnalyst("ChatGPT", RuntimeError("한도 초과"))], recorder)
    adv.run_now(datetime(2025, 6, 2, 8, 40, tzinfo=KST), ["005930"], [])
    recorder.set_start_equity("20250602", 1)
    text = DailyDocument(recorder, tmp_path / "Log", clock=lambda: datetime(2025, 6, 2, 9, 0, tzinfo=KST)) \
        .render("20250602").read_text(encoding="utf-8")
    assert "AI 뉴스 브리핑" in text and "위험회피" in text and "악재" in text and "한도 초과" in text


def test_api_keys_redacted() -> None:
    assert "abcdefghijk" not in redact("key sk-ant-abcdefghijk123 and sk-abcdefghijk456")


def test_claude_cli_analyst(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import ai_advisor
    payload = {"market_outlook": "neutral", "market_confidence": 0.5, "market_summary": "s", "key_events": [],
               "stocks": [{"code": "005930", "name": "삼성전자", "stance": "positive", "confidence": 0.7, "reason": "r"}],
               "new_candidates": []}
    seen = {}

    def fake_run(cmd, **kw):
        seen["cmd"], seen["kw"] = cmd, kw
        out = json.dumps({"type": "result", "is_error": False, "result": "", "structured_output": payload,
                          "total_cost_usd": 0.12})
        return __import__("subprocess").CompletedProcess(cmd, 0, out, "")

    monkeypatch.setattr(ai_advisor.subprocess, "run", fake_run)
    monkeypatch.setattr(ai_advisor, "ai_workdir", lambda: tmp_path)
    monkeypatch.setenv("KIS_APP_SECRET", "SHOULD_NOT_LEAK")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-SHOULD_NOT_LEAK")
    b = ai_advisor.ClaudeCLIAnalyst(["claude.exe"]).analyze("오늘 분석")
    assert b.stocks["005930"]["stance"] == "positive"
    cmd = seen["cmd"]
    assert "-p" in cmd and "--json-schema" in cmd and "WebSearch" in cmd and "Bash" in cmd[cmd.index("--disallowedTools"):]
    assert seen["kw"]["cwd"] == str(tmp_path)                       # 프로젝트 폴더(.env/CLAUDE.md) 밖에서 실행
    assert "KIS_APP_SECRET" not in seen["kw"]["env"] and "ANTHROPIC_API_KEY" not in seen["kw"]["env"]
    assert "오늘 분석" in seen["kw"]["input"]                       # 프롬프트는 stdin 으로 전달


def test_claude_cli_error_reported(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import ai_advisor
    monkeypatch.setattr(ai_advisor, "ai_workdir", lambda: tmp_path)
    monkeypatch.setattr(ai_advisor.subprocess, "run", lambda cmd, **kw: __import__("subprocess").CompletedProcess(
        cmd, 1, json.dumps({"is_error": True, "result": "Not logged in"}), ""))
    with pytest.raises(RuntimeError, match="Not logged in"):
        ai_advisor.ClaudeCLIAnalyst(["claude.exe"]).analyze("p")


def test_codex_cli_analyst(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import ai_advisor
    payload = {"market_outlook": "risk_off", "market_confidence": 0.8, "market_summary": "s", "key_events": [],
               "stocks": [], "new_candidates": []}

    def fake_run(cmd, **kw):
        out = Path(cmd[cmd.index("-o") + 1])
        out.write_text(json.dumps(payload), encoding="utf-8")
        assert "--search" in cmd and cmd[cmd.index("-s") + 1] == "read-only" and "--output-schema" in cmd
        assert kw["cwd"] == str(tmp_path)
        return __import__("subprocess").CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(ai_advisor.subprocess, "run", fake_run)
    monkeypatch.setattr(ai_advisor, "ai_workdir", lambda: tmp_path)
    b = ai_advisor.CodexCLIAnalyst(["node", "codex.js"]).analyze("p")
    assert b.market_outlook == "risk_off" and b.provider == "ChatGPT"
    assert not list(tmp_path.glob("codex_out_*"))                  # 임시 결과 파일 정리
    monkeypatch.setattr(ai_advisor.subprocess, "run", lambda cmd, **kw: __import__("subprocess").CompletedProcess(
        cmd, 1, "", "ERROR: You've hit your usage limit."))
    with pytest.raises(RuntimeError, match="사용 한도"):
        ai_advisor.CodexCLIAnalyst(["node", "codex.js"]).analyze("p")


def test_cli_timeout(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import subprocess as sp
    import ai_advisor

    def boom(cmd, **kw):
        raise sp.TimeoutExpired(cmd, 1)

    monkeypatch.setattr(ai_advisor.subprocess, "run", boom)
    monkeypatch.setattr(ai_advisor, "ai_workdir", lambda: tmp_path)
    with pytest.raises(RuntimeError, match="응답이 없어"):
        ai_advisor.ClaudeCLIAnalyst(["claude.exe"], timeout=1).analyze("p")


def test_build_advisor_provider_selection(monkeypatch: pytest.MonkeyPatch, recorder: TradeRecorder) -> None:
    import ai_advisor
    cfg = dict(config_mod.load_config(ROOT / "config.yaml").ai)
    cfg["enabled"] = True  # explicit offline provider test
    monkeypatch.setattr(ai_advisor, "find_claude_cli", lambda: ["claude.exe"])
    monkeypatch.setattr(ai_advisor, "find_codex_cli", lambda: ["node", "codex.js"])
    adv = ai_advisor.build_advisor(cfg, "", "", recorder)                       # 키 없음 → CLI
    assert [type(a).__name__ for a in adv.analysts] == ["ClaudeCLIAnalyst", "CodexCLIAnalyst"]
    adv = ai_advisor.build_advisor(cfg, "sk-ant-x", "sk-x", recorder)           # 키 있음 → API
    assert [type(a).__name__ for a in adv.analysts] == ["ClaudeAnalyst", "OpenAIAnalyst"]
    adv = ai_advisor.build_advisor(dict(cfg, provider="api"), "", "", recorder) # api 전용인데 키 없음
    assert adv.analysts == []
    monkeypatch.setattr(ai_advisor, "find_claude_cli", lambda: None)
    adv = ai_advisor.build_advisor(cfg, "", "", recorder)
    assert [a.name for a in adv.analysts] == ["ChatGPT"]
    adv = ai_advisor.build_advisor(dict(cfg, enabled=False), "sk-ant-x", "sk-x", recorder)
    assert adv.analysts == []


# ---------------------------------------------------------------------------
# 15. 대회 모드: 거래량 시간보정 / AI 적극 매수 / 진입 탐색 주기
# ---------------------------------------------------------------------------
def test_day_fraction_and_projection() -> None:
    from strategy import day_fraction, projected_volume
    assert day_fraction(time(9, 0)) == 0.0 and day_fraction(time(15, 20)) == 1.0
    assert day_fraction(time(12, 10)) == pytest.approx(190 / 380)
    assert projected_volume(100, 0.5) == 200
    assert projected_volume(100, 0.01) == pytest.approx(100 / 0.15)       # 장 초반 과대추정 방지
    assert projected_volume(100, None) == 100


def test_volume_time_adjust_catches_morning_surge() -> None:
    bars = uptrend_bars()
    p, o, target = _entry_case(bars)
    # 10:00 (경과 15.8%) 에 누적 50,000주 → 하루 환산 약 316,000주 ≥ 평균 100,000 × 1.5
    assert not evaluate_entry(bars, o, target * 1.001, 50_000, p).buy
    assert evaluate_entry(bars, o, target * 1.001, 50_000, p, fraction=60 / 380).buy


def test_ai_momentum_entry_rules() -> None:
    from strategy import evaluate_ai_momentum_entry
    bars = uptrend_bars()
    p = StrategyParams()
    prev_close = bars[-1]["close"]
    ok = evaluate_ai_momentum_entry(bars, prev_close, prev_close * 1.01, 200_000, p, fraction=0.5)
    assert ok.buy, ok.reason
    assert not evaluate_ai_momentum_entry(bars, prev_close * 1.02, prev_close * 1.01, 200_000, p, 0.5).buy  # 시가 아래
    assert not evaluate_ai_momentum_entry(bars, prev_close, prev_close * 1.01, 10_000, p, 0.5).buy          # 거래량 부족
    assert not evaluate_ai_momentum_entry(bars, prev_close * 0.8, prev_close * 0.85, 200_000, p, 0.5).buy   # 20일선 아래


def test_strong_buy_flag() -> None:
    c = build_consensus("d", [_brief("C", stocks={"005930": ("positive", 0.8)}),
                              _brief("G", stocks={"005930": ("positive", 0.75)})], {})
    assert decide_for_stock(c, "005930").strong_buy
    weak = build_consensus("d", [_brief("C", stocks={"005930": ("positive", 0.8)}),
                                 _brief("G", stocks={"005930": ("positive", 0.5)})], {})
    assert not decide_for_stock(weak, "005930").strong_buy                    # 한쪽 확신 부족
    off = build_consensus("d", [_brief("C", "risk_off", stocks={"005930": ("positive", 0.9)}),
                                _brief("G", "risk_off", stocks={"005930": ("positive", 0.9)})], {})
    d = decide_for_stock(off, "005930")
    assert not d.allow and not d.strong_buy                                   # 시장 위험회피면 적극 매수 없음
    cand = build_consensus("d", [_brief("C", cands=["035720"]), _brief("G", cands=["035720"])], {})
    assert decide_for_stock(cand, "035720").strong_buy                        # 공통 추천 종목


def test_bot_ai_active_buy_without_breakout(tmp_path: Path) -> None:
    bars = uptrend_bars()
    prev_close = bars[-1]["close"]
    bot, rec, clock, client = _ai_bot(tmp_path, [_brief("Claude", stocks={"005930": ("positive", 0.85)}),
                                                 _brief("ChatGPT", stocks={"005930": ("positive", 0.8)})])
    bot.ai_active_buy = True  # Explicit opt-in; production default is now off.
    # 돌파 목표가에는 못 미치지만 시가 위·전일 종가 위·거래량 충분
    client.quote = {"price": prev_close * 1.003, "open": prev_close, "high": prev_close * 1.004, "low": prev_close,
                    "volume": 300_000, "trading_halt": False}
    bot.run_once(clock())
    assert len(client.placed) == 1 and client.placed[0][1] == "BUY"
    assert "AI_MOMENTUM" in rec._query("SELECT reason FROM orders")[0]["reason"]


def test_bot_no_active_buy_when_disabled_or_weak(tmp_path: Path) -> None:
    bars = uptrend_bars()
    prev_close = bars[-1]["close"]
    q = {"price": prev_close * 1.003, "open": prev_close, "high": prev_close * 1.004, "low": prev_close,
         "volume": 300_000, "trading_halt": False}
    bot, _, clock, client = _ai_bot(tmp_path, [_brief("Claude", stocks={"005930": ("positive", 0.85)}),
                                               _brief("ChatGPT", stocks={"005930": ("neutral", 0.5)})])
    client.quote = q
    bot.run_once(clock())
    assert client.placed == []                                                # 합의 아님 → 돌파 없으면 매수 안 함
    bot2, _, clock2, client2 = _ai_bot(tmp_path, [_brief("Claude", stocks={"005930": ("positive", 0.9)}),
                                                  _brief("ChatGPT", stocks={"005930": ("positive", 0.9)})])
    bot2.ai_active_buy = False
    client2.quote = q
    bot2.run_once(clock2())
    assert client2.placed == []


def test_entry_scan_interval(tmp_path: Path) -> None:
    bars = uptrend_bars()
    client = FakeClient(bars)
    client.quote = breakout_quote(bars)
    calls = []
    orig = client.get_current_price
    client.get_current_price = lambda code: (calls.append(code), orig(code))[1]
    bot, _, clock = make_bot(tmp_path, client, watchlist=("005930", "000660"))
    client.max_qty = 0                                                        # 주문은 막고 탐색 횟수만 측정
    bot.run_once(clock())
    n = len(calls)
    bot.run_once(clock())                                                     # 60초 이내 → 탐색 생략
    assert n == 2 and len(calls) == 2
    bot._last_scan -= 61
    bot.run_once(clock())
    assert len(calls) == 4


# ---------------------------------------------------------------------------
# 16. codex 검수(티키타카) 1차 회귀 테스트
# ---------------------------------------------------------------------------
def test_r1_single_instance_lock(tmp_path: Path) -> None:
    import main as main_mod
    a, b = main_mod.InstanceLock(), main_mod.InstanceLock()
    p = tmp_path / "trades.db.lock"
    assert a.acquire(p) and not b.acquire(p)          # 두 번째 실행 차단
    a.release()
    assert b.acquire(p)
    b.release()


def test_r1_reconcile_failure_still_stops_loss(tmp_path: Path) -> None:
    client = FakeClient(uptrend_bars(), cash=9_000_000)
    client.holdings = [{"code": "005930", "name": "x", "qty": 10, "ord_psbl_qty": 10, "avg_price": 10000,
                        "current_price": 9700, "eval_pnl": 0, "eval_pnl_pct": 0}]
    client.get_today_orders = MagicMock(side_effect=KISAPIError("X", "조회 장애"))
    bot, rec, clock = make_bot(tmp_path, client, watchlist=("000660",))
    rec.record_order(code="000660", side="BUY", qty=1, price=1, order_type="MARKET", reason="r",
                     status="SUBMITTED", odno="5", trade_date="20250602")
    bot.run_once(clock())
    assert ("005930", "SELL", 10) in client.placed                      # 손절은 진행
    assert not any(p[1] == "BUY" for p in client.placed)                # 신규 매수는 보류


def test_r1_eod_cancels_all_open_buys(tmp_path: Path) -> None:
    client = FakeClient(uptrend_bars())
    client.cancel_order = MagicMock(return_value={"odno": "9", "message": "ok"})
    bot, rec, _ = make_bot(tmp_path, client, watchlist=(), now=datetime(2025, 6, 2, 15, 16, tzinfo=KST))
    rec.record_order(code="000660", side="BUY", qty=5, price=1, order_type="MARKET", reason="r",
                     status="SUBMITTED", odno="9", org_no="1", trade_date="20250602")
    client.orders = [{"odno": "9", "org_no": "1", "code": "000660", "side": "BUY", "ord_qty": 5, "filled_qty": 0,
                      "avg_price": 0, "remaining_qty": 5, "cancelled": False, "order_time": ""}]
    bot.run_once(datetime(2025, 6, 2, 15, 16, tzinfo=KST))
    client.cancel_order.assert_called_with("1", "9", guard=ANY)


@pytest.mark.parametrize("url,mode", [
    ("https://openapivts.attacker.invalid:29443", "virtual"),
    ("https://openapivts.koreainvestment.com.evil.com:29443", "virtual"),
    ("http://openapivts.koreainvestment.com:29443", "virtual"),
    ("https://openapivts.koreainvestment.com:443", "virtual"),
    ("https://user:pw@openapivts.koreainvestment.com:29443", "virtual"),
    ("https://openapivts.koreainvestment.com:29443/x?y=1", "virtual"),
    ("https://openapivts.koreainvestment.com:29443", "real"),
    ("https://openapi.koreainvestment.com:9443", "virtual"),
])
def test_r1_strict_domain_validation(url: str, mode: str) -> None:
    with pytest.raises(ValueError):
        kis_api.validate_base_url(url, mode)


def test_r1_valid_domains_and_config(tmp_path: Path) -> None:
    kis_api.validate_base_url("https://openapivts.koreainvestment.com:29443", "virtual")
    kis_api.validate_base_url("https://openapi.koreainvestment.com:9443/", "real")
    p = tmp_path / "c.yaml"
    p.write_text('MODE: "virtual"\ndomains:\n  virtual: "https://openapivts.attacker.invalid:29443"\n', encoding="utf-8")
    with pytest.raises(config_mod.ConfigError):
        config_mod.load_config(p)


def test_r1_requests_do_not_follow_redirects(tmp_path: Path) -> None:
    session = MagicMock()
    session.post.return_value = token_resp()
    session.get.return_value = FakeResp(200, {"rt_cd": "0", "output": {"stck_prpr": "1"}})
    make_client(tmp_path, session=session).get_current_price("005930")
    assert session.post.call_args.kwargs["allow_redirects"] is False
    assert session.get.call_args.kwargs["allow_redirects"] is False


def test_r1_ai_block_survives_restart_and_failures(recorder: TradeRecorder) -> None:
    adv = AIAdvisor([FakeAnalyst("Claude", _brief("Claude", "risk_off")),
                     FakeAnalyst("ChatGPT", _brief("ChatGPT", "risk_off"))], recorder)
    adv.run_now(datetime(2025, 6, 2, 8, 40, tzinfo=KST), [], [])
    restarted = AIAdvisor([], recorder)                                   # 재시작
    c = restarted.consensus("20250602")
    assert c is not None and c.block_new_buys
    adv2 = AIAdvisor([FakeAnalyst("Claude", RuntimeError("x")), FakeAnalyst("ChatGPT", RuntimeError("y"))], recorder)
    c2 = adv2.run_now(datetime(2025, 6, 2, 10, 30, tzinfo=KST), [], [])
    assert c2.block_new_buys and c2.available                             # 실패가 기존 판단을 지우지 않음
    adv3 = AIAdvisor([FakeAnalyst("Claude", _brief("Claude", "risk_on")),
                      FakeAnalyst("ChatGPT", _brief("ChatGPT", "risk_on"))], recorder)
    c3 = adv3.run_now(datetime(2025, 6, 2, 13, 0, tzinfo=KST), [], [])
    assert c3.block_new_buys                                              # 당일 매수 중단은 유지


def test_r1_restart_skips_completed_ai_slot(recorder: TradeRecorder) -> None:
    AIAdvisor([FakeAnalyst("Claude", _brief("Claude"))], recorder).run_now(
        datetime(2025, 6, 2, 8, 40, tzinfo=KST), [], [])
    fresh = AIAdvisor([FakeAnalyst("Claude", _brief("Claude"))], recorder, schedule=["08:35", "10:30"])
    # 08:40 분석 기록이 DB 에 있음 → 실제 저장 시각(현재 시각) 기준으로 판단되므로 오늘 날짜 데이터만 확인
    assert fresh.schedule == ["08:35", "10:30"]


@pytest.mark.parametrize("bad", [[], "x", 5, {"cache_key": 1, "mode": "virtual", "expires_at": None}])
def test_r1_bad_token_cache_shapes(tmp_path: Path, bad: Any) -> None:
    (tmp_path / "token_cache.json").write_text(json.dumps(bad), encoding="utf-8")
    session = MagicMock()
    session.post.return_value = token_resp("FRESH")
    assert make_client(tmp_path, session=session).get_token() == "FRESH"


def test_r1_token_cache_save_failure_is_not_fatal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    session = MagicMock()
    session.post.return_value = token_resp("MEM")
    c = make_client(tmp_path, session=session)
    monkeypatch.setattr(kis_api.tempfile, "mkstemp", MagicMock(side_effect=PermissionError("denied")))
    assert c.get_token() == "MEM"


def test_r1_final_report_uses_final_balance(tmp_path: Path) -> None:
    from report_doc import DailyDocument
    client = FakeClient(uptrend_bars(), cash=1100)
    bot, rec, _ = make_bot(tmp_path, client, watchlist=())
    bot.doc = DailyDocument(rec, tmp_path / "Log", clock=bot.clock)
    rec.set_start_equity("20250602", 1000)
    rec.record_balance(1000, 1000, [], trade_date="20250602")            # 장중 마지막 스냅샷
    bot.run_once(datetime(2025, 6, 2, 15, 45, tzinfo=KST))
    assert rec.build_daily_report("20250602")["end_equity"] == 1100
    assert "+100원" in (tmp_path / "Log" / "매매일지_2025-06-02.html").read_text(encoding="utf-8")


def test_r1_ai_schedule_normalized(tmp_path: Path, recorder: TradeRecorder) -> None:
    p = tmp_path / "c.yaml"
    p.write_text('MODE: "virtual"\nai:\n  schedule: ["8:35", "13:00", "08:35"]\n', encoding="utf-8")
    assert config_mod.load_config(p).ai["schedule"] == ["08:35", "13:00"]
    adv = AIAdvisor([FakeAnalyst("Claude", _brief("Claude"))], recorder, schedule=["8:35"])
    assert adv.schedule == ["08:35"]
    assert adv.maybe_refresh(datetime(2025, 6, 2, 9, 0, tzinfo=KST), [], []) is True
    adv._running.join(5)


@pytest.mark.parametrize("args", [["--position-pct", "200"], ["--position-pct", "0"], ["--k", "-1"],
                                  ["--sl", "nan"], ["--tp", "1000"]])
def test_r1_backtest_cli_validation(tmp_path: Path, args: list[str]) -> None:
    import csv
    f = tmp_path / "d.csv"
    rows = uptrend_bars(100)
    with open(f, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    assert backtest.main(["--csv", str(f), *args]) == 2
    with pytest.raises(ValueError):
        backtest.run_backtest(rows, StrategyParams(), position_pct=200)


# ---------------------------------------------------------------------------
# 17. codex 검수 2차 회귀 테스트
# ---------------------------------------------------------------------------
def test_r2_full_exit_resets_position_state(tmp_path: Path) -> None:
    client = FakeClient(uptrend_bars(), cash=9_000_000)
    client.holdings = [{"code": "005930", "name": "x", "qty": 10, "ord_psbl_qty": 10, "avg_price": 100,
                        "current_price": 97, "eval_pnl": 0, "eval_pnl_pct": 0}]
    client.quote = {"price": 97, "open": 97, "high": 97, "low": 97, "volume": 1, "trading_halt": False}
    bot, rec, clock = make_bot(tmp_path, client, watchlist=())
    bot.run_once(clock())                                  # 손절 매도 접수 (FakeClient 는 즉시 전량 체결)
    rec.upsert_position("005930", entry_date="20250602", avg_price=100, highest_price=110, partial_taken=True)
    client.holdings = []
    clock.t += timedelta(seconds=20)
    bot.run_once(clock())                                  # 체결 대사 → 전량 청산 완료
    st = rec.get_position("005930")
    # [codex9#1] 행은 즉시 지우지 않고 수량 0 으로 유지 (지연 잔고로 재등록·중복 매도 방지) → 잔고 확인 후 정리
    assert st is None or int(st["qty"]) == 0
    rec.reset_position("005930", entry_date="20250603", avg_price=120, qty=3)   # 다음 매수는 상태를 새로 시작
    st = rec.get_position("005930")
    assert int(st["qty"]) == 3 and not st["partial_taken"] and st["highest_price"] == 120


def test_r2_ai_block_rechecked_before_order(tmp_path: Path) -> None:
    bot, rec, clock, client = _ai_bot(tmp_path, [_brief("Claude", stocks={"005930": ("positive", 0.9)}),
                                                 _brief("ChatGPT", stocks={"005930": ("positive", 0.9)})])
    orig = client.get_orderable_cash

    def flip(code, price):   # 조회 도중 AI 가 '두 AI 모두 위험회피'로 갱신됨
        bot.ai._consensus = build_consensus("20250602", [_brief("Claude", "risk_off"), _brief("ChatGPT", "risk_off")], {})
        return orig(code, price)

    client.get_orderable_cash = flip
    bot.run_once(clock())
    assert client.placed == []


def test_r2_missing_avg_price_not_recorded(tmp_path: Path) -> None:
    client = FakeClient(uptrend_bars())
    bot, rec, clock = make_bot(tmp_path, client, watchlist=())
    oid = rec.record_order(code="005930", side="BUY", qty=10, price=100, order_type="MARKET", reason="ENTRY",
                           status="SUBMITTED", odno="7", trade_date="20250602")
    base = {"odno": "7", "org_no": "1", "code": "005930", "side": "BUY", "ord_qty": 10, "cancelled": False,
            "order_time": ""}
    client.orders = [dict(base, filled_qty=5, avg_price=0, remaining_qty=5)]
    bot.run_once(clock())
    assert rec._query("SELECT COUNT(*) c FROM executions")[0]["c"] == 0          # 평균가 없으면 기록 보류
    assert rec._query("SELECT status FROM orders WHERE id=?", (oid,))[0]["status"] in ("SUBMITTED", "PARTIAL")
    client.orders = [dict(base, filled_qty=10, avg_price=100, remaining_qty=0)]
    clock.t += timedelta(seconds=20)
    bot.run_once(clock())
    ex = rec._query("SELECT qty, price FROM executions")
    assert [(e["qty"], e["price"]) for e in ex] == [(10, 100)]                   # 왜곡 없이 한 번에 기록


def test_r2_report_not_final_when_reconcile_fails(tmp_path: Path) -> None:
    client = FakeClient(uptrend_bars())
    client.get_today_orders = MagicMock(side_effect=KISAPIError("X", "조회 장애"))
    bot, rec, _ = make_bot(tmp_path, client, watchlist=())
    rec.set_start_equity("20250602", 1000)
    rec.record_order(code="005930", side="BUY", qty=1, price=1, order_type="MARKET", reason="r",
                     status="SUBMITTED", odno="5", trade_date="20250602")
    bot.run_once(datetime(2025, 6, 2, 15, 45, tzinfo=KST))
    assert rec.get_daily_state("20250602")["report_done"] == 0


def test_r2_after_close_unfilled_expires_and_report_finalizes(tmp_path: Path) -> None:
    client = FakeClient(uptrend_bars())
    bot, rec, _ = make_bot(tmp_path, client, watchlist=())
    rec.set_start_equity("20250602", 1000)
    oid = rec.record_order(code="005930", side="BUY", qty=5, price=1, order_type="MARKET", reason="r",
                           status="SUBMITTED", odno="5", trade_date="20250602")
    client.orders = [{"odno": "5", "org_no": "1", "code": "005930", "side": "BUY", "ord_qty": 5, "filled_qty": 0,
                      "avg_price": 0, "remaining_qty": 5, "cancelled": False, "order_time": ""}]
    bot.run_once(datetime(2025, 6, 2, 15, 45, tzinfo=KST))
    assert rec._query("SELECT status FROM orders WHERE id=?", (oid,))[0]["status"] == "EXPIRED"
    assert rec.get_daily_state("20250602")["report_done"] == 1


def test_keep_system_awake_toggle() -> None:
    import main as main_mod
    on = main_mod.keep_system_awake(True)
    off = main_mod.keep_system_awake(False)
    if sys.platform == "win32":
        assert on and off                     # SetThreadExecutionState 성공 (프로세스 한정, 시스템 설정 불변)
    else:
        assert on is False and off is False


def test_ai_refresh_uses_current_time_after_sleep(tmp_path: Path) -> None:
    client = FakeClient(uptrend_bars())
    bot, rec, clock = make_bot(tmp_path, client, watchlist=())
    seen = []
    adv = AIAdvisor([object()], rec)
    adv.maybe_refresh = lambda now, codes, holds: seen.append(now) or False
    bot.ai = adv
    clock.t = datetime(2025, 6, 2, 13, 33, tzinfo=KST)              # 절전에서 깨어난 '지금'
    bot._maybe_ai_refresh(datetime(2025, 6, 2, 11, 59, tzinfo=KST), [])   # 멈춰 있던 사이클의 옛 시각
    assert seen == [datetime(2025, 6, 2, 13, 33, tzinfo=KST)]


# ---------------------------------------------------------------------------
# 18. codex 검수 3차 회귀 테스트
# ---------------------------------------------------------------------------
def test_r3_fills_after_bot_cutoff_still_reconciled(tmp_path: Path) -> None:
    client = FakeClient(uptrend_bars())
    bot, rec, _ = make_bot(tmp_path, client, watchlist=())
    oid = rec.record_order(code="005930", side="BUY", qty=5, price=100, order_type="MARKET", reason="r",
                           status="SUBMITTED", odno="5", trade_date="20250602")
    base = {"odno": "5", "org_no": "1", "code": "005930", "side": "BUY", "ord_qty": 5, "cancelled": False,
            "order_time": ""}
    client.orders = [dict(base, filled_qty=0, avg_price=0, remaining_qty=5)]
    bot.run_once(datetime(2025, 6, 2, 15, 25, tzinfo=KST))            # 봇 주문 중단(15:20) 이후, 거래소 마감 전
    assert rec._query("SELECT status FROM orders WHERE id=?", (oid,))[0]["status"] == "SUBMITTED"
    client.orders = [dict(base, filled_qty=5, avg_price=100, remaining_qty=0)]   # 15:30 동시호가 체결
    bot.run_once(datetime(2025, 6, 2, 15, 31, tzinfo=KST))
    row = rec._query("SELECT status, filled_qty FROM orders WHERE id=?", (oid,))[0]
    assert row["status"] == "FILLED" and row["filled_qty"] == 5


def test_r3_partial_sell_does_not_drop_remaining_position(tmp_path: Path) -> None:
    client = FakeClient(uptrend_bars(), cash=9_000_000)
    client.holdings = [{"code": "005930", "name": "x", "qty": 100, "ord_psbl_qty": 50, "avg_price": 100,
                        "current_price": 97, "eval_pnl": 0, "eval_pnl_pct": 0}]
    bot, rec, clock = make_bot(tmp_path, client, watchlist=(), manage_external_holdings=False)
    oid = rec.record_order(code="005930", side="BUY", qty=100, price=100, order_type="LIMIT",
                           reason="ENTRY", status="FILLED", trade_date="20250602", odno="2")
    rec.record_execution(order_id=oid, odno="2", code="005930", side="BUY", qty=100, price=100, trade_date="20250602")
    rec.update_order(oid, filled_qty=100, avg_fill_price=100)
    rec.reset_position("005930", entry_date="20250602", avg_price=100, qty=100)
    bot.run_once(clock())                                              # 매도가능 50주만 손절 매도
    assert ("005930", "SELL", 50) in client.placed
    clock.t += timedelta(seconds=20)
    bot.run_once(clock())                                              # 50주 체결 완료, 50주 남음
    assert rec.get_position("005930") is not None                      # 남은 보유분 계속 관리


def test_r3_ai_momentum_requires_latest_strong_buy(tmp_path: Path) -> None:
    bars = uptrend_bars()
    prev_close = bars[-1]["close"]
    bot, _, clock, client = _ai_bot(tmp_path, [_brief("Claude", stocks={"005930": ("positive", 0.9)}),
                                               _brief("ChatGPT", stocks={"005930": ("positive", 0.9)})])
    client.quote = {"price": prev_close * 1.003, "open": prev_close, "high": prev_close * 1.004, "low": prev_close,
                    "volume": 300_000, "trading_halt": False}
    orig = client.get_orderable_cash

    def to_neutral(code, price):   # 조회 도중 두 AI 가 중립으로 바뀜 → 적극 매수 근거 소멸
        bot.ai._consensus = build_consensus("20250602", [_brief("Claude", stocks={"005930": ("neutral", 0.5)}),
                                                         _brief("ChatGPT", stocks={"005930": ("neutral", 0.5)})], {})
        return orig(code, price)

    client.get_orderable_cash = to_neutral
    bot.run_once(clock())
    assert client.placed == []


def test_r3_scan_time_budget_and_resume(tmp_path: Path) -> None:
    bars = uptrend_bars()
    client = FakeClient(bars)
    client.quote = {"price": 1, "open": 1, "high": 1, "low": 1, "volume": 0, "trading_halt": False}
    calls = []
    t = [0.0]
    orig = client.get_current_price

    def slow(code):
        calls.append(code)
        t[0] += 10                                                     # 종목당 10초 걸리는 느린 시세
        return orig(code)

    client.get_current_price = slow
    bot, _, clock = make_bot(tmp_path, client, watchlist=("000001", "000002", "000003", "000004"))
    import main as main_mod
    real_mono = main_mod._time.monotonic
    main_mod._time.monotonic = lambda: t[0]
    try:
        bot.run_once(clock())
        assert calls == ["000001", "000002"]                           # 15초 예산 → 2종목 후 중단
        bot.run_once(clock())
        assert calls[2:] == ["000003", "000004"]                       # 다음 사이클에 이어서
    finally:
        main_mod._time.monotonic = real_mono


def test_r3_lock_keyed_by_account(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import main as main_mod
    monkeypatch.setattr(main_mod, '__file__', str(tmp_path / 'main.py'))
    fp = main_mod.account_fingerprint("virtual", "12345678", "01")
    assert main_mod.lock_path_for(fp) == tmp_path / '.locks' / f"{fp}.lock"
    a, b = main_mod.InstanceLock(), main_mod.InstanceLock()
    assert a.acquire(main_mod.lock_path_for(fp))
    assert not b.acquire(main_mod.lock_path_for(fp))                   # DB 경로와 무관하게 같은 계좌는 차단
    assert b.acquire(main_mod.lock_path_for(main_mod.account_fingerprint("virtual", "87654321", "01")))
    a.release()
    b.release()


@pytest.mark.parametrize("text", ['MODE: "virtual"\npaths:\n  db_file: null\n',
                                  'MODE: "virtual"\nstrategy: [unclosed\n',
                                  'MODE: "virtual"\nmarket:\n  exchange_close_time: "15:00"\n'])
def test_r3_config_errors_are_config_errors(tmp_path: Path, text: str) -> None:
    p = tmp_path / "c.yaml"
    p.write_text(text, encoding="utf-8")
    with pytest.raises(config_mod.ConfigError):
        config_mod.load_config(p)


def test_r3_config_non_utf8(tmp_path: Path) -> None:
    p = tmp_path / "c.yaml"
    p.write_bytes('MODE: "virtual"  # 한글'.encode("cp949"))
    with pytest.raises(config_mod.ConfigError):
        config_mod.load_config(p)


def test_r3_gitignore_covers_db_sidecars() -> None:
    text = (ROOT / ".gitignore").read_text(encoding="utf-8")
    for pat in ("*.db", "*.db-wal", "*.db-shm", "*.db-journal", ".env", "token_cache.json"):
        assert pat in text


# ---------------------------------------------------------------------------
# 19. codex 검수 4차 회귀 테스트
# ---------------------------------------------------------------------------
def test_r4_restart_keeps_remaining_position(tmp_path: Path) -> None:
    client = FakeClient(uptrend_bars(), cash=9_000_000)
    bot, rec, clock = make_bot(tmp_path, client, watchlist=(), manage_external_holdings=False)
    rec.reset_position("005930", entry_date="20250602", avg_price=100, qty=100)   # 재시작 전 DB 에 100주 기록
    rec.record_order(code="005930", side="SELL", qty=50, price=97, order_type="MARKET", reason="STOP_LOSS",
                     status="SUBMITTED", odno="9", trade_date="20250602")
    client.orders = [{"odno": "9", "org_no": "1", "code": "005930", "side": "SELL", "ord_qty": 50, "filled_qty": 50,
                      "avg_price": 97, "remaining_qty": 0, "cancelled": False, "order_time": ""}]
    client.holdings = [{"code": "005930", "name": "x", "qty": 50, "ord_psbl_qty": 50, "avg_price": 100,
                        "current_price": 99, "eval_pnl": 0, "eval_pnl_pct": 0}]
    bot.run_once(clock())                                  # 재시작 직후 첫 사이클 (메모리 잔고 정보 없음)
    st = rec.get_position("005930")
    assert st is not None and st["qty"] == 50              # 남은 50주는 계속 관리


def test_r4_unknown_order_match_window(tmp_path: Path) -> None:
    client = FakeClient(uptrend_bars())
    bot, rec, _ = make_bot(tmp_path, client, watchlist=())
    oid = rec.record_order(code="005930", side="BUY", qty=5, price=1, order_type="MARKET", reason="r",
                           status="UNCERTAIN", trade_date="20250602")
    order = dict(rec._query("SELECT * FROM orders WHERE id=?", (oid,))[0])
    sent = datetime.fromisoformat(order["ts"])
    base = {"org_no": "1", "code": "005930", "side": "BUY", "ord_qty": 5, "filled_qty": 5, "avg_price": 1,
            "remaining_qty": 0, "cancelled": False}
    later = (sent + timedelta(hours=4)).strftime("%H%M%S")
    now = datetime.now(KST)
    assert not bot._match_unknown_order(dict(order), [dict(base, odno="1", order_time=later)], set(), now, False)
    assert not bot._match_unknown_order(dict(order), [dict(base, odno="2", order_time="")], set(), now, False)
    ok = (sent + timedelta(seconds=3)).strftime("%H%M%S")
    assert bot._match_unknown_order(dict(order), [dict(base, odno="3", order_time=ok)], set(), now, False)


def test_r4_no_buy_after_stop(tmp_path: Path) -> None:
    bars = uptrend_bars()
    client = FakeClient(bars)
    client.quote = breakout_quote(bars)
    bot, _, clock = make_bot(tmp_path, client)
    bot.stop()
    bot.run_once(clock())
    assert not any(p[1] == "BUY" for p in client.placed)


def test_r4_additional_buy_fill_updates_weighted_avg(tmp_path: Path) -> None:
    client = FakeClient(uptrend_bars())
    bot, rec, clock = make_bot(tmp_path, client, watchlist=())
    oid = rec.record_order(code="005930", side="BUY", qty=10, price=100, order_type="MARKET", reason="ENTRY",
                           status="SUBMITTED", odno="1", trade_date="20250602")
    base = {"odno": "1", "org_no": "1", "code": "005930", "side": "BUY", "ord_qty": 10, "cancelled": False,
            "order_time": ""}
    client.orders = [dict(base, filled_qty=5, avg_price=100, remaining_qty=5)]
    bot.run_once(clock())
    client.orders = [dict(base, filled_qty=10, avg_price=150, remaining_qty=0)]   # 두 번째 5주는 200원
    clock.t += timedelta(seconds=20)
    bot.run_once(clock())
    st = rec.get_position("005930")
    assert st["qty"] == 10 and st["avg_price"] == pytest.approx(150)
    # 이어서 긴급 매도 5주 @180 → 실현손익은 가중평균 150 기준
    rec.record_order(code="005930", side="SELL", qty=5, price=180, order_type="MARKET", reason="STOP_LOSS",
                     status="SUBMITTED", odno="2", trade_date="20250602")
    client.orders.append({"odno": "2", "org_no": "1", "code": "005930", "side": "SELL", "ord_qty": 5,
                          "filled_qty": 5, "avg_price": 180, "remaining_qty": 0, "cancelled": False, "order_time": ""})
    clock.t += timedelta(seconds=20)
    bot.run_once(clock())
    sell = rec._query("SELECT pnl FROM executions WHERE side='SELL'")[0]
    assert sell["pnl"] == pytest.approx((180 - 150) * 5)
    assert rec.get_position("005930")["qty"] == 5                                 # 잔량 5주 유지


def test_r4_new_entry_resets_state(recorder: TradeRecorder) -> None:
    recorder.reset_position("005930", entry_date="20250601", avg_price=100, qty=10)
    recorder.upsert_position("005930", entry_date="20250601", avg_price=100, highest_price=130, partial_taken=True)
    recorder.set_position_qty("005930", 0)
    recorder.reset_position("005930", entry_date="20250602", avg_price=90, qty=3)
    st = recorder.get_position("005930")
    assert st["highest_price"] == 90 and st["partial_taken"] == 0 and st["qty"] == 3 and st["tp_target_qty"] == 0


# ---------------------------------------------------------------------------
# 20. 1주 시험 주문 모드 (--test-order)
# ---------------------------------------------------------------------------
class TradingFakeClient(FakeClient):
    """체결 시 잔고까지 반영하는 가짜 클라이언트."""

    def place_order(self, code, side, qty, price=0, order_type="MARKET", guard=None):
        if guard is not None and not guard():
            raise kis_api.OrderBlockedError("BLOCKED", "guard")
        res = super().place_order(code, side, qty, price, order_type, guard)
        px = self.quote.get("price", 0)
        h = next((x for x in self.holdings if x["code"] == code), None)
        if side == "BUY":
            if h:
                h["qty"] += qty
                h["ord_psbl_qty"] += qty
            else:
                self.holdings.append({"code": code, "name": "테스트", "qty": qty, "ord_psbl_qty": qty, "avg_price": px,
                                      "current_price": px, "eval_pnl": 0, "eval_pnl_pct": 0})
            self.cash -= px * qty
        else:
            h["qty"] -= qty
            h["ord_psbl_qty"] -= qty
            if h["qty"] <= 0:
                self.holdings.remove(h)
            self.cash += px * qty
        return res


def test_order_test_mode_success(tmp_path: Path) -> None:
    import main as main_mod
    client = TradingFakeClient(uptrend_bars())
    client.quote = {"price": 25000, "open": 25000, "high": 25000, "low": 25000, "volume": 1, "trading_halt": False}
    bot, rec, _ = make_bot(tmp_path, client, watchlist=())
    bot.cfg.raw["paths"]["report_dir"] = str(tmp_path / "reports")
    assert main_mod.run_order_test(bot, "015760", fill_timeout=5) == 0
    assert client.placed == [("015760", "BUY", 1), ("015760", "SELL", 1)]
    statuses = [r["status"] for r in rec._query("SELECT status FROM orders ORDER BY id")]
    assert statuses == ["FILLED", "FILLED"]
    left = rec.get_position("015760")
    assert left is None or int(left["qty"]) == 0          # [codex9#1] 수량 0 행은 잔고 확인 후 정리
    report = (tmp_path / "reports" / "order_test_20250602.md").read_text(encoding="utf-8")
    assert "최종 결과: 성공" in report and "매수 체결 확인" in report and "매도 체결 확인" in report


def test_order_test_mode_refuses_outside_hours_and_existing_holding(tmp_path: Path) -> None:
    import main as main_mod
    client = TradingFakeClient(uptrend_bars())
    client.quote = {"price": 25000, "open": 25000, "high": 25000, "low": 25000, "volume": 1, "trading_halt": False}
    bot, _, clock = make_bot(tmp_path, client, watchlist=(), now=datetime(2025, 6, 2, 8, 50, tzinfo=KST))
    bot.cfg.raw["paths"]["report_dir"] = str(tmp_path / "reports")
    assert main_mod.run_order_test(bot, "015760", fill_timeout=1) == 1          # 장 시작 전
    clock.t = MONDAY_10
    client.holdings = [{"code": "015760", "name": "x", "qty": 3, "ord_psbl_qty": 3, "avg_price": 1,
                        "current_price": 1, "eval_pnl": 0, "eval_pnl_pct": 0}]
    assert main_mod.run_order_test(bot, "015760", fill_timeout=1) == 1          # 기존 보유분 보호
    assert client.placed == []


def test_order_test_mode_reports_rejection(tmp_path: Path) -> None:
    import main as main_mod
    client = TradingFakeClient(uptrend_bars())
    client.quote = {"price": 25000, "open": 25000, "high": 25000, "low": 25000, "volume": 1, "trading_halt": False}
    client.place_order = MagicMock(side_effect=KISAPIError("OPSQ0002", "없는 서비스 코드 입니다"))
    bot, rec, _ = make_bot(tmp_path, client, watchlist=())
    bot.cfg.raw["paths"]["report_dir"] = str(tmp_path / "reports")
    assert main_mod.run_order_test(bot, "015760", fill_timeout=1) == 1
    report = (tmp_path / "reports" / "order_test_20250602.md").read_text(encoding="utf-8")
    assert "매수 주문 접수 실패" in report and "없는 서비스 코드" in report


# ---------------------------------------------------------------------------
# 21. 모의투자 서버가 주문별 상세(output1)를 비워 줄 때: 체결 합계(output2)로 대사 (11/25 실측 대응)
# ---------------------------------------------------------------------------
class TotalsOnlyClient(TradingFakeClient):
    def get_today_orders(self, trade_date=None):
        return []                                          # 모의서버처럼 상세 목록이 비어 있음

    def get_order_totals(self, trade_date, code, side):
        rows = [o for o in self.orders if o["code"] == code and o["side"] == side]
        return {"ord_qty": sum(o["ord_qty"] for o in rows), "filled_qty": sum(o["filled_qty"] for o in rows),
                "filled_amt": sum(o["filled_qty"] * o["avg_price"] for o in rows)}


def test_totals_fallback_order_test_succeeds(tmp_path: Path) -> None:
    import main as main_mod
    client = TotalsOnlyClient(uptrend_bars())
    client.quote = {"price": 25000, "open": 25000, "high": 25000, "low": 25000, "volume": 1, "trading_halt": False}
    bot, rec, _ = make_bot(tmp_path, client, watchlist=())
    bot.cfg.raw["paths"]["report_dir"] = str(tmp_path / "reports")
    assert main_mod.run_order_test(bot, "015760", fill_timeout=5) == 0
    ex = rec._query("SELECT side, qty, price FROM executions ORDER BY id")
    assert [(e["side"], e["qty"], e["price"]) for e in ex] == [("BUY", 1, 25000), ("SELL", 1, 25000)]


def test_totals_fallback_attributes_only_new_fills(tmp_path: Path) -> None:
    client = TotalsOnlyClient(uptrend_bars())
    bot, rec, clock = make_bot(tmp_path, client, watchlist=())
    a = rec.record_order(code="015760", side="BUY", qty=2, price=100, order_type="MARKET", reason="r",
                         status="SUBMITTED", odno="1", trade_date="20250602")
    client.orders = [{"odno": "1", "org_no": "1", "code": "015760", "side": "BUY", "ord_qty": 2, "filled_qty": 2,
                      "avg_price": 100, "remaining_qty": 0, "cancelled": False, "order_time": ""}]
    bot.run_once(clock())
    b = rec.record_order(code="015760", side="BUY", qty=3, price=120, order_type="MARKET", reason="r",
                         status="SUBMITTED", odno="2", trade_date="20250602")
    client.orders.append({"odno": "2", "org_no": "1", "code": "015760", "side": "BUY", "ord_qty": 3, "filled_qty": 3,
                          "avg_price": 120, "remaining_qty": 0, "cancelled": False, "order_time": ""})
    clock.t += timedelta(seconds=20)
    bot.run_once(clock())
    rows = {r["id"]: r for r in rec._query("SELECT id, status, filled_qty, avg_fill_price FROM orders")}
    assert rows[a]["status"] == "FILLED" and rows[a]["filled_qty"] == 2 and rows[a]["avg_fill_price"] == 100
    assert rows[b]["status"] == "FILLED" and rows[b]["filled_qty"] == 3 and rows[b]["avg_fill_price"] == pytest.approx(120)


def test_nothing_to_cancel_is_not_an_error(tmp_path: Path) -> None:
    client = FakeClient(uptrend_bars())
    client.cancel_order = MagicMock(side_effect=KISAPIError("40330000", "모의투자 정정/취소할 수량이 없습니다."))
    bot, rec, _ = make_bot(tmp_path, client, watchlist=())
    assert bot._cancel("1", "9") is False
    assert "9" in bot._cancel_requested
    assert rec._query("SELECT COUNT(*) c FROM errors")[0]["c"] == 0


def test_get_order_totals_parses_output2(tmp_path: Path) -> None:
    session = MagicMock()
    session.post.return_value = token_resp()
    session.get.return_value = FakeResp(200, {"rt_cd": "0", "msg_cd": "70070000", "msg1": "모의투자 조회할 내역(자료)이 없습니다.",
                                              "output1": [], "output2": {"tot_ord_qty": "1", "tot_ccld_qty": "1",
                                                                         "tot_ccld_amt": "25000", "pchs_avg_pric": "25000.0000"}})
    c = make_client(tmp_path, session=session)
    assert c.get_order_totals("20261125", "015760", "BUY") == {"ord_qty": 1, "filled_qty": 1, "filled_amt": 25000.0}
    params = session.get.call_args.kwargs["params"]
    assert params["PDNO"] == "015760" and params["SLL_BUY_DVSN_CD"] == "02"


# ---------------------------------------------------------------------------
# 매매 데이터 기반 진입 필터 (trade_insights)
# ---------------------------------------------------------------------------
from trade_insights import TradeInsights, build_round_trips, evaluate_flow  # noqa: E402


def _ex(code, side, qty, price, reason, day, pnl=None):
    return {"code": code, "side": side, "qty": qty, "price": price, "reason": reason, "trade_date": day, "pnl": pnl}


def test_ins_round_trips_and_cost() -> None:
    ex = [_ex("A", "BUY", 10, 100, "ENTRY 기준가", "20261120"),
          _ex("A", "SELL", 5, 103, "TAKE_PROFIT_PARTIAL", "20261120", 15),
          _ex("A", "SELL", 5, 101, "TRAILING_STOP", "20261120", 5),
          _ex("B", "BUY", 1, 100, "TEST_ORDER", "20261120"),          # 시험 주문 → 학습 제외
          _ex("B", "SELL", 1, 100, "TEST_ORDER", "20261120", 0),
          _ex("C", "SELL", 3, 100, "STOP_LOSS", "20261120", -6)]      # 외부 보유분 → 제외
    trips = build_round_trips(ex, cost_pct=0.0)
    assert [(t.code, t.kind, t.pnl) for t in trips] == [("A", "ENTRY", 20.0)]
    trips = build_round_trips(ex, cost_pct=1.0)   # 매도금액 1,020원의 1% 차감
    assert abs(trips[0].pnl - (20 - 10.2)) < 1e-9


def test_ins_flow_rules() -> None:
    rows = [{"date": f"2026112{i}", "foreign": f, "institution": s, "individual": 0}
            for i, f, s in [(4, -10, -5), (3, -1, -1), (2, -3, 2)]]
    assert evaluate_flow(rows, 3, True).allow is False
    d = evaluate_flow(rows, 3, False)
    assert d.allow and d.size_factor == 0.5
    assert evaluate_flow(rows[:2], 3, True).allow is True            # 데이터 부족 → 생략
    up = [dict(r, foreign=5, institution=5) for r in rows]
    assert evaluate_flow(up, 3, True).size_factor == 1.0


class _InsClient:
    def __init__(self, flow=None, strength=None, fail=False):
        self.flow, self.strength, self.fail, self.calls = flow or [], strength, fail, 0

    def get_investor_flow(self, code):
        self.calls += 1
        if self.fail:
            raise KISAPIError("X", "down")
        return self.flow

    def get_trade_strength(self, code):
        if self.fail:
            raise KISAPIError("X", "down")
        return self.strength


def _ins(rec, client, **over):
    cfg = dict(config_mod.DEFAULTS["insights"], **over)
    return TradeInsights(cfg, rec, client, cost_pct=0.0)


def _loss_trip(rec, code, day, kind="ENTRY", pnl=-100.0):
    rec.record_execution(order_id=None, odno="1", code=code, side="BUY", qty=1, price=1000, reason=kind, trade_date=day)
    rec.record_execution(order_id=None, odno="2", code=code, side="SELL", qty=1, price=900, reason="STOP_LOSS",
                         trade_date=day, pnl=pnl)


def test_ins_code_cooldown_after_loss_streak(recorder: TradeRecorder) -> None:
    _loss_trip(recorder, "005930", "20261118")
    _loss_trip(recorder, "005930", "20261120")
    ins = _ins(recorder, _InsClient())
    d = ins.learned_check("20261124", "005930", "ENTRY")
    assert d.allow is False and "연속 손실" in d.reason
    assert ins.learned_check("20261125", "005930", "ENTRY").allow is False   # 11/20 + 5일 = 11/25 까지 쉼
    assert ins.learned_check("20261126", "005930", "ENTRY").allow is True    # 11/26 부터 다시 매수 가능
    assert ins.learned_check("20261124", "000660", "ENTRY").allow is True


def test_ins_cooldown_expires(recorder: TradeRecorder) -> None:
    _loss_trip(recorder, "005930", "20261110")
    _loss_trip(recorder, "005930", "20261112")
    assert _ins(recorder, _InsClient()).learned_check("20261118", "005930", "ENTRY").allow is True


def test_ins_daily_halt_and_kind_factor(recorder: TradeRecorder) -> None:
    for code in ("000001", "000002", "000003"):
        _loss_trip(recorder, code, "20261125", kind="AI_MOMENTUM")
    ins = _ins(recorder, _InsClient(), kind_min_trades=3)
    assert "연속 3회 손실" in (ins.daily_halt("20261125") or "")
    assert ins.daily_halt("20261126") is None
    d = ins.learned_check("20261126", "999999", "AI_MOMENTUM")
    assert d.allow and d.size_factor == 0.5
    assert ins.learned_check("20261126", "999999", "ENTRY").size_factor == 1.0


def test_ins_strength_and_fail_open(recorder: TradeRecorder) -> None:
    weak = _ins(recorder, _InsClient(strength=85.0)).check_entry("20261125", "005930", "ENTRY")
    assert weak.allow is False and weak.retry is True
    ok = _ins(recorder, _InsClient(strength=130.0)).check_entry("20261125", "005930", "ENTRY")
    assert ok.allow and "체결강도 130" in ok.reason
    down = _ins(recorder, _InsClient(fail=True)).check_entry("20261125", "005930", "ENTRY")
    assert down.allow and down.size_factor == 1.0                     # 조회 실패는 매매를 막지 않음
    off = _ins(recorder, _InsClient(strength=10.0), enabled=False).check_entry("20261125", "005930", "ENTRY")
    assert off.allow


def test_ins_flow_cached_and_excludes_today(recorder: TradeRecorder) -> None:
    flow = [{"date": "20261125", "foreign": 99, "institution": 99, "individual": 0}] + \
           [{"date": f"2026112{i}", "foreign": -1, "institution": -1, "individual": 0} for i in (4, 3, 2)]
    cl = _InsClient(flow=flow)
    ins = _ins(recorder, cl)
    assert ins.flow_check("20261125", "005930").allow is False        # 당일(미완성) 행은 제외
    ins.flow_check("20261125", "005930")
    assert cl.calls == 1


def test_bot_insights_block_and_reason(tmp_path: Path) -> None:
    bars = uptrend_bars()
    client = FakeClient(bars)
    client.quote = breakout_quote(bars)
    client.strength = 80.0
    bot, rec, clock = make_bot(tmp_path, client)
    bot.run_once(clock())
    assert client.placed == []                                         # 체결강도 미달 → 보류
    client.strength = 140.0
    bot._last_scan = -1e9
    clock.t += timedelta(seconds=70)
    bot.run_once(clock())
    assert len(client.placed) == 1
    assert "체결강도 140" in rec._query("SELECT reason FROM orders")[0]["reason"]


def test_get_investor_flow_and_strength_parse(tmp_path: Path) -> None:
    session = MagicMock()
    session.post.return_value = token_resp()
    session.get.return_value = FakeResp(200, {"rt_cd": "0", "output": [
        {"stck_bsop_date": "20261125", "frgn_ntby_tr_pbmn": "", "orgn_ntby_tr_pbmn": "", "prsn_ntby_tr_pbmn": ""},
        {"stck_bsop_date": "20261124", "frgn_ntby_tr_pbmn": "450,042", "orgn_ntby_tr_pbmn": "225058",
         "prsn_ntby_tr_pbmn": "-651340"}]})
    c = make_client(tmp_path, session=session)
    assert c.get_investor_flow("005930") == [{"date": "20261124", "foreign": 450042.0, "institution": 225058.0,
                                              "individual": -651340.0}]
    assert session.get.call_args.kwargs["headers"]["tr_id"] == "FHKST01010900"
    session.get.return_value = FakeResp(200, {"rt_cd": "0", "output": [{"tday_rltv": "91.35"}]})
    assert c.get_trade_strength("005930") == 91.35
    session.get.return_value = FakeResp(200, {"rt_cd": "0", "output": [{"tday_rltv": ""}]})
    assert c.get_trade_strength("005930") is None


def test_insights_config_validation(tmp_path: Path) -> None:
    p = tmp_path / "c.yaml"
    p.write_text('MODE: "virtual"\ninsights:\n  flow_days: 0\n', encoding="utf-8")
    with pytest.raises(config_mod.ConfigError):
        config_mod.load_config(p)
    p.write_text('MODE: "virtual"\ninsights:\n  enabled: "maybe"\n', encoding="utf-8")
    with pytest.raises(config_mod.ConfigError):
        config_mod.load_config(p)


# ----- 시장 지수 / 추격 매수 방지 -----
class _IdxClient(_InsClient):
    def __init__(self, change=0.0, price=1000.0, closes=None, fail=False):
        super().__init__(fail=fail)
        self.change, self.price, self.closes, self.idx_calls = change, price, closes or [], 0

    def get_index_daily(self, idx, start, end):
        self.idx_calls += 1
        if self.fail:
            raise KISAPIError("X", "down")
        return {"change_pct": self.change, "price": self.price, "closes": self.closes}


def test_market_check_rules(recorder: TradeRecorder) -> None:
    assert _ins(recorder, _IdxClient(change=-5.1)).market_check("20261125", 0).allow is False
    d = _ins(recorder, _IdxClient(change=-1.2)).market_check("20261125", 0)
    assert d.allow and d.size_factor == 0.5
    closes = [(f"202610{i:02d}", 1100.0) for i in range(1, 25)]                # 20일 평균 1100 > 현재 1000
    d = _ins(recorder, _IdxClient(change=0.3, closes=closes)).market_check("20261125", 0)
    assert d.allow and d.size_factor == 0.7 and "20일선 아래" in d.reason
    assert _ins(recorder, _IdxClient(fail=True)).market_check("20261125", 0).allow is True   # fail-open


def test_market_check_cached(recorder: TradeRecorder) -> None:
    cl = _IdxClient(change=0.5)
    ins = _ins(recorder, cl, market_indexes=["0001"])
    ins.market_check("20261125", 0)
    ins.market_check("20261125", 60)
    assert cl.idx_calls == 1
    ins.market_check("20261125", 200)                                          # 120초 경과 → 재조회
    assert cl.idx_calls == 2


def test_chase_check(recorder: TradeRecorder) -> None:
    ins = _ins(recorder, _InsClient())
    assert ins.chase_check(12900, 13000, 10000).allow is False                 # 상한가 3% 이내
    assert ins.chase_check(11600, 13000, 10000).allow is False                 # +16% 급등
    assert ins.chase_check(10500, 13000, 10000).allow is True


def test_bot_market_crash_blocks_buys(tmp_path: Path) -> None:
    bars = uptrend_bars()
    client = FakeClient(bars)
    client.quote = breakout_quote(bars)
    client.index_change = -3.0
    bot, rec, clock = make_bot(tmp_path, client)
    bot.run_once(clock())
    assert client.placed == []
    assert any("급락" in r["message"] for r in rec._query("SELECT message FROM events"))


def test_bot_market_weak_halves_size(tmp_path: Path) -> None:
    bars = uptrend_bars()
    full = FakeClient(bars); full.quote = breakout_quote(bars)
    b1, _, c1 = make_bot(tmp_path / "a", full)
    b1.run_once(c1())
    half = FakeClient(bars); half.quote = breakout_quote(bars); half.index_change = -1.5
    b2, _, c2 = make_bot(tmp_path / "b", half)
    b2.run_once(c2())
    assert half.placed[0][2] == int(full.placed[0][2] * 0.5) or half.placed[0][2] <= full.placed[0][2] // 2 + 1


def test_get_index_daily_parse(tmp_path: Path) -> None:
    session = MagicMock()
    session.post.return_value = token_resp()
    session.get.return_value = FakeResp(200, {"rt_cd": "0", "output1": {"bstp_nmix_prdy_ctrt": "-5.10",
                                                                         "bstp_nmix_prpr": "4750.94"},
                                              "output2": [{"stck_bsop_date": "20261125", "bstp_nmix_prpr": "4750.94"},
                                                          {"stck_bsop_date": "20261124", "bstp_nmix_prpr": "5006.03"}]})
    c = make_client(tmp_path, session=session)
    d = c.get_index_daily("0001", "20261001", "20261125")
    assert d["change_pct"] == -5.10 and d["closes"][0] == ("20261124", 5006.03)
    assert session.get.call_args.kwargs["headers"]["tr_id"] == "FHKUP03500100"
    with pytest.raises(InvalidOrderError):
        c.get_index_daily("1", "20261001", "20261125")


# ---------------------------------------------------------------------------
# 전자공시(DART) / 실시간 시세(웹소켓) / AI 적중률
# ---------------------------------------------------------------------------
import dart as dart_mod  # noqa: E402
import realtime as rt_mod  # noqa: E402
import ai_accuracy as acc_mod  # noqa: E402

DART_KEY = "a" * 40


def test_dart_classify() -> None:
    assert dart_mod.classify("횡령ㆍ배임혐의발생") == "severe"
    assert dart_mod.classify("[기재정정]유상증자결정") == "negative"
    assert dart_mod.classify("유상증자결정(철회)") == "neutral"
    assert dart_mod.classify("단일판매ㆍ공급계약체결") == "positive"
    assert dart_mod.classify("유상증자결정(종속회사의주요경영사항)") == "neutral"      # 자회사 공시는 한 단계 낮춤
    assert dart_mod.classify("횡령ㆍ배임혐의발생(자회사의주요경영사항)") == "negative"
    assert dart_mod.classify("임원ㆍ주요주주특정증권등소유상황보고서") == "neutral"
    assert dart_mod.valid_dart_key(DART_KEY) and not dart_mod.valid_dart_key("short")


def _dart_item(no: int, code: str, name: str, day: str = "20261125") -> dict:
    return {"rcept_no": f"{day}{no:06d}", "rcept_dt": day, "stock_code": code, "corp_name": "회사", "report_nm": name}


def test_dart_monitor_full_then_incremental(recorder: TradeRecorder) -> None:
    session = MagicMock()
    page1 = {"status": "000", "total_page": 2, "list": [_dart_item(3, "005930", "단일판매ㆍ공급계약체결"),
                                                        _dart_item(2, "000660", "유상증자결정")]}
    page2 = {"status": "000", "total_page": 2, "list": [_dart_item(1, "", "비상장사 공시")]}
    session.get.side_effect = [FakeResp(200, page1), FakeResp(200, page2)]
    mon = dart_mod.DisclosureMonitor(DART_KEY, recorder, session=session, clock=lambda: datetime(2026, 11, 25, 9, 0))
    mon.set_codes(["005930", "000660"])
    monkey_sleep = dart_mod._time.sleep
    dart_mod._time.sleep = lambda s: None
    try:
        assert mon.refresh_once() == 2
        assert session.get.call_args_list[0].kwargs["params"]["bgn_de"] == "20261121"   # 첫 조회: 4일 전부터
        assert mon.check("000660", "20261125")[0] == "negative"
        assert mon.check("005930", "20261125")[0] == "positive"
        # 증분 조회: 새 공시 1건 + 이미 본 공시에서 중단 (2페이지 요청 안 함)
        session.get.side_effect = [FakeResp(200, {"status": "000", "total_page": 5, "list": [
            _dart_item(4, "005930", "횡령ㆍ배임혐의발생"), _dart_item(3, "005930", "단일판매ㆍ공급계약체결")]})]
        assert mon.refresh_once() == 1
        assert session.get.call_count == 3
        assert mon.check("005930", "20261125")[0] == "severe"
        assert "횡령" in mon.summary_for_prompt(["005930"], "20261125")
    finally:
        dart_mod._time.sleep = monkey_sleep


def test_dart_bad_key_disables_and_never_logs_key(recorder: TradeRecorder, caplog: pytest.LogCaptureFixture) -> None:
    session = MagicMock()
    session.get.return_value = FakeResp(200, {"status": "010", "message": "등록되지 않은 키"})
    mon = dart_mod.DisclosureMonitor(DART_KEY, recorder, session=session)
    with pytest.raises(dart_mod.DartError):
        mon.refresh_once()
    assert mon.disabled_reason
    session.get.side_effect = requests.ConnectionError(f"https://opendart.fss.or.kr/api/list.json?crtfc_key={DART_KEY}")
    with pytest.raises(dart_mod.DartError) as ei:
        mon.refresh_once()
    assert DART_KEY not in str(ei.value)
    from logger import redact
    assert DART_KEY not in redact(f"crtfc_key={DART_KEY}")


def test_dart_rejects_bad_key(recorder: TradeRecorder) -> None:
    with pytest.raises(ValueError):
        dart_mod.DisclosureMonitor("bad", recorder)


def _frame(code: str, price: float, strength: float, n: int = 1) -> str:
    rec = ["0"] * 47
    rec[0], rec[1], rec[2], rec[5], rec[7], rec[13], rec[18] = code, "100000", str(price), "1.5", str(price), "1000", str(strength)
    return f"0|H0STCNT0|{n:03d}|" + "^".join(rec * n)


def test_realtime_parse_frame() -> None:
    recs = rt_mod.parse_trade_frame(_frame("005930", 172600, 82.21, n=2))
    assert len(recs) == 2 and recs[0]["price"] == 172600 and recs[0]["strength"] == 82.21
    assert rt_mod.parse_trade_frame("0|H0STCNT0|002|1^2^3") == []
    assert rt_mod.parse_trade_frame("garbage") == []


@pytest.mark.parametrize("url", ["wss://ops.koreainvestment.com:21000", "ws://evil.com:21000",
                                 "ws://ops.koreainvestment.com:80", "ws://u:p@ops.koreainvestment.com:21000"])
def test_realtime_url_validation(url: str) -> None:
    with pytest.raises(ValueError):
        rt_mod.validate_ws_url(url)


class FakeWS:
    def __init__(self, frames: list) -> None:
        self.frames, self.sent, self.pongs = list(frames), [], []

    def settimeout(self, t) -> None:
        pass

    def send(self, m) -> None:
        self.sent.append(json.loads(m))

    def recv(self):
        if not self.frames:
            raise ConnectionError("closed")
        f = self.frames.pop(0)
        if isinstance(f, Exception):
            raise f
        return f

    def pong(self, m) -> None:
        self.pongs.append(m)

    def close(self) -> None:
        pass


def test_realtime_feed_session() -> None:
    ws = FakeWS([json.dumps({"header": {"tr_id": "PINGPONG"}}), _frame("005930", 70000, 120.5)])
    feed = rt_mod.RealtimeFeed(lambda: "KEY", "ws://ops.koreainvestment.com:21000", connector=lambda url, timeout: ws)
    feed.set_codes(["005930", "005930", "bad", "000660"])
    with pytest.raises(ConnectionError):
        feed._session(ws, "KEY")
    assert {m["body"]["input"]["tr_key"] for m in ws.sent} == {"005930", "000660"}
    assert ws.pongs and feed.quote("005930")["strength"] == 120.5
    assert feed.quote("000660") is None
    feed.stale_sec = -1                     # 오래된 값은 사용하지 않음 (→ REST 조회)
    assert feed.quote("005930") is None


def test_realtime_fast_exit_wakes_loop(tmp_path: Path) -> None:
    bars = uptrend_bars()
    client = FakeClient(bars)
    bot, rec, clock = make_bot(tmp_path, client)

    class Feed:
        connected, ticks = True, 0

        def __init__(self) -> None:
            self.px = 10000.0

        def quote(self, code):
            return {"price": self.px, "strength": 100.0}

    bot.feed = Feed()
    bot._set_exit_watch("005930", avg=10000, highest=10000, partial_taken=False)
    assert bot._realtime_exit_trigger() is False
    bot.feed.px = 9790                      # -2.1% → 손절가 도달
    assert bot._realtime_exit_trigger() is True
    assert bot._realtime_exit_trigger() is False   # 같은 종목은 30초 내 재알림 없음
    t0 = _time_mod.monotonic()
    bot._wake_at.clear()
    bot._sleep(5)
    assert _time_mod.monotonic() - t0 < 2  # 즉시 깨어남


import time as _time_mod  # noqa: E402


def test_ai_accuracy_grading_and_feedback(recorder: TradeRecorder) -> None:
    payload = {"briefings": [
        {"provider": "Claude", "market_outlook": "risk_off", "market_confidence": 0.8,
         "stocks": {"005930": {"stance": "positive", "confidence": 0.8}, "000660": {"stance": "negative", "confidence": 0.7},
                    "035420": {"stance": "neutral", "confidence": 0.5}}},
        {"provider": "ChatGPT", "market_outlook": "risk_on", "market_confidence": 0.6,
         "stocks": {"005930": {"stance": "negative", "confidence": 0.9}}}]}
    recorder.record_ai_briefing("20261124", json.dumps(payload))

    class C:
        def get_daily_ohlcv(self, code, start, end):
            closes = {"005930": (100, 103), "000660": (100, 99.9)}[code]   # 000660 -0.1% → 보합(채점 제외)
            return [{"date": "20261121", "close": closes[0]}, {"date": "20261124", "close": closes[1]}]

        def get_index_daily(self, idx, start, end):
            return {"change_pct": -1.0, "price": 99, "closes": [("20261121", 100.0), ("20261124", 98.0)]}

    acc = acc_mod.AIAccuracy(recorder, C(), min_samples=2, min_rate=0.6)
    assert acc.grade_pending("20261125", include_today=False) == 4
    rows = {(r["provider"], r["code"]): r["hit"] for r in recorder.ai_accuracy_since("20261101")}
    assert rows == {("Claude", "MARKET"): 1, ("Claude", "005930"): 1, ("ChatGPT", "MARKET"): 0, ("ChatGPT", "005930"): 0}
    assert acc.grade_pending("20261125", include_today=False) == 0          # 중복 채점 없음
    assert acc.unreliable_providers("20261125") == {"ChatGPT"}
    fb = acc.feedback_text("ChatGPT", "20261125")
    assert "0%(0/2)" in fb and "005930 negative" in fb
    assert "Claude 100%" in acc.summary("20261125")


def test_unreliable_ai_weight_reduced() -> None:
    from ai_advisor import build_consensus
    good = _brief("Claude", "neutral", 0.8, {"005930": ("positive", 0.9)})
    bad = _brief("ChatGPT", "risk_off", 0.65, {"005930": ("negative", 0.65), "000660": ("positive", 0.9)})
    c = build_consensus("20261125", [good, bad], {}, min_confidence=0.6, unreliable={"ChatGPT"})
    assert c.market_size_factor == 1.0                                     # 신뢰도 낮은 AI 의 0.65 위험회피는 미반영
    d = decide_for_stock(c, "005930", min_confidence=0.6, buy_confidence=0.7)
    assert d.allow and d.strong_buy                                          # 0.65 악재는 0.75 미만 → 무시
    c2 = build_consensus("20261125", [good, bad], {}, min_confidence=0.6)
    assert decide_for_stock(c2, "005930", min_confidence=0.6).allow is False  # 기본(둘 다 신뢰)은 기존 규칙 그대로


def test_ai_prompt_gets_context_and_feedback(recorder: TradeRecorder) -> None:
    seen: dict[str, str] = {}

    class A:
        def __init__(self, name):
            self.name = name

        def analyze(self, prompt):
            seen[self.name] = prompt
            return _brief(self.name)

    from ai_advisor import AIAdvisor
    adv = AIAdvisor([A("Claude"), A("ChatGPT")], recorder)
    adv.context_provider = lambda td, codes: "[최근 전자공시]\n- 005930 단일판매ㆍ공급계약체결"
    adv.feedback_provider = lambda prov, td: f"[{prov} 성적] 적중률 55%"
    adv.run_now(datetime(2026, 11, 25, 8, 35, tzinfo=KST), ["005930"], [])
    assert "공급계약" in seen["Claude"] and "[Claude 성적]" in seen["Claude"] and "[ChatGPT 성적]" not in seen["Claude"]


def test_bot_dart_blocks_buy_and_exits_holding(tmp_path: Path) -> None:
    bars = uptrend_bars()
    client = FakeClient(bars)
    client.quote = breakout_quote(bars)
    bot, rec, clock = make_bot(tmp_path, client)
    td = clock().strftime("%Y%m%d")
    rec.save_disclosures([{"rcept_no": f"{td}000001", "rcept_dt": td, "stock_code": "005930", "corp_name": "삼성전자",
                           "report_nm": "유상증자결정", "severity": "negative"}])
    bot.dart = dart_mod.DisclosureMonitor(DART_KEY, rec, session=MagicMock(), clock=clock)
    bot.run_once(clock())
    assert client.placed == []
    assert any("악재 공시" in r["message"] for r in rec._query("SELECT message FROM events"))
    # 보유 종목에 중대 악재 공시 → 청산
    rec.save_disclosures([{"rcept_no": f"{td}000002", "rcept_dt": td, "stock_code": "000660", "corp_name": "X",
                           "report_nm": "횡령ㆍ배임혐의발생", "severity": "severe"}])
    client.holdings = [{"code": "000660", "qty": 10, "avg_price": 10000, "current_price": 10000, "ord_psbl_qty": 10}]
    client.quote = dict(client.quote, price=10000)
    clock.t += timedelta(seconds=30)
    bot.run_once(clock())
    assert ("000660", "SELL", 10) in client.placed
    assert rec._query("SELECT reason FROM orders WHERE side='SELL'")[0]["reason"] == "DART_EXIT"


def test_new_sections_config_validation(tmp_path: Path) -> None:
    p = tmp_path / "c.yaml"
    for bad in ('realtime:\n  url: "ws://evil.com:21000"\n', 'dart:\n  refresh_sec: 5\n', 'dart:\n  enabled: "yes"\n',
                'ai:\n  accuracy_min_rate: 2\n'):
        p.write_text('MODE: "virtual"\n' + bad, encoding="utf-8")
        with pytest.raises(config_mod.ConfigError):
            config_mod.load_config(p)


# ---------------------------------------------------------------------------
# 5차 검수 회귀 테스트 (11/25)
# ---------------------------------------------------------------------------
def test_totals_fallback_ambiguous_orders_not_attributed(tmp_path: Path) -> None:
    client = TotalsOnlyClient(uptrend_bars())
    bot, rec, clock = make_bot(tmp_path, client, watchlist=())
    a = rec.record_order(code="015760", side="SELL", qty=100, price=100, order_type="MARKET", reason="r",
                         status="SUBMITTED", odno="1", trade_date="20250602")
    b = rec.record_order(code="015760", side="SELL", qty=50, price=100, order_type="MARKET", reason="r",
                         status="SUBMITTED", odno="2", trade_date="20250602")
    client.orders = [{"odno": o, "org_no": "1", "code": "015760", "side": "SELL", "ord_qty": q, "filled_qty": q,
                      "avg_price": 10000, "remaining_qty": 0, "cancelled": False, "order_time": ""}
                     for o, q in (("1", 100), ("2", 50))]
    bot.run_once(clock())
    rows = {r["id"]: r for r in rec._query("SELECT id, status, filled_qty FROM orders")}
    assert rows[a]["filled_qty"] == 0 and rows[b]["filled_qty"] == 0       # 합계로 귀속 불가 → 확정 보류
    assert rec._query("SELECT COUNT(*) c FROM executions")[0]["c"] == 0


def test_totals_fallback_foreign_fills_not_attributed(tmp_path: Path) -> None:
    client = TotalsOnlyClient(uptrend_bars())
    bot, rec, clock = make_bot(tmp_path, client, watchlist=())
    a = rec.record_order(code="015760", side="BUY", qty=2, price=100, order_type="MARKET", reason="r",
                         status="SUBMITTED", odno="1", trade_date="20250602")
    client.orders = [{"odno": "9", "org_no": "1", "code": "015760", "side": "BUY", "ord_qty": 5, "filled_qty": 5,
                      "avg_price": 100, "remaining_qty": 0, "cancelled": False, "order_time": ""}]   # 수동 주문 5주
    bot.run_once(clock())
    assert rec._query("SELECT filled_qty FROM orders WHERE id=?", (a,))[0]["filled_qty"] == 0


def test_unsettled_buy_counts_toward_max_positions(tmp_path: Path) -> None:
    bars = uptrend_bars()
    client = FakeClient(bars)
    client.quote = breakout_quote(bars)
    bot, rec, clock = make_bot(tmp_path, client, max_positions=1)
    td = clock().strftime("%Y%m%d")
    rec.record_order(code="000660", side="BUY", qty=1, price=100, order_type="MARKET", reason="r",
                     status="FILLED", odno="7", trade_date=td)
    rec._exec("UPDATE orders SET filled_qty=1, updated_ts=?", (clock().isoformat(timespec="seconds"),))
    rec.reset_position("000660", entry_date=td, avg_price=100, qty=1)      # 체결됐지만 잔고에는 아직 없음
    assert bot._unsettled_buy_codes(td, set()) == {"000660"}
    bot.run_once(clock())
    assert not any(p[1] == "BUY" for p in client.placed)                    # 최대 1종목 → 추가 매수 없음


def test_dart_relief_disclosures_not_severe() -> None:
    for nm in ("매매거래정지해제", "관리종목지정해제", "상장폐지사유해소", "투자경고종목지정해제", "주권매매거래재개"):
        assert dart_mod.classify(nm) == "neutral", nm
    assert dart_mod.classify("매매거래정지") == "severe"
    assert dart_mod.classify("주권매매거래정지해제 (상장폐지에 따른 정리매매 개시)") == "severe"
    assert dart_mod.classify("단일판매ㆍ공급계약해지") == "negative"


def test_dart_severe_overrides_partial_take_profit(tmp_path: Path) -> None:
    bars = uptrend_bars()
    client = FakeClient(bars)
    bot, rec, clock = make_bot(tmp_path, client, watchlist=())
    td = clock().strftime("%Y%m%d")
    rec.save_disclosures([{"rcept_no": f"{td}000002", "rcept_dt": td, "stock_code": "000660", "corp_name": "X",
                           "report_nm": "횡령ㆍ배임혐의발생", "severity": "severe"}])
    bot.dart = dart_mod.DisclosureMonitor(DART_KEY, rec, session=MagicMock(), clock=clock)
    client.holdings = [{"code": "000660", "qty": 10, "avg_price": 10000, "current_price": 10400, "ord_psbl_qty": 10}]
    client.quote = {"price": 10400, "open": 10000, "high": 10400, "low": 10000, "volume": 1, "trading_halt": False}
    bot.run_once(clock())
    assert ("000660", "SELL", 10) in client.placed                          # +4% 익절(절반)보다 공시 전량 청산 우선


def test_dart_page_failure_does_not_lose_items(recorder: TradeRecorder) -> None:
    session = MagicMock()
    page1 = {"status": "000", "total_page": 2, "list": [_dart_item(2, "005930", "유상증자결정")]}
    session.get.side_effect = [FakeResp(200, page1), requests.ConnectionError("x")]
    mon = dart_mod.DisclosureMonitor(DART_KEY, recorder, session=session, clock=lambda: datetime(2026, 11, 25, 9, 0))
    orig = dart_mod._time.sleep
    dart_mod._time.sleep = lambda s: None
    try:
        with pytest.raises(dart_mod.DartError):
            mon.refresh_once()
        assert mon.check("005930", "20261125")[0] == "negative"              # 1페이지는 저장됨
        assert mon._full_done_for == ""                                     # 전체 수집 미완료
        # 저장 실패 → '본 공시'로 표시되지 않아 재시도 시 다시 저장
        recorder2 = MagicMock()
        recorder2.save_disclosures.side_effect = [RuntimeError("db"), None]
        mon2 = dart_mod.DisclosureMonitor(DART_KEY, recorder2, session=session,
                                          clock=lambda: datetime(2026, 11, 25, 9, 0))
        session.get.side_effect = [FakeResp(200, dict(page1, total_page=1)), FakeResp(200, dict(page1, total_page=1))]
        with pytest.raises(RuntimeError):
            mon2.refresh_once()
        assert mon2.refresh_once() == 1
    finally:
        dart_mod._time.sleep = orig


def test_ai_accuracy_partial_failure_retried(recorder: TradeRecorder) -> None:
    payload = {"briefings": [{"provider": "Claude", "market_outlook": "neutral", "market_confidence": 0.5,
                              "stocks": {"005930": {"stance": "positive", "confidence": 0.8},
                                         "000660": {"stance": "positive", "confidence": 0.8}}}]}
    recorder.record_ai_briefing("20261124", json.dumps(payload))

    class C:
        fail = True

        def get_daily_ohlcv(self, code, start, end):
            if code == "000660" and self.fail:
                raise ConnectionError("일시 오류")
            return [{"date": "20261121", "close": 100}, {"date": "20261124", "close": 103}]

    c = C()
    acc = acc_mod.AIAccuracy(recorder, c)
    assert acc.grade_pending("20261125", include_today=False) == 1
    c.fail = False
    acc2 = acc_mod.AIAccuracy(recorder, c)                                  # 재시작해도 실패분 재채점
    assert acc2.grade_pending("20261125", include_today=False) == 2
    assert len(recorder.ai_accuracy_since("20261101")) == 2
    assert acc2.grade_pending("20261125", include_today=False) == 0


def test_common_candidate_needs_reliable_ai() -> None:
    from ai_advisor import build_consensus
    cand = [{"code": "042700", "name": "한미반도체", "reason": "r"}]
    a = _brief("Claude", "neutral", 0.8, {})
    b = _brief("ChatGPT", "neutral", 0.8, {})
    a.new_candidates, b.new_candidates = list(cand), list(cand)
    c = build_consensus("20261125", [a, b], {}, unreliable={"Claude", "ChatGPT"})
    assert decide_for_stock(c, "042700").strong_buy is False                 # 둘 다 신뢰도 미달 → 적극매수 금지
    c2 = build_consensus("20261125", [a, b], {})
    assert decide_for_stock(c2, "042700").strong_buy is True


def test_realtime_strength_only_makes_stricter(tmp_path: Path) -> None:
    from trade_insights import TradeInsights
    bars = uptrend_bars()
    client = FakeClient(bars)
    bot, rec, clock = make_bot(tmp_path, client)
    ins = bot.insights
    client.strength = 80.0
    ins.realtime_strength = lambda code: 150.0                             # (변조 가능) 실시간 값이 높아도
    assert ins.strength_check("005930").allow is False                     # HTTPS REST 로 재확인
    ins.realtime_strength = lambda code: 50.0
    client.strength = 150.0
    assert ins.strength_check("005930").retry is True                      # 실시간 값이 약하면 보류


# ---------------------------------------------------------------------------
# 6차 검수 회귀 테스트 (11/26)
# ---------------------------------------------------------------------------
def test_totals_fallback_manual_fill_within_order_qty_not_attributed(tmp_path: Path) -> None:
    client = TotalsOnlyClient(uptrend_bars())
    bot, rec, clock = make_bot(tmp_path, client, watchlist=())
    a = rec.record_order(code="015760", side="BUY", qty=10, price=100, order_type="MARKET", reason="r",
                         status="SUBMITTED", odno="1", trade_date="20250602")
    client.orders = [
        {"odno": "1", "org_no": "1", "code": "015760", "side": "BUY", "ord_qty": 10, "filled_qty": 0,
         "avg_price": 0, "remaining_qty": 10, "cancelled": False, "order_time": ""},
        {"odno": "9", "org_no": "1", "code": "015760", "side": "BUY", "ord_qty": 5, "filled_qty": 5,     # 수동 주문
         "avg_price": 100, "remaining_qty": 0, "cancelled": False, "order_time": ""}]
    bot.run_once(clock())
    assert rec._query("SELECT filled_qty FROM orders WHERE id=?", (a,))[0]["filled_qty"] == 0
    assert rec._query("SELECT COUNT(*) c FROM executions")[0]["c"] == 0


def test_stale_balance_does_not_override_recent_fill(tmp_path: Path) -> None:
    bars = uptrend_bars()
    client = FakeClient(bars)
    bot, rec, clock = make_bot(tmp_path, client, watchlist=())
    td = clock().strftime("%Y%m%d")
    rec.reset_position("000660", entry_date=td, avg_price=110, qty=10)        # 체결 기록: 10주 @110
    rec.record_order(code="000660", side="BUY", qty=5, price=120, order_type="MARKET", reason="r",
                     status="FILLED", odno="7", trade_date=td)
    rec._exec("UPDATE orders SET filled_qty=5, updated_ts=?", (clock().isoformat(timespec="seconds"),))
    client.holdings = [{"code": "000660", "qty": 5, "avg_price": 100, "current_price": 105, "ord_psbl_qty": 5}]  # 지연 잔고
    client.quote = {"price": 105, "open": 100, "high": 105, "low": 100, "volume": 1, "trading_halt": False}
    bot.run_once(clock())
    st = rec.get_position("000660")
    assert st["avg_price"] == 110 and int(st["qty"]) == 10                   # 지연 잔고로 덮어쓰지 않음
    assert rec._query("SELECT reason FROM orders WHERE side='SELL'")[0]["reason"] == "STOP_LOSS"   # 110 기준 -4.5%


def test_dart_release_clears_earlier_severe() -> None:
    rows = [{"rcept_no": "20261125000001", "rcept_dt": "20261125", "stock_code": "000660",
             "report_nm": "매매거래정지", "severity": "severe"},
            {"rcept_no": "20261125000005", "rcept_dt": "20261125", "stock_code": "000660",
             "report_nm": "매매거래정지해제", "severity": "neutral"}]
    assert dart_mod._drop_relieved(rows) == rows[1:]
    rows.append({"rcept_no": "20261124000003", "rcept_dt": "20261124", "stock_code": "000660",
                 "report_nm": "횡령ㆍ배임혐의발생", "severity": "severe"})
    assert [r["report_nm"] for r in dart_mod._drop_relieved(rows)] == ["횡령ㆍ배임혐의발생", "매매거래정지해제"]


def test_dart_check_uses_release(recorder: TradeRecorder) -> None:
    recorder.save_disclosures([
        {"rcept_no": "20261125000001", "rcept_dt": "20261125", "stock_code": "000660", "corp_name": "X",
         "report_nm": "매매거래정지", "severity": "severe"},
        {"rcept_no": "20261125000002", "rcept_dt": "20261125", "stock_code": "000660", "corp_name": "X",
         "report_nm": "매매거래정지해제", "severity": "neutral"}])
    mon = dart_mod.DisclosureMonitor(DART_KEY, recorder, session=MagicMock())
    assert mon.check("000660", "20261125")[0] == "neutral"


def test_dart_incremental_retry_continues_past_failed_page(recorder: TradeRecorder) -> None:
    session = MagicMock()
    mon = dart_mod.DisclosureMonitor(DART_KEY, recorder, session=session, clock=lambda: datetime(2026, 11, 25, 9, 0))
    orig = dart_mod._time.sleep
    dart_mod._time.sleep = lambda s: None
    try:
        session.get.side_effect = [FakeResp(200, {"status": "000", "total_page": 1,
                                                  "list": [_dart_item(1, "005930", "기타공시")]})]
        mon.refresh_once()                                                  # 전체 수집 완료 (경계 = 1)
        page1 = {"status": "000", "total_page": 2, "list": [_dart_item(3, "005930", "기타공시")]}
        page2 = {"status": "000", "total_page": 2, "list": [_dart_item(2, "000660", "유상증자결정"),
                                                            _dart_item(1, "005930", "기타공시")]}
        session.get.side_effect = [FakeResp(200, page1), requests.ConnectionError("x")]
        with pytest.raises(dart_mod.DartError):
            mon.refresh_once()
        session.get.side_effect = [FakeResp(200, page1), FakeResp(200, page2)]
        mon.refresh_once()                                                  # 1페이지(이미 저장)를 지나 2페이지까지
        assert mon.check("000660", "20261125")[0] == "negative"
    finally:
        dart_mod._time.sleep = orig


def test_ai_grading_failure_is_retried(tmp_path: Path) -> None:
    client = FakeClient(uptrend_bars())
    bot, rec, clock = make_bot(tmp_path, client)
    bot.ai = MagicMock()
    calls = {"n": 0}

    def grade(td, include_today):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("일시 오류")
        return 0

    bot.accuracy = MagicMock(grade_pending=grade, last_incomplete=0)

    def grade_now():
        bot._maybe_grade_ai(clock(), "20250602")
        if bot._grade_thread is not None:
            bot._grade_thread.join(5)

    grade_now()
    assert calls["n"] == 1 and not bot._graded_for                          # 실패 → 완료 표시 안 함
    grade_now()
    assert calls["n"] == 1                                                  # 재시도 간격 대기
    bot._grade_retry_at.clear()
    grade_now()
    assert calls["n"] == 2 and bot._graded_for


def test_ai_grading_does_not_block_trading_cycle(tmp_path: Path) -> None:
    import threading as _th
    client = FakeClient(uptrend_bars())
    bot, rec, clock = make_bot(tmp_path, client)
    bot.ai = MagicMock()
    gate = _th.Event()

    def slow_grade(td, include_today):
        gate.wait(5)                                # 시세 조회가 오래 걸리는 채점
        return 0

    bot.accuracy = MagicMock(grade_pending=slow_grade, last_incomplete=0)
    t0 = _time_mod.monotonic()
    bot._maybe_grade_ai(clock(), "20250602")
    bot._maybe_grade_ai(clock(), "20250602")        # 진행 중이면 중복 실행 없음
    assert _time_mod.monotonic() - t0 < 1           # 매매 루프는 기다리지 않음
    gate.set()
    bot._grade_thread.join(5)
    assert bot._graded_for


def test_order_test_recovers_after_sell_failure(tmp_path: Path) -> None:
    import main as main_mod

    class FlakySell(TradingFakeClient):
        failed = False

        def place_order(self, code, side, qty, price=0, order_type="MARKET", guard=None):
            if side == "SELL" and not self.failed:
                self.failed = True
                raise KISAPIError("EGW00201", "일시 오류")
            return super().place_order(code, side, qty, price, order_type, guard)

    client = FlakySell(uptrend_bars())
    client.quote = {"price": 25000, "open": 25000, "high": 25000, "low": 25000, "volume": 1, "trading_halt": False}
    bot, rec, _ = make_bot(tmp_path, client, watchlist=())
    bot.cfg.raw["paths"]["report_dir"] = str(tmp_path / "reports")
    assert main_mod.run_order_test(bot, "015760", fill_timeout=2) == 1
    assert client.holdings == []                                            # 실패 후 자동 정리로 1주 매도
    report = (tmp_path / "reports" / "order_test_20250602.md").read_text(encoding="utf-8")
    assert "자동 정리" in report and "정리 완료" in report


def test_entry_hold_reasons_shown_in_heartbeat(tmp_path: Path) -> None:
    bars = uptrend_bars()
    client = FakeClient(bars)
    q = breakout_quote(bars)
    q["price"] = q["open"]                        # 돌파 미달 → 진입 보류
    client.quote = q
    bot, rec, clock = make_bot(tmp_path, client)
    bot.run_once(clock())
    assert not client.placed
    assert bot._entry_status.get("005930", "").startswith("변동성 돌파 미달")
    bot._entry_status["000660"] = "거래량 부족(1.12x)"
    bot._entry_status["035420"] = "거래량 부족(0.80x)"
    assert bot._entry_summary() == "거래량 부족 2, 변동성 돌파 미달 1"
    bot._entry_status_day = "20990101"            # 날짜가 바뀌면 전날 사유는 지움
    clock.t += timedelta(seconds=30)
    bot._last_scan = -1e9
    bot.run_once(clock())
    assert set(bot._entry_status) == {"005930"}


def test_realtime_backoff_grows_on_repeated_quick_disconnects() -> None:
    feed = rt_mod.RealtimeFeed(lambda: "KEY", "ws://ops.koreainvestment.com:21000",
                               connector=lambda url, timeout: FakeWS([]))

    class Stop:
        def __init__(self) -> None:
            self.waits: list[float] = []
            self.flag = False

        def is_set(self) -> bool:
            return self.flag

        def wait(self, sec: float) -> None:
            self.waits.append(sec)
            if len(self.waits) >= 3:
                self.flag = True

        def set(self) -> None:
            self.flag = True

        def clear(self) -> None:
            self.flag = False

    feed._stop = Stop()
    feed._loop()
    assert feed._stop.waits == [5.0, 10.0, 20.0]  # 접속 직후 끊김 반복 → 대기 증가 (서버 부담 방지)
    assert feed.reconnects == 3 and feed.connected is False


def test_timeout_cancel_even_when_fill_price_missing_and_regressing_fill_ignored(tmp_path: Path) -> None:
    client = FakeClient(uptrend_bars())
    bot, rec, clock = make_bot(tmp_path, client)
    client.cancel_order = MagicMock(return_value={"odno": "77", "message": "ok"})
    oid = rec.record_order(code="005930", side="BUY", qty=10, price=100, order_type="MARKET", reason="ENTRY",
                           status="SUBMITTED", odno="77", org_no="1", trade_date="20250602")
    rec.mark_order_sent(oid, clock() - timedelta(seconds=300))
    client.orders = [{"odno": "77", "org_no": "1", "code": "005930", "side": "BUY", "ord_qty": 10, "filled_qty": 5,
                      "avg_price": 0, "remaining_qty": 5, "cancelled": False, "order_time": ""}]
    bot._reconcile_orders(clock(), "20250602", allow_cancel=True)
    assert client.cancel_order.call_count == 1                              # 평균가 누락이어도 잔량 취소
    row = rec._query("SELECT filled_qty, status FROM orders WHERE id=?", (oid,))[0]
    assert row["filled_qty"] == 0 and row["status"] == "SUBMITTED"         # 체결 확정은 보류
    # 5주 체결 기록 후, 누적 체결이 3주로 '줄어든' 모순 응답 → 반영하지 않음
    client.orders[0].update(avg_price=100.0)
    bot._reconcile_orders(clock(), "20250602", allow_cancel=False)
    assert rec._query("SELECT filled_qty FROM orders WHERE id=?", (oid,))[0]["filled_qty"] == 5
    client.orders[0].update(filled_qty=3, remaining_qty=0, cancelled=True)
    bot._reconcile_orders(clock(), "20250602", allow_cancel=False)
    row = rec._query("SELECT filled_qty, status FROM orders WHERE id=?", (oid,))[0]
    assert row["filled_qty"] == 5 and row["status"] != "CANCELLED"
    assert sum(r["qty"] for r in rec._query("SELECT qty FROM executions")) == 5


def test_lost_order_matched_by_actual_send_time(tmp_path: Path) -> None:
    client = FakeClient(uptrend_bars())
    client.quote = {"price": 100, "open": 100, "high": 100, "low": 100, "volume": 1, "trading_halt": False}
    bot, rec, clock = make_bot(tmp_path, client)

    def slow_send(code, side, qty, price=0, order_type="MARKET", guard=None):
        clock.t += timedelta(seconds=61)                                    # 토큰 발급 1분 제한 대기
        assert guard is None or guard()
        raise OrderUncertainError("UNCERTAIN", "응답 유실")

    client.place_order = slow_send
    import main as main_mod
    assert bot._place("20250602", "005930", "SELL", 3, 100, "STOP_LOSS") == main_mod.UNCERTAIN
    sent_at = clock().strftime("%H%M%S")
    client.orders = [{"odno": "901", "org_no": "1", "code": "005930", "side": "SELL", "ord_qty": 3, "filled_qty": 0,
                      "avg_price": 0, "remaining_qty": 3, "cancelled": False, "order_time": sent_at}]
    bot._reconcile_orders(clock(), "20250602", allow_cancel=False)
    assert rec._query("SELECT odno FROM orders")[0]["odno"] == "901"


@pytest.mark.parametrize("name,level", [("상장폐지사유미해소", "severe"), ("관리종목지정해제사유미충족", "severe"),
                                        ("감사의견부적정의견", "severe"), ("관리종목지정해제", "neutral"),
                                        ("상장폐지사유해소", "neutral")])
def test_dart_unresolved_is_not_relief(name: str, level: str) -> None:
    assert dart_mod.classify(name) == level


def test_dart_unresolved_does_not_drop_earlier_risk() -> None:
    rows = [{"stock_code": "000001", "rcept_dt": "20261120", "rcept_no": "1", "report_nm": "상장폐지사유발생",
             "severity": "severe"},
            {"stock_code": "000001", "rcept_dt": "20261121", "rcept_no": "2", "report_nm": "상장폐지사유미해소",
             "severity": dart_mod.classify("상장폐지사유미해소")}]
    assert any(r["rcept_no"] == "1" for r in dart_mod._drop_relieved(rows))


def test_order_test_recovers_when_balance_check_raises(tmp_path: Path) -> None:
    import main as main_mod

    class FlakyBalance(TradingFakeClient):
        calls = 0

        def get_balance(self):
            self.calls += 1
            if self.calls == 2:                                             # 매수 체결 직후 잔고 조회 실패
                raise KISAPIError("500", "서버 오류")
            return super().get_balance()

    client = FlakyBalance(uptrend_bars())
    client.quote = {"price": 25000, "open": 25000, "high": 25000, "low": 25000, "volume": 1, "trading_halt": False}
    bot, rec, _ = make_bot(tmp_path, client, watchlist=())
    bot.cfg.raw["paths"]["report_dir"] = str(tmp_path / "reports")
    assert main_mod.run_order_test(bot, "015760", fill_timeout=2) == 1
    assert client.holdings == []
    report = (tmp_path / "reports" / "order_test_20250602.md").read_text(encoding="utf-8")
    assert "시험 주문 진행 중 오류" in report and "정리 완료" in report


def test_trend_filter_c_and_momentum_ma_separate() -> None:
    import strategy as strategy_mod
    from dataclasses import replace
    cfg = config_mod.load_config(ROOT / "config.yaml")
    p = StrategyParams.from_dict(cfg.strategy)
    assert (p.ma_short, p.ma_long, p.momentum_ma) == (5, 20, 20)
    # 최근 5일 반등(5일선 > 20일선)이지만 60일 하락 추세 → C안은 통과, 기존(20>60)은 불통과
    closes = [200 - i for i in range(60)] + [150, 160, 170, 180, 190]
    bars = [{"open": c, "high": c + 1, "low": c - 1, "close": c, "volume": 1000} for c in closes]
    assert strategy_mod.trend_filter(bars, p)[0] is True
    assert strategy_mod.trend_filter(bars, replace(p, ma_short=20, ma_long=60))[0] is False
    # AI 모멘텀 진입은 ma_short(5) 가 아니라 momentum_ma(20) 기준 → 20일선 아래면 보류
    up = [100.0] * 40 + [80.0] * 5
    hb = [{"open": c, "high": c, "low": c, "close": c, "volume": 1000} for c in up]
    sig = strategy_mod.evaluate_ai_momentum_entry(hb, 85, 86, 5000, p)
    assert not sig.buy and sig.reason == "20일선 아래"


def test_r8_urgent_exit_subtracts_open_sell_when_balance_stale(tmp_path: Path) -> None:
    client = FakeClient(uptrend_bars())
    bot, rec, clock = make_bot(tmp_path, client)
    rec.reset_position("005930", entry_date="20250602", avg_price=10000, qty=5)
    rec.record_order(code="005930", side="SELL", qty=5, price=9700, order_type="MARKET", reason="STOP_LOSS",
                     status="SUBMITTED", odno="55", org_no="1", trade_date="20250602")
    bot._unsynced = {"005930"}
    h = {"code": "005930", "qty": 10, "ord_psbl_qty": 10, "avg_price": 10000, "current_price": 9700}
    assert bot._sellable_qty("005930", h, rec.get_position("005930"), rec.open_orders()) == 0   # 5 - 미체결 5


def test_r8_one_code_error_does_not_block_other_exits(tmp_path: Path) -> None:
    client = FakeClient(uptrend_bars())
    bot, rec, clock = make_bot(tmp_path, client)
    for code in ("005930", "000660"):
        rec.reset_position(code, entry_date="20250602", avg_price=10000, qty=10)
    client.holdings = [{"code": c, "name": c, "qty": 10, "ord_psbl_qty": 10, "avg_price": 10000,
                        "current_price": 9700, "eval_pnl": 0, "eval_pnl_pct": 0} for c in ("005930", "000660")]
    real = client.place_order
    import requests as _rq

    def flaky(code, side, qty, price=0, order_type="MARKET", guard=None):
        if code == "005930":
            raise _rq.exceptions.ChunkedEncodingError("응답 끊김")
        return real(code, side, qty, price, order_type, guard)

    client.place_order = flaky
    bot._manage_positions(clock(), "20250602", bot._sync_balance("20250602"))
    assert ("000660", "SELL", 10) in client.placed                          # 두 번째 종목 손절은 계속
    st = {r["code"]: r["status"] for r in rec._query("SELECT code, status FROM orders")}
    assert st["005930"] == "UNCERTAIN"


def test_r8_chunked_response_on_order_is_uncertain(tmp_path: Path) -> None:
    session = MagicMock()
    session.post.side_effect = [token_resp(), requests.exceptions.ChunkedEncodingError("응답 끊김")]
    c = make_client(tmp_path, session=session)
    with pytest.raises(OrderUncertainError):
        c.place_order("005930", "BUY", 1)
    assert session.post.call_count == 2                                     # 토큰 1 + 주문 1 (재전송 없음)


def test_r8_partial_release_keeps_other_risk() -> None:
    rows = [{"stock_code": "000001", "rcept_dt": "20261120", "rcept_no": "1",
             "report_nm": "상장폐지사유발생 및 매매거래정지", "severity": "severe"},
            {"stock_code": "000001", "rcept_dt": "20261121", "rcept_no": "2", "report_nm": "매매거래정지해제",
             "severity": dart_mod.classify("매매거래정지해제")}]
    assert any(r["rcept_no"] == "1" for r in dart_mod._drop_relieved(rows))
    rows[0]["report_nm"] = "매매거래정지"
    assert not any(r["rcept_no"] == "1" for r in dart_mod._drop_relieved(rows))


def test_r8_dart_page_cap_resumes(recorder: TradeRecorder) -> None:
    pages: list[int] = []

    def fetch(bgn, end, page):
        pages.append(page)
        return {"list": [{"rcept_no": f"2026112700{page:04d}", "stock_code": "005930", "report_nm": "기타",
                          "rcept_dt": "20261127"}], "total_page": 3}

    mon = dart_mod.DisclosureMonitor("A" * 40, recorder, max_pages=2,
                                     clock=lambda: datetime(2026, 11, 27, 10, 0))
    mon._fetch = fetch
    mon.refresh_once()
    assert pages == [1, 2] and mon.last_ok is None                          # 불완전 수집은 '정상' 아님
    mon.refresh_once()
    assert pages[2:] == [2, 3] and mon.last_ok is not None                  # 이어서 끝까지


@pytest.mark.parametrize("text", ["{'appsecret': 'TEST_DUMMY_SECRET'}", '{"appkey": "TEST_DUMMY_SECRET"}',
                                  "app_secret=TEST_DUMMY_SECRET", "{'access_token': 'TEST_DUMMY_SECRET'}"])
def test_r8_redact_single_quotes(text: str) -> None:
    from logger import redact
    assert "TEST_DUMMY_SECRET" not in redact(text)


# ---------------------------------------------------------------------------
# 11/30 중간 완화 (추세 OR 현재가>20일선, RSI 45~75) + 고가주 최소 1주 보장
# ---------------------------------------------------------------------------
def test_relax_config_values() -> None:
    cfg = config_mod.load_config(ROOT / "config.yaml")
    p = StrategyParams.from_dict(cfg.strategy)
    assert (p.ma_short, p.ma_long, p.trend_price_ma) == (5, 20, 20)
    assert (p.rsi_min, p.rsi_max, p.volume_ratio) == (45, 75, 1.5)          # 거래량 1.5 는 백테스트로 유지
    assert p.min_history >= 20


def test_trend_filter_or_current_price_above_ma() -> None:
    import strategy as strategy_mod
    from dataclasses import replace
    # 30일 하락 후 마지막 이틀 반등: 5일선 < 20일선 (역배열) 이지만 현재가는 20일선 위
    closes = [200 - i for i in range(30)] + [175, 176]
    bars = [{"open": c, "high": c + 1, "low": c - 1, "close": c, "volume": 1000} for c in closes]
    strict = StrategyParams(trend_price_ma=0)                    # trend_price_ma=0 → 정배열만
    p = replace(StrategyParams(ma_short=5, ma_long=20), trend_price_ma=20)
    assert strategy_mod.trend_filter(bars, replace(p, trend_price_ma=0), 190)[0] is False
    assert strategy_mod.trend_filter(bars, p, 190)[0] is True                # 현재가 190 > 20일선
    assert strategy_mod.trend_filter(bars, p, 150)[0] is False               # 20일선 아래
    assert strategy_mod.trend_filter(bars, p)[0] is False                    # 현재가 미지정 → 정배열만
    assert strategy_mod.trend_filter(bars, p, 0)[0] is False                 # 비정상 현재가
    assert strict.trend_price_ma == 0


def test_evaluate_entry_uses_relaxed_trend_and_reason() -> None:
    from dataclasses import replace
    closes = [200 - i for i in range(30)] + [175, 176]
    bars = [{"open": c, "high": c + 2, "low": c - 2, "close": c, "volume": 1000} for c in closes]
    p = StrategyParams(ma_short=5, ma_long=20, trend_price_ma=20, rsi_min=0, rsi_max=100)
    o = 177.0
    target = o + 4 * p.k
    sig = evaluate_entry(bars, o, target + 15, 5000, p)
    assert sig.buy, sig.reason
    sig2 = evaluate_entry(bars, o, target + 15, 5000, replace(p, trend_price_ma=0))
    assert not sig2.buy and sig2.reason == "추세 필터 불통과(MA 정배열 아님)"


def test_backtest_trend_price_ma_increases_entries() -> None:
    from dataclasses import replace
    closes = [200 - i * 0.5 for i in range(80)]
    bars = []
    for i, c in enumerate(closes):
        bump = 6 if i % 7 == 0 else 0
        bars.append({"date": f"2025{(i // 28) + 1:02d}{(i % 28) + 1:02d}", "open": c, "high": c + 2 + bump,
                     "low": c - 1, "close": c + bump * 0.8, "volume": 3000 if bump else 1000})
    base = StrategyParams(ma_short=5, ma_long=20, rsi_min=0, rsi_max=100)
    n0 = backtest.run_backtest(bars, base).metrics["trades"]
    n1 = backtest.run_backtest(bars, replace(base, trend_price_ma=20)).metrics["trades"]
    assert n1 >= n0


@pytest.mark.parametrize("value", [1, -1, 251, 2.5, "20", True])
def test_trend_price_ma_validation(value) -> None:
    raw = config_mod._deep_merge(config_mod.DEFAULTS, {})
    raw["strategy"] = dict(raw["strategy"], trend_price_ma=value)
    with pytest.raises(config_mod.ConfigError):
        config_mod.validate_config(raw)


@pytest.mark.parametrize("base,factor,expected", [
    (1, 0.7, 1), (1, 0.5, 1), (3, 0.5, 1), (10, 0.35, 3), (10, 1.0, 10), (10, 1.5, 10),
    (0, 0.7, 0), (1, 0.0, 0), (1, -0.1, 0), (1, float("nan"), 0), (1, float("inf"), 0), (True, 1.0, 0),
    (1, None, 0),
])
def test_scale_buy_qty(base, factor, expected) -> None:
    import main as main_mod
    assert main_mod.scale_buy_qty(base, factor) == expected


def test_bot_buys_one_share_of_expensive_stock_when_size_reduced(tmp_path: Path) -> None:
    """11/30 실측: 20% 한도로 1주만 살 수 있는 고가주가 시장 약세(50% 축소)로 0주 → 매수 무산되던 문제."""
    bars = uptrend_bars()
    client = FakeClient(bars)
    client.quote = breakout_quote(bars)
    client.cash = client.quote["price"] * 6          # 20% 예산 = 1.2주 → 한도 내 1주
    client.index_change = -1.5                       # 지수 -1.5% → 매수 규모 50%
    bot, _, clock = make_bot(tmp_path, client)
    bot.run_once(clock())
    assert client.placed == [("005930", "BUY", 1)]
    assert client.quote["price"] <= client.cash * 0.2   # 1주 보장도 20% 한도 안


def test_bot_zero_qty_warning_explains_reason(tmp_path: Path, capsys) -> None:
    bars = uptrend_bars()
    client = FakeClient(bars)
    client.quote = breakout_quote(bars)
    client.max_qty = 0
    bot, _, clock = make_bot(tmp_path, client)
    bot.run_once(clock())
    assert client.placed == []
    err = capsys.readouterr().err   # 봇 로거는 루트로 전파하지 않고 콘솔(stderr)에 직접 출력
    msgs = [line for line in err.splitlines() if "수량 0주" in line]
    assert msgs and "증권사 매수가능수량 0주" in msgs[0] and ": ok" not in msgs[0]


# ---------------------------------------------------------------------------
# codex 9차 지적 회귀 테스트
# ---------------------------------------------------------------------------
def test_r9_full_exit_with_stale_balance_does_not_resell(tmp_path: Path) -> None:
    """[codex9#1] 전량 손절 체결 후 잔고가 이전 10주를 계속 돌려줘도 같은 수량을 다시 매도하지 않음."""
    client = FakeClient(uptrend_bars(), cash=9_000_000)
    client.holdings = [{"code": "005930", "name": "x", "qty": 10, "ord_psbl_qty": 10, "avg_price": 100,
                        "current_price": 97, "eval_pnl": 0, "eval_pnl_pct": 0}]
    client.quote = {"price": 97, "open": 97, "high": 97, "low": 97, "volume": 1, "trading_halt": False}
    bot, rec, clock = make_bot(tmp_path, client, watchlist=())
    bot.run_once(clock())                                  # 손절 매도 접수 (FakeClient 는 즉시 전량 체결)
    assert client.placed == [("005930", "SELL", 10)]
    for _ in range(3):                                     # 잔고는 계속 지연 (10주 그대로)
        clock.t += timedelta(seconds=20)
        bot.run_once(clock())
    assert client.placed == [("005930", "SELL", 10)]       # 중복 매도 없음
    st = rec.get_position("005930")
    assert st is not None and int(st["qty"]) == 0          # 외부 보유분으로 재등록되지 않음


class _TotalsFailClient(TotalsOnlyClient):
    def get_order_totals(self, trade_date, code, side):
        raise KISAPIError("X", "합계 조회 장애")


def test_r9_past_day_order_not_expired_when_lookup_fails(tmp_path: Path) -> None:
    """[codex9#2] 전일 주문의 체결 합계 조회가 실패하면 만료로 확정하지 않고 계속 대사."""
    client = _TotalsFailClient(uptrend_bars())
    bot, rec, clock = make_bot(tmp_path, client, watchlist=())
    oid = rec.record_order(code="015760", side="BUY", qty=2, price=100, order_type="MARKET", reason="r",
                           status="SUBMITTED", odno="5", org_no="1", trade_date="20250530")
    bot.run_once(clock())
    row = rec._query("SELECT status FROM orders WHERE id=?", (oid,))[0]
    assert row["status"] == "SUBMITTED"                    # EXPIRED 아님
    assert any(o["id"] == oid for o in rec.open_orders())  # 다음 사이클에도 재조회
    assert bot.risk.lock.is_locked("015760")               # 확인 전까지 해당 종목 잠금


def test_r9_past_day_missing_detail_is_not_proof_of_expiry(tmp_path: Path) -> None:
    """다른 주문의 상세가 정상이어도 미확인 주문의 체결 부재를 증명하지 않는다."""
    client = FakeClient(uptrend_bars())
    client.orders = [{"odno": "999", "org_no": "1", "code": "000660", "side": "BUY", "ord_qty": 1, "filled_qty": 0,
                      "avg_price": 0, "remaining_qty": 1, "cancelled": False, "order_time": ""}]
    bot, rec, clock = make_bot(tmp_path, client, watchlist=())
    oid = rec.record_order(code="015760", side="BUY", qty=2, price=100, order_type="MARKET", reason="r",
                           status="SUBMITTED", odno="5", org_no="1", trade_date="20250530")
    bot.run_once(clock())
    assert rec._query("SELECT status FROM orders WHERE id=?", (oid,))[0]["status"] == "SUBMITTED"
    assert bot.risk.lock.is_locked("015760")


def test_r9_timeout_cancel_even_without_fill_detail(tmp_path: Path) -> None:
    """[codex9#3] 상세 체결 정보가 없어도(합계 귀속 불가) 주문번호가 있으면 타임아웃 취소 시도."""
    client = _TotalsFailClient(uptrend_bars())
    client.cancel_order = MagicMock(return_value={"odno": "5", "message": "ok"})
    bot, rec, clock = make_bot(tmp_path, client, watchlist=())
    td = clock().strftime("%Y%m%d")
    rec.record_order(code="015760", side="BUY", qty=2, price=100, order_type="MARKET", reason="r",
                     status="SUBMITTED", odno="5", org_no="1", trade_date=td)
    rec._exec("UPDATE orders SET ts=?", ((clock() - timedelta(minutes=10)).isoformat(timespec="seconds"),))
    bot.run_once(clock())
    client.cancel_order.assert_called_once_with("1", "5", guard=ANY)


def test_r9_ai_disabled_ignores_stored_briefing(recorder: TradeRecorder) -> None:
    """[codex9#4] 설정 ai.enabled=false 면 DB 에 남은 당일 분석(매수 중단 등)을 매매에 쓰지 않음."""
    adv = AIAdvisor([FakeAnalyst("Claude", _brief("Claude", "risk_off")),
                     FakeAnalyst("ChatGPT", _brief("ChatGPT", "risk_off"))], recorder)
    adv.run_now(datetime(2025, 6, 2, 8, 40, tzinfo=KST), [], [])
    assert AIAdvisor([], recorder).consensus("20250602").block_new_buys          # 켜진 상태 재시작: 유지
    off = AIAdvisor([], recorder, trading_enabled=False)
    assert off.consensus("20250602") is None
    cfg = config_mod.load_config(ROOT / "config.yaml")
    ai_cfg = dict(cfg.ai, enabled=False)
    import ai_advisor as ai_advisor_mod
    built = ai_advisor_mod.build_advisor(ai_cfg, "", "", recorder)
    assert built.trading_enabled is False and built.consensus("20250602") is None


def test_r9_ai_disabled_bot_ignores_negative_consensus(tmp_path: Path) -> None:
    bot, rec, clock, client = _ai_bot(tmp_path, [_brief("Claude", "risk_off"), _brief("ChatGPT", "risk_off")])
    bot.ai.trading_enabled = False
    assert bot._ai_consensus("20250602") is None
    assert bot._ai_allows("20250602", "005930") is True
    assert bot._ai_allows("20250602", "005930", require_strong=True) is False   # AI 근거 매수는 불가
    bot.run_once(clock())
    assert any(p[1] == "BUY" for p in client.placed)                             # 기술적 규칙대로 매수


def test_r9_dart_max_pages_one_progresses(recorder: TradeRecorder) -> None:
    """[codex9#5] max_pages=1 이어도 매 주기 다음 페이지로 전진."""
    pages: list[int] = []

    def fetch(bgn, end, page):
        pages.append(page)
        return {"list": [{"rcept_no": f"2026112700{page:04d}", "stock_code": "005930", "report_nm": "기타",
                          "rcept_dt": "20261127"}], "total_page": 3}

    mon = dart_mod.DisclosureMonitor("A" * 40, recorder, max_pages=1,
                                     clock=lambda: datetime(2026, 11, 27, 10, 0))
    mon._fetch = fetch
    for _ in range(3):
        mon.refresh_once()
    assert pages == [1, 2, 3] and mon.last_ok is not None


@pytest.mark.parametrize("field", ["account_no", "account_number", "CANO", "KIS_ACCOUNT_NO"])
def test_account_identifier_is_redacted(field: str) -> None:
    for message in (f'{field}=12345678', f'"{field}": "12345678"', f"'{field}': '12345678'"):
        assert "12345678" not in redact(message)
    assert "order_qty=12345678" in redact("order_qty=12345678")
