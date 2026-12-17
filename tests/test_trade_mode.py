"""Synthetic tests only. Exercise both source and the isolated runtime bundle."""
from datetime import datetime, timedelta
from unittest.mock import MagicMock
from pathlib import Path
import json
import sys

import pytest

import desktop_profile as profile
import trade_mode as desk
from config import DEFAULTS, KST, ConfigError
from kis_api import OrderBlockedError, PATHS
from test_bot import make_client, token_resp, FakeResp

NOW = datetime(2026, 12, 17, 10, 0, tzinfo=KST)
DAY = NOW.date()


@pytest.fixture
def data(tmp_path,monkeypatch):
    doc = tmp_path / "synthetic.txt"
    doc.write_bytes(b"synthetic")
    monkeypatch.setattr(desk, "now_kst", lambda: NOW)
    monkeypatch.setattr(desk, "ROOT", tmp_path)
    monkeypatch.setattr(desk, "home", lambda: tmp_path / "state")
    return dict(credentials=dict(app_key="demo",app_secret="demo",
                                 account_no="1234"+"5678",account_prdt_cd="01",dart_key="a"*40),
                codes=["000001"],rates=dict(buy_fee_pct=.02,sell_fee_pct=.02,sell_tax_pct=.2),
                evidence=str(doc),sha256=profile.digest(doc),
                valid_from="2026-12-01",valid_through="2026-12-31")


def test_vault_confidentiality_and_tamper(data,tmp_path):
    password = "dummy" * 4
    profile.save(tmp_path, data, password)
    file = tmp_path/profile.VAULT
    assert b"credentials" not in file.read_bytes()
    assert profile.load(tmp_path, password) == data
    with pytest.raises(profile.Blocked):
        profile.load(tmp_path, password+"x")
    file.write_bytes(file.read_bytes()[:-1])
    with pytest.raises(profile.Blocked):
        profile.load(tmp_path, password)


@pytest.mark.parametrize("broken",["date","sha","negative","bool","missing","nan","issuer","account","ai","paper"])
def test_incomplete_costs_or_profile_never_accepted(data,tmp_path,broken):
    if broken == "date": data["valid_through"]="2026-12-16"
    if broken == "sha": Path(data["evidence"]).write_bytes(b"replacement")
    if broken == "negative": data["rates"]["buy_fee_pct"]=-.01
    if broken == "bool": data["rates"]["sell_tax_pct"]=True
    if broken == "missing": del data["rates"]["sell_fee_pct"]
    if broken == "nan": data["rates"]["sell_fee_pct"]=float("nan")
    if broken == "issuer": data["broker_rates_verified"]=True
    if broken == "account": data["credentials"]["account_prdt_cd"]="02"
    if broken == "ai": data["credentials"]["anthropic_key"]="unexpected"
    if broken == "paper": data["paper_validation"]={"enabled":True}
    with pytest.raises(profile.Blocked):
        profile.live_config(data,tmp_path,DAY)


def test_live_is_separate_without_fallback(data,tmp_path,monkeypatch):
    monkeypatch.setenv("KIS_APP_KEY","wrong")
    cfg,creds=profile.live_config(data,tmp_path,DAY)
    assert creds.app_key=="demo" and cfg.mode==cfg.raw["MODE"]=="real"
    assert cfg.domain=="https://openapi.koreainvestment.com:9443"
    for dest in [cfg.document_dir,cfg.path("db_file"),cfg.path("log_dir"),cfg.token_cache_path]:
        assert dest.parent==tmp_path
    policy=cfg.risk["capital_protection"]
    assert policy["daily_target_pct"]==policy["drawdown_target_pct"]==.5
    assert not policy["broker_rates_verified"] and policy["max_entries_per_day"]==1
    assert policy["buy_fee_pct"]>=data["rates"]["buy_fee_pct"]
    assert not cfg.risk["manage_external_holdings"] and not cfg.risk["paper_validation"]["enabled"]
    assert not cfg.ai["enabled"] and cfg.raw["free_news"]["require_fresh"]
    assert not cfg.nxt["enabled"] and not cfg.us["enabled"]
    assert DEFAULTS["MODE"]=="virtual" and "session_entry_ceiling_krw" not in DEFAULTS["risk"]
    with pytest.raises(ConfigError):
        desk.runner._assemble_bot(cfg,creds)


