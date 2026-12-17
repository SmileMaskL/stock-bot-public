"""Synthetic inventory, KRX limits, and quote checks for source and package."""
import math
from unittest.mock import MagicMock

import pytest
import config
import main
import kis_api
from logger import TradeRecorder
from notifier import Notifier
from risk_manager import RiskManager
from runtime_evidence import config_digest
from strategy import StrategyParams
from test_bot import Clock, FakeClient, MONDAY_10, uptrend_bars, breakout_quote


DAY = "20250602"
CODE = "005930"


def isolated(tmp_path, *, on_disk=False):
    cfg = config.load_config()
    cfg.raw["watchlist"] = [CODE]
    cfg.strategy.update(rsi_min=0,rsi_max=100)
    bars = uptrend_bars()
    client = FakeClient(bars)
    client.quote = breakout_quote(bars)
    price = client.quote["price"]
    tick = kis_api.krx_tick(price)
    client.quote["price"] = math.ceil(price / tick)*tick
    rec = TradeRecorder(tmp_path/"test.db" if on_disk else ":memory:", tmp_path/"reports")
    clock = Clock(MONDAY_10)
    bot = main.TradingBot(cfg,client,rec,Notifier(rec,clock=clock),
                          RiskManager(cfg.risk,cfg.market,rec,cfg.strategy),clock=clock)
    return bot,rec,client


def holding(qty,price=9700,avg=10000):
    return dict(code=CODE,name="sample",qty=qty,ord_psbl_qty=qty,avg_price=avg,
                current_price=price,eval_pnl=0,eval_pnl_pct=0)


def seed(db,qty):
    oid = db.record_order(code=CODE,side="BUY",qty=qty,price=10000,order_type="LIMIT",
                          reason="ENTRY",status="FILLED",trade_date=DAY,odno="100")
    db.record_execution(order_id=oid,odno="100",code=CODE,side="BUY",qty=qty,price=10000,trade_date=DAY)
    db.update_order(oid,filled_qty=qty,avg_fill_price=10000)
    db.reset_position(CODE,entry_date=DAY,avg_price=10000,qty=qty)
    return oid


def test_source_and_yaml_share_strategy_defaults():
    cfg = config.load_config()
    assert StrategyParams.from_dict(cfg.strategy) == StrategyParams.from_dict({}) == StrategyParams()
    assert cfg.risk["manage_external_holdings"] is False
    assert cfg.strategy["bounded_entry_orders"] is True


@pytest.mark.parametrize("block",[
    "risk: {manage_external_holdings: true}",
    "risk: {paper_validation: {enabled: true}}",
    "strategy: {bounded_entry_orders: false}",
    "strategy: {bounded_entry_orders: 'true'}",
    "strategy: {max_breakout_extension_pct: 0}",
    "strategy: {max_breakout_extension_pct: 1.01}",
])
def test_reject_live_profile_before_any_account_access(tmp_path,block):
    path = tmp_path/"cfg.yaml"
    path.write_text("MODE: real\nwatchlist: ['005930']\n"+block)
    with pytest.raises(config.ConfigError):
        config.load_config(path)


def test_source_never_activates_real(tmp_path,monkeypatch):
    path = tmp_path/"cfg.yaml"
    path.write_text("MODE: real\nwatchlist: ['005930']\n")
    monkeypatch.setattr(main,"load_secrets",lambda:pytest.fail("credential access"))
    with pytest.raises(config.ConfigError,match="Unapproved"):
        main.build_bot(path,skip_confirm=True)


def test_virtual_regular_profile_rechecks_price_and_sends_limit(tmp_path):
    bot,db,c = isolated(tmp_path)
    c.place_order = MagicMock(wraps=c.place_order)
    bot.run_once(bot.clock())
    assert c.place_order.call_count == 1
    assert c.place_order.call_args.kwargs["order_type"] == "LIMIT"
    assert c.place_order.call_args.kwargs["price"] <= c.quote["price"]
    assert db.open_orders()[0]["side"] == "BUY"


