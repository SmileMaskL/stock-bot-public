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


def isolated(tmp_path):
    cfg = config.load_config()
    cfg.raw["watchlist"] = [CODE]
    cfg.strategy.update(rsi_min=0,rsi_max=100)
    bars = uptrend_bars()
    client = FakeClient(bars)
    client.quote = breakout_quote(bars)
    price = client.quote["price"]
    tick = kis_api.krx_tick(price)
    client.quote["price"] = math.ceil(price / tick)*tick
    rec = TradeRecorder(":memory:", tmp_path/"reports")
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