def test_offline_status_and_paper_never_touch_credentials(data,monkeypatch,capsys):
    monkeypatch.setattr(desk,"load",lambda *_:pytest.fail("vault read"))
    monkeypatch.setattr(desk,"build_client",lambda *_:pytest.fail("client built"))
    desk.command("status")
    assert not desk.home().exists()
    desk.command("paper")
    assert desk.pause_marker(desk.home(),DAY).exists()
    assert data["credentials"]["account_no"] not in capsys.readouterr().out


@pytest.mark.parametrize("flag",["CI","GITHUB_ACTIONS","GITHUB_RUN_ID","pipe","stop","duplicate"])
def test_no_ci_or_second_instance(data,flag,monkeypatch,tmp_path):
    for key in ("CI","GITHUB_ACTIONS","GITHUB_RUN_ID"):
        monkeypatch.delenv(key,raising=False)
    for stream in (sys.stdin,sys.stdout):
        monkeypatch.setattr(stream,"isatty",lambda:flag!="pipe")
    if flag=="stop": (tmp_path/".trading-disabled").touch()
    elif flag!="pipe": monkeypatch.setenv(flag,"true")
    monkeypatch.setattr(desk,"package_id",lambda _:"test")
    monkeypatch.setattr(desk,"launch",lambda *_:pytest.fail("access"))
    lock=desk.runner.InstanceLock()
    try:
        if flag=="duplicate": assert lock.acquire(desk.home()/"desktop.lock")
        with pytest.raises(profile.Blocked):
            desk.command("live")
    finally:
        lock.release()


def test_package_changed_or_extra_module(data,tmp_path):
    names=("trade_mode.py","desktop_profile.py","kis_api.py","main.py","CANDIDATE-NOT-APPROVED.txt")
    for name in names: (tmp_path/name).write_bytes(b"fixture")
    files={name:profile.digest(tmp_path/name) for name in names}
    (tmp_path/"manifest.json").write_text(json.dumps(dict(live_approved=False,files=files)))
    assert len(desk.package_id(tmp_path))==64
    (tmp_path/"other.py").touch()
    with pytest.raises(profile.Blocked): desk.package_id(tmp_path)
    (tmp_path/"other.py").unlink()
    (tmp_path/"main.py").write_bytes(b"x")
    with pytest.raises(profile.Blocked): desk.package_id(tmp_path)


def test_market_window(data,tmp_path):
    desk.check_window(NOW,DAY,tmp_path)
    for other in (NOW.replace(hour=8),NOW.replace(hour=15),NOW+timedelta(days=2),
                  NOW.replace(day=25)):
        with pytest.raises(profile.Blocked): desk.check_window(other,other.date(),tmp_path)
    desk.pause(tmp_path,DAY)
    with pytest.raises(profile.Blocked): desk.check_window(NOW,DAY,tmp_path)


def test_transport_live_buy_one_attempt_cancel_sell_after_pause(data,tmp_path):
    cfg,creds=profile.live_config(data,tmp_path,DAY)
    gate=desk.Gate(tmp_path,DAY,cfg,creds)
    client=make_client(tmp_path,mode="real")
    client.session_guard=gate
    client.memory_tokens=True
    client.session.post.side_effect=[token_resp()]+[FakeResp(200,{"rt_cd":"0","output":{"ODNO":"1"}})]*3
    def buy(price=49000,guard=lambda:True):
        return client.place_order("000001","BUY",1,price,"LIMIT",guard=guard)
    with pytest.raises(OrderBlockedError): buy()
    gate.active=True
    with pytest.raises(OrderBlockedError): buy()
    cfg.risk["capital_protection"]["broker_rates_verified"]=True
    with pytest.raises(OrderBlockedError): buy(50000)
    with pytest.raises(OrderBlockedError): buy(guard=None)
    with pytest.raises(OrderBlockedError): buy(guard=lambda:False)
    assert buy()["odno"]=="1"
    with pytest.raises(OrderBlockedError): buy()
    desk.pause(tmp_path,DAY)
    client.cancel_order("123","1",guard=lambda:True)
    client.place_order("000001","SELL",1,guard=lambda:True)
    calls=client.session.post.call_args_list[1:]
    assert [c.kwargs["headers"]["tr_id"] for c in calls]==["TTTC0012U","TTTC0013U","TTTC0011U"]
    assert all(c.kwargs["json"]["EXCG_ID_DVSN_CD"]=="KRX" for c in calls)
    assert not client.token_cache_path.exists()