@pytest.mark.parametrize("legacy",[True,False])
@pytest.mark.parametrize("reason",["STOP_LOSS","EOD_CLOSE","KILL_SWITCH"])
def test_external_including_legacy_rows_never_liquidated(tmp_path,legacy,reason):
    bot,db,c = isolated(tmp_path)
    c.holdings = [holding(100)]
    if legacy:
        db.reset_position(CODE,entry_date=DAY,avg_price=10000,qty=100)
    bal = bot._sync_balance(DAY)
    assert bot._inventory_conflict
    bot._scan_entries(DAY,bal)
    t = bot.clock().replace(hour=15,minute=15) if reason == "EOD_CLOSE" else bot.clock()
    bot.clock.t = t
    if reason == "KILL_SWITCH":
        bot._liquidate_all(DAY,bal,reason)
    else:
        bot._manage_positions(t,DAY,bal)
    assert bot._place(DAY,CODE,"SELL",1,9700,reason) == "SKIPPED"
    assert not c.placed and not db.open_orders()
    assert bool(db.get_position(CODE)) == legacy


@pytest.mark.parametrize("reported,expected",[(2,0),(3,3),(100,3)])
def test_never_inflate_owned_position(tmp_path,reported,expected):
    bot,db,c = isolated(tmp_path)
    seed(db,3)
    c.holdings = [holding(reported,avg=5500)]
    bal = bot._sync_balance(DAY)
    assert db.get_position(CODE)["qty"] == 3 and db.get_position(CODE)["avg_price"] == 10000
    bot._manage_positions(bot.clock(),DAY,bal)
    assert c.placed == ([(CODE,"SELL",expected)] if expected else [])


def test_partial_sell_and_unknown_order_reserve_their_quantity(tmp_path):
    bot,db,c = isolated(tmp_path)
    seed(db,4)
    c.holdings = [holding(50)]
    db.record_order(code=CODE,side="SELL",qty=3,price=9700,order_type="MARKET",
                    reason="STOP_LOSS",status="UNCERTAIN",trade_date=DAY)
    bot._liquidate_all(DAY,bot._sync_balance(DAY),"KILL_SWITCH")
    assert c.placed == [(CODE,"SELL",1)]


def test_inconsistent_execution_cannot_prove_ownership(tmp_path):
    bot,db,c = isolated(tmp_path)
    oid = seed(db,4)
    db.update_order(oid,filled_qty=2)
    assert db.owned_shares(CODE,DAY) == 0
    c.holdings = [holding(4)]
    bot.run_once(bot.clock())
    assert not c.placed


@pytest.mark.parametrize("verified,expected",[(10000,0),(9700,1)])
def test_feed_interrupt_requires_authenticated_confirmation(tmp_path,verified,expected):
    bot,db,c = isolated(tmp_path)
    seed(db,1)
    c.holdings = [holding(1,10000)]
    bal = bot._sync_balance(DAY)
    bot.feed = MagicMock()
    bot.feed.quote.return_value = {"price":9500}
    bot.fast_exit = True
    bot._exit_watch[CODE] = (9800,10350,None)
    assert bot._realtime_exit_trigger()
    c.get_current_price = MagicMock(return_value=dict(code=CODE,price=verified,trading_halt=False))
    bot._manage_positions(bot.clock(),DAY,bal)
    c.get_current_price.assert_called_once_with(CODE)
    assert len(c.placed) == expected


def test_effective_config_hash_is_stable_but_catches_changes(tmp_path):
    cfg = config.load_config()
    original = config_digest(cfg)
    cfg.raw["paths"]["db_file"] = str(tmp_path/"different.db")
    assert config_digest(cfg) == original
    cfg.strategy["rsi_max"] -= 1
    assert config_digest(cfg) != original


def test_market_buy_rejected_before_transport():
    c = object.__new__(kis_api.KISClient)
    c.mode = "real"
    c._request = MagicMock()
    for kind,price in (("MARKET",0),("LIMIT",10001)):
        with pytest.raises(kis_api.InvalidOrderError):
            c.place_order(CODE,"BUY",1,price=price,order_type=kind)
    c._request.assert_not_called()


def test_bound_on_sellable_quantity_at_order_boundary(tmp_path):
    bot,db,c = isolated(tmp_path)
    seed(db,4)
    c.holdings = [dict(holding(4),ord_psbl_qty=1)]
    bot._sync_balance(DAY)
    assert bot._place(DAY,CODE,"SELL",2,9700,"STOP_LOSS") == "SKIPPED"
    assert not c.placed


def test_bad_cumulative_amount_is_not_ownership_evidence(tmp_path):
    bot,db,c = isolated(tmp_path)
    oid = seed(db,4)
    db.update_order(oid,avg_fill_price=9990)
    assert db.owned_shares(CODE,DAY) == 0


def test_drift_in_same_run_attempt_blocks_initialization(tmp_path,monkeypatch):
    from runtime_evidence import record_runtime_evidence
    bot,db,c = isolated(tmp_path)
    for k,v in {"GITHUB_REPOSITORY":"SmileMaskL/stock-bot-public","GITHUB_REF":"refs/heads/main",
                "GITHUB_SHA":"a"*40,"GITHUB_RUN_ID":"777","GITHUB_RUN_ATTEMPT":"1",
                "PAPER_ACTIVE_SEGMENT":"pm"}.items():
        monkeypatch.setenv(k,v)
    first=record_runtime_evidence(bot,"a"*40,bot.clock())
    assert first["github_run_id"] == 777
    key="runtime_config:v1:777:1:pm"
    old=db.get_meta(key)
    assert first["effective_config_sha256"] in old
    bot.cfg.strategy["k"] += .01
    with pytest.raises(RuntimeError):
        record_runtime_evidence(bot,"a"*40,bot.clock())
    assert db.get_meta(key)==old


def reduced_position(tmp_path, monkeypatch):
    bot,db,c = isolated(tmp_path)
    c.mode = "virtual"
    seed(db,3)
    # Synthetic historical clock, without pending settlement.
    monkeypatch.setattr(db,"recent_fill_codes",lambda *args:set())
    c.holdings = [holding(3,price=10000)]
    bot._sync_balance(DAY)
    bot.clock.t = bot.clock().replace(hour=10,minute=8)
    c.holdings = [holding(2)]
    c.orders = [dict(odno=n,order_date=DAY,code=CODE,side=side,order_time=t,
                     ord_qty=q,filled_qty=q,avg_price=p,remaining_qty=0,
                     rejected_qty=0,cancelled=False)
                for n,side,t,q,p in (("100","BUY","095000",3,10000),
                                     ("101","SELL","100300",1,9800))]
    original = c.place_order
    def guarded(*args,**kw):
        if not kw["guard"]():
            raise kis_api.InvalidOrderError("guard")
        return original(*args,**kw)
    c.place_order = guarded
    return bot,db,c


@pytest.mark.parametrize("reason",["STOP_LOSS","EOD_CLOSE","KILL_SWITCH","DART_EXIT"])
def test_proven_manual_reduction_only_exits_available_remainder(tmp_path,monkeypatch,reason):
    bot,db,c = reduced_position(tmp_path,monkeypatch)
    if reason == "EOD_CLOSE":
        bot.clock.t = bot.clock().replace(hour=15,minute=15)
        c.holdings = [holding(2,price=10000)]
    if reason == "DART_EXIT":
        monkeypatch.setattr(bot,"_dart_severe",lambda *a:True)
    bot.notifier.error = MagicMock()
    bal = bot._sync_balance(DAY)
    bot._sync_balance(DAY)
    bot.notifier.error.assert_called_once()
    assert bot._inventory_conflict
    if reason == "KILL_SWITCH":
        bot._liquidate_all(DAY,bal,reason)
    else:
        bot._manage_positions(bot.clock(),DAY,bal)
    assert c.placed == [(CODE,"SELL",2)]
    assert db.open_orders()[0]["reason"] == reason
    assert db.owned_shares(CODE,DAY) == 3 and len(db.executions_on(DAY)) == 1
    bot._liquidate_all(DAY,bal,"KILL_SWITCH")
    assert len(c.placed) == 1


@pytest.mark.parametrize("case",[
    "no_match","late_buy","no_detail","bad_amount","open","deferred","wrong_date","inferred",
    "repeat","alias","future","manual_buy","unknown_id","partial","price_drift","not_sellable",
    "live","uncertain","conflict","recheck","quantity","forged","no_reconciliation","time_guard",
    "zero","ordinary_tp","ai","stale_dispatch","inventory_move","restarted"])