@pytest.mark.parametrize("case",["expired","late","foreign","other","cancel","sell","stop","nxt","pause","market"])
def test_gate_rejects_unauthorized_order(data,tmp_path,case,monkeypatch):
    cfg,creds=profile.live_config(data,tmp_path,DAY)
    gate=desk.Gate(tmp_path,DAY,cfg,creds)
    gate.active=True
    cfg.risk["capital_protection"]["broker_rates_verified"]=True
    body=dict(CANO=creds.account_no,ACNT_PRDT_CD="01",PDNO="000001",EXCG_ID_DVSN_CD="KRX",
              ORD_DVSN="00",ORD_QTY="1",ORD_UNPR="25000")
    path,tr=PATHS["order"],"TTTC0012U"
    if case=="expired": monkeypatch.setattr(desk,"now_kst",lambda:NOW+timedelta(days=1))
    if case=="late": monkeypatch.setattr(desk,"now_kst",lambda:NOW.replace(hour=15))
    if case=="foreign": body["CANO"]="00000000"
    if case=="other": body["PDNO"]="000002"
    if case=="cancel": path,tr=PATHS["cancel"],"TTTC0013U"
    if case=="sell": tr="TTTC0011U"
    if case=="stop": (tmp_path/"domestic-stop.request").touch()
    if case=="nxt": body["EXCG_ID_DVSN_CD"]="NXT"
    if case=="pause": desk.pause(tmp_path,DAY)
    if case=="market": body["ORD_DVSN"]="01"
    assert not gate("POST",path,tr,body)


@pytest.fixture
def session(data,tmp_path,monkeypatch):
    root=desk.home()
    root.mkdir()
    client=make_client(root,mode="real")
    client.get_balance=MagicMock(return_value=dict(holdings=[],total_equity=1000000,cash=1000000))
    client.get_today_orders=MagicMock(return_value=[])
    monkeypatch.setattr(desk,"getpass",lambda *_:"")
    monkeypatch.setattr(desk,"load",lambda *_:data)
    monkeypatch.setattr(desk,"build_client",lambda *_:client)
    monkeypatch.setattr(desk,"package_id",lambda *_:"candidate")
    monkeypatch.setattr(desk.runner,"keep_system_awake",lambda *_:None)
    monkeypatch.setattr(desk.runner,"setup_logging",lambda *_:None)
    monkeypatch.setattr(desk.runner.TradingBot,"run_forever",lambda *_a,**_kw:pytest.fail("armed"))
    monkeypatch.setattr(desk,"confirm",lambda *_:None)
    for key in ("GITHUB_RUN_ID","GITHUB_RUN_ATTEMPT","GITHUB_SHA"):
        monkeypatch.delenv(key,raising=False)
    return root,client