def test_unproved_or_non_emergency_exit_blocked(tmp_path,monkeypatch,case):
    bot,db,c = reduced_position(tmp_path,monkeypatch)
    if case == "no_match": bot._matched_inventory.clear()
    if case == "late_buy": c.orders[0]["order_time"] = "100500"
    if case == "no_detail": c.orders.pop()
    if case == "bad_amount": c.orders[0]["avg_price"] = 9999
    if case == "open": c.orders[1]["remaining_qty"] = 1
    if case == "deferred": monkeypatch.setattr(db,"recent_fill_codes",lambda *a:{CODE})
    if case == "wrong_date": c.orders[1]["order_date"] = "20250530"
    if case == "inferred": c.orders[1]["date_inferred"] = True
    if case == "repeat": c.orders.append(c.orders[-1].copy())
    if case == "alias": c.orders[0]["odno"] = "0100"
    if case == "future": c.orders[1]["order_time"] = "115900"
    if case == "manual_buy": c.orders.append(dict(c.orders[0],odno="102"))
    if case == "unknown_id": c.orders[0]["odno"] = "102"
    if case == "partial": c.orders[1]["ord_qty"] = 2
    if case == "price_drift": c.holdings[0]["avg_price"] = 9900
    if case == "not_sellable": c.holdings[0]["ord_psbl_qty"] = 1
    if case == "live": c.mode = "real"
    if case == "uncertain":
        db.record_order(code=CODE,side="BUY",qty=1,price=10000,order_type="LIMIT",reason="ENTRY",
                        status="UNCERTAIN",trade_date=DAY)
    if case == "conflict": bot._identity_blocked_orders.add(77)
    if case == "quantity": c.orders[1].update(ord_qty=2,filled_qty=2)
    if case == "forged": c.orders[1]["filled_qty"] = True
    if case == "no_reconciliation": bot._reconcile_ok = False
    if case == "time_guard": c.orders[1]["order_time"] = "095900"
    if case == "zero": c.holdings = []
    if case == "restarted":
        db.set_meta(bot._reduction_key(CODE,db.get_position(CODE)),"review_required")
        c.holdings = [holding(3)]
    bot._sync_balance(DAY)
    if case == "recheck": c.holdings = [holding(1)]
    if case == "stale_dispatch":
        import types
        clock = iter([0,6])
        monkeypatch.setattr(main,"_time",types.SimpleNamespace(monotonic=lambda:next(clock,7)))
    if case == "inventory_move":
        original = c.place_order
        def move(*args,**kwargs):
            bot._last_holdings[CODE] = 1
            return original(*args,**kwargs)
        c.place_order = move
    reason = {"ordinary_tp":"TAKE_PROFIT_PARTIAL","ai":"AI_NEWS_EXIT"}.get(case,"STOP_LOSS")
    assert bot._place(DAY,CODE,"SELL",2,9700,reason) in ("SKIPPED","REJECTED")
    assert not c.placed
    assert db.owned_shares(CODE,DAY) == 3


def test_unresolved_shortage_cannot_mark_daily_final(tmp_path,monkeypatch):
    bot,db,c = reduced_position(tmp_path,monkeypatch)
    bot.risk.init_day(DAY,10000000)
    bot._sync_balance(DAY)
    bot._maybe_daily_report(DAY)
    assert not db.get_daily_state(DAY)["report_done"]


def test_reserved_exposure_blocks_extra_buy_across_pending_and_uncertain_orders(tmp_path):
    bot,db,c = isolated(tmp_path)
    bal=bot._sync_balance(DAY)
    equity=bal["total_equity"]
    bot.risk.init_day(DAY,equity)
    assert not bot.risk.check_daily_loss(DAY,equity)
    def budget():
        return bot.risk.portfolio_limit(DAY,equity,code=CODE)
    assert budget()==pytest.approx(437500)
    oid=db.record_order(code="111111",side="BUY",qty=48,price=10000,order_type="LIMIT",
                        reason="ENTRY",status="PENDING_SUBMIT",trade_date=DAY)
    assert 0<budget()<400000
    assert bot.risk.portfolio_limit(DAY,equity,code="111111")==0
    db.update_order(oid,status="UNCERTAIN")
    assert budget()==0
    assert bot._place(DAY,CODE,"BUY",1,10000,"ENTRY",limit_price=10000)=="SKIPPED"
    assert not c.placed
    db.update_order(oid,status="REJECTED")
    assert budget()==pytest.approx(437500)


def test_portfolio_held_and_partially_filled_not_charged_twice(tmp_path):
    bot,db,c=isolated(tmp_path)
    oid=seed(db,2)
    c.holdings=[holding(2,price=10000)]
    db.update_order(oid,status="PARTIAL")
    db._exec("UPDATE orders SET qty=45 WHERE id=?",(oid,))
    bal=bot._sync_balance(DAY)
    equity=bal["total_equity"]
    bot.risk.init_day(DAY,equity)
    bot.risk.check_daily_loss(DAY,equity)
    limit=bot.risk.portfolio_limit(DAY,equity,code="111111")
    risk_used=2*(10000-9800*.99)+43*10000*.036
    assert limit==pytest.approx(min(equity*.05,(equity*.0035*.9-risk_used)/.036))
    assert bot.risk.portfolio_limit(DAY,equity,code=CODE)==0


@pytest.mark.parametrize("drift",["other","expire","resize","change_account","change_code","cancel"])
def test_change_after_intent_stops_buy_at_dispatch(tmp_path,drift):
    bot,db,c=isolated(tmp_path)
    bal=bot._sync_balance(DAY)
    bot.risk.init_day(DAY,bal["total_equity"])
    bot.risk.check_daily_loss(DAY,bal["total_equity"])
    def place(*args,**kwargs):
        if drift=="other":
            db.record_order(code="111111",side="BUY",qty=1,price=10000,order_type="LIMIT",
                            reason="ENTRY",status="UNCERTAIN",trade_date=DAY)
        elif drift=="expire": bot.risk._portfolio=None
        elif drift=="resize": db._exec("UPDATE orders SET qty=2")
        elif drift=="change_account": db.set_meta("account","d"*16)
        elif drift=="change_code": db._exec("UPDATE orders SET code='111111'")
        else: db.update_order(1,status="CANCELLED")
        assert kwargs["guard"]() is False
        raise kis_api.InvalidOrderError("risk changed")
    c.place_order=place
    assert bot._place(DAY,CODE,"BUY",1,10000,"ENTRY",limit_price=10000)=="REJECTED"
    assert not c.placed


@pytest.mark.parametrize("case",["ok","config","commit","account","stale","corrupt","future","drift",
                                  "balance","pending","other_buy","period","missing_proof"])
def test_restart_rechecks_broker_and_same_scope(tmp_path,monkeypatch,case):
    from inventory_guard import observation_key
    from datetime import timedelta
    bot,db,c = isolated(tmp_path,on_disk=True)
    c.mode="virtual"
    db.bind_account("a"*16)
    bot.account_fp="a"*16
    monkeypatch.setenv("GITHUB_SHA","b"*40)
    monkeypatch.setattr(db,"recent_fill_codes",lambda *a:set())
    seed(db,3)
    c.holdings=[holding(3,10000)]
    bot._sync_balance(DAY)
    key=observation_key(DAY,CODE)
    assert db.get_meta(key)
    # Close the file and reopen it with fresh bot state.
    db.close()
    db = TradeRecorder(tmp_path/"test.db",tmp_path/"reports")
    db.bind_account(bot.account_fp)
    monkeypatch.setattr(db,"recent_fill_codes",lambda *a:set())
    clock=Clock(MONDAY_10+timedelta(minutes=8))
    restart=main.TradingBot(bot.cfg,c,db,Notifier(db,clock=clock),
        RiskManager(bot.cfg.risk,bot.cfg.market,db,bot.cfg.strategy),clock=clock)
    restart.account_fp=bot.account_fp
    assert not restart._matched_inventory
    c.holdings=[holding(2)]
    c.orders=[dict(odno=n,order_date=DAY,code=CODE,side=side,order_time=t,
                   ord_qty=q,filled_qty=q,avg_price=p,remaining_qty=0,rejected_qty=0,cancelled=False)
              for n,side,t,q,p in (("100","BUY","095000",3,10000),("101","SELL","100300",1,9800))]
    if case=="config":restart.cfg.strategy["k"] += .01
    if case=="commit":monkeypatch.setenv("GITHUB_SHA","c"*40)
    if case=="account":restart.account_fp="f"*16
    if case=="stale":clock.t+=timedelta(minutes=35)
    if case=="future":clock.t-=timedelta(minutes=12)
    if case=="corrupt":db.set_meta(key,"{")
    if case=="drift":db._exec("UPDATE executions SET reason='changed'")
    if case=="period":db.set_meta("contest_period_v1","d"*64)
    if case=="pending":db.record_order(code=CODE,side="SELL",qty=1,price=9800,order_type="MARKET",
            reason="STOP_LOSS",status="UNCERTAIN",trade_date=DAY)
    if case=="other_buy":c.orders.append(dict(c.orders[0],odno="102"))
    if case=="missing_proof":c.orders.pop()
    bal=restart._sync_balance(DAY)
    if case=="balance":c.holdings=[holding(1)]
    restart._manage_positions(clock(),DAY,bal)
    assert c.placed==([(CODE,"SELL",2)] if case=="ok" else [])
    assert db.owned_shares(CODE,DAY)==3 and restart._inventory_conflict
    if case=="ok":
        assert db.get_meta("manual_reduction_review:"+DAY+":"+CODE)=="review_required"
        assert db.get_meta("order_context:v1:2")
    db.close()