@pytest.mark.parametrize("case",["first","second","changed","holding","orders","halt","missing","check","timeout"])
def test_order_permission_never_precedes_approval_and_preflight(session,monkeypatch,case):
    root,client=session
    if case in ("first","second","timeout"):
        def answer(prompt,expected):
            if case=="first" or expected!="READ":
                if case=="timeout":
                    monkeypatch.setattr(desk,"now_kst",lambda:NOW+timedelta(seconds=121))
                else: raise profile.Blocked("declined")
        monkeypatch.setattr(desk,"confirm",answer)
    if case=="changed": monkeypatch.setattr(desk,"package_id",lambda *_:"changed")
    if case=="holding": client.get_balance.return_value["holdings"]=[{}]
    if case=="orders": client.get_today_orders.side_effect=[[],[{}]]
    if case=="missing": (root/"ledger.binding").write_text("missing")
    if case=="halt":
        rec=desk.runner.TradeRecorder(root/"trades.db",root/"reports")
        rec.bind_account(desk.runner.account_fingerprint("real","12345678","01"))
        rec.set_meta("capital_drawdown_halt_v1","existing")
        rec.close()
    if case=="check":
        desk.launch("check",root,DAY,"candidate")
        assert not (root/"trades.db").exists()
    else:
        with pytest.raises(profile.Blocked): desk.launch("live",root,DAY,"candidate")
    if case=="first":
        client.get_balance.assert_not_called()
        assert not hasattr(client,"session_guard")
    else:
        assert not client.session_guard.active
    client.session.post.assert_not_called()


def test_user_confirmed_session_integration_no_network(session,monkeypatch):
    root,client=session
    seen=[]
    def synthetic_run(bot,exit_at):
        assert bot.client is client and client.session_guard.active
        assert bot.risk.capital.p["broker_rates_verified"]
        assert bot.cfg.raw["free_news"]["enabled"] and bot.cfg.is_real and not bot.manage_external
        assert bot.cfg.risk["session_entry_ceiling_krw"]==50000
        assert not bot.risk.capital.p.get("paper_window")
        assert "live_session" not in str(bot.cfg.risk)
        assert not json.loads(bot.db.get_meta("live_session:20261217"))["per_order_verified"]
        seen.append(exit_at)
    monkeypatch.setattr(desk.runner.TradingBot,"run_forever",synthetic_run)
    desk.launch("live",root,DAY,"candidate")
    assert seen==[desk.time(15,50)] and not client.session_guard.active
    assert client.get_today_orders.call_count==2 and client.memory_tokens
    assert (root/"trades.db").is_file()
    client.session.post.assert_not_called()



def test_full_entry_news_and_journal_use_synthetic_transport_only(session,monkeypatch):
    from test_order_news_evidence import snapshot, accepted_response
    from types import SimpleNamespace
    root,client=session
    client.session.post.side_effect=[token_resp(),accepted_response()]
    def synthetic_run(bot,exit_at):
        bot.clock=lambda:NOW
        bot.dart=SimpleNamespace(last_ok=NOW)
        bot.market_news.snapshot=snapshot(bot.clock,"synthetic")
        bot.notifier=MagicMock()
        day="20261217"
        bot.db.save_disclosures([dict(rcept_no=day+"000001",rcept_dt=day,stock_code="000001",
                                     corp_name="Sample",report_nm="Synthetic",severity="positive")])
        balance=client.get_balance()
        bot.risk.init_day(day,balance["total_equity"])
        assert not bot.risk.check_daily_loss(day,balance["total_equity"])
        bot.risk.observe_portfolio(day,balance,healthy=True)
        size=bot.risk.calc_buy_qty(10000,10**6,10**6)
        assert 0 < size.qty <= 4
        assert bot._place(day,"000001","BUY",1,10000,"ENTRY",limit_price=10000)=="SUBMITTED"
        assert len(bot.db.open_orders())==1
        assert not bot.client.session_guard.entry_open()
        assert bot.db._query("select value from meta where key glob ?",
                             (bot.db.ORDER_NEWS_GUARD_PREFIX+"*",))
    monkeypatch.setattr(desk.runner.TradingBot,"run_forever",synthetic_run)
    desk.launch("live",root,DAY,"candidate")
    assert client.session.post.call_count==2 and not client.session_guard.active


def test_wrong_typed_confirmation_is_rejected(monkeypatch):
    monkeypatch.setattr("builtins.input",lambda *_:"YES")
    with pytest.raises(profile.Blocked): desk.confirm("type challenge","LIVE synthetic")
