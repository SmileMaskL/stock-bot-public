import datetime as dt
from dataclasses import dataclass, replace
import pytest

from backtest import CostModel, grid_search, run_backtest
from portfolio_replay import Limits, MemberList, compare, replay, walk_forward, validation_summary
from strategy import StrategyParams

DAY = "2026-12-11"
P = StrategyParams(rsi_min=0,rsi_max=100)
CODE = "111111"
ZERO = CostModel(0,0,0)


@dataclass(frozen=True)
class Bar:
    t: dt.time
    open: int = 10000
    high: int = 10020
    low: int = 10000
    close: int = 10020
    volume: int = 5000


def dataset():
    hist = []
    for i in range(36):
        d = dt.date(2026,10,1)+dt.timedelta(days=i)
        if d.weekday() < 5:
            hist.append(dict(date=d.strftime("%Y%m%d"),open=9900+i,high=9910+i,
                             low=9890+i,close=9900+i,volume=10000))
    bars = [Bar(dt.time(9+i//60,i%60)) for i in range(376)]
    bars[-1] = replace(bars[-1],open=10100,high=10100)
    return bars,hist


def run(pair, **opts):
    return replay({DAY:{CODE:pair}},P,**opts)


def test_next_minute_recheck_limit_and_net_costs():
    data = dataset()
    base = run(data,costs=ZERO)
    net = run(data)
    assert base["orders"] == base["trades"] == net["trades"] == 1
    t = base["completed"][0]
    assert t.entry == "09:06:00" and t.exit == "15:15:00" and t.reason == "EOD_CLOSE"
    assert t.spent <= 500000 and 0 < net["net"] < base["net"]
    assert net["net"] == pytest.approx(net["closing_equity"]-10_000_000)
    assert net["turnover_return_pct"] > net["capital_return_pct"]
    assert not net["live_approved"] and not net["costs_verified"]


def test_daily_volume_no_longer_leaks_and_no_grid_promotion():
    _,history=dataset()
    row=dict(date="20261211",open=9900,high=10500,low=9700,close=10450,volume=10**8)
    assert not run_backtest(history+[row],P).trades
    results=grid_search(history+[row],P,ks=[.6,.3],tps=[3.5],sls=[2])
    assert [r["k"] for r in results]==[.6,.3]
    assert not any(r["eligible_for_selection"] for r in results)


def test_future_volume_does_not_create_earlier_entry():
    bars,h=dataset()
    bars=[replace(b,volume=1) for b in bars]
    bars[-1]=replace(bars[-1],volume=10**8)
    assert run((bars,h))["orders"]==0


def test_recheck_and_gap_miss_do_not_create_imaginary_fills():
    bars,h=dataset()
    bars[5]=replace(bars[5],close=10040,high=10040)
    assert run((bars,h))["completed"][0].entry > "09:06:00"
    bars,h=dataset()
    bars[6]=replace(bars[6],open=10100,high=10100)
    result=run((bars,h))
    assert result["missed"]==1 and result["trades"]==0
    assert result["turnover_return_pct"] is None


def test_shared_cash_positions_and_order_limits():
    data={code:dataset() for code in ("333333","222222",CODE)}
    a=replay({DAY:data},P,risk=Limits())
    b=replay({DAY:dict(reversed(list(data.items())))},P,risk=Limits())
    assert a==b
    assert a["trades"]==2
    assert sum(t.spent for t in a["completed"]) <= 1_000_000
    r=replay({DAY:data},P,risk=Limits(max_positions=1,max_entries=1,entry_cap=50_000))
    assert r["trades"]==1 and r["completed"][0].spent<=50_000


def test_zero_qty_not_an_order_or_fee():
    r=run(dataset(),risk=Limits(entry_cap=5000))
    assert r["zero_qty"]==1 and not r["trades"] and not r["orders"]
    assert r["net"]==0 and r["profit_factor"] is None


def test_adverse_extreme_before_profit_and_stop_slippage():
    bars,h=dataset()
    bars[7]=replace(bars[7],high=10600,low=9600)
    # Hold exposure constant to isolate slippage. Dynamic sizing is checked separately.
    a=run((bars,h),risk=Limits(position_pct=3))
    b=run((bars,h),risk=Limits(position_pct=3,stop_slip_pct=.5))
    assert a["completed"][0].quantity == b["completed"][0].quantity > 0
    assert a["completed"][0].reason=="STOP_LOSS"
    assert b["net"]<a["net"]<0 and b["drawdown_pct"]>a["drawdown_pct"]


def test_partial_and_trail_one_round_trip():
    bars,h=dataset()
    bars[7]=replace(bars[7],close=10400,high=10400)
    bars[8]=replace(bars[8],open=10400,high=10400)
    trade=run((bars,h))["completed"][0]
    assert trade.reason=="TRAILING_STOP" and trade.quantity>1


@pytest.mark.parametrize("case",["gap","negative","ohlc","duplicate","future","late","badclose"])
def test_corrupt_or_incomplete_input_fails_closed(case):
    bars,h=dataset()
    if case=="gap": del bars[20]
    if case=="negative":bars[0]=replace(bars[0],volume=-1)
    if case=="ohlc":bars[0]=replace(bars[0],high=1)
    if case=="duplicate":h.append(h[-1])
    if case=="future":h[-1]["date"]="20261211"
    if case=="late":bars[0]=replace(bars[0],t=dt.time(9,1))
    if case=="badclose":bars[-1]=replace(bars[-1],volume=0)
    with pytest.raises(ValueError):run((bars,h))


@pytest.mark.parametrize("opts",[dict(max_entries=3),dict(max_positions=3),dict(position_pct=20),
    dict(entry_cap=0),dict(halt_pct=.6),dict(chase_pct=1.5),dict(extra_delay=-1),dict(capital=True)])
def test_risk_caps(opts):
    with pytest.raises(ValueError):run(dataset(),risk=Limits(**opts))


def test_membership_must_be_known_and_complete():
    m=MemberList(DAY,"2026-12-10",(CODE,),"a"*64)
    assert run(dataset(),membership={DAY:m})["universe"]=="dated_input"
    for bad in (replace(m,known_on=DAY),replace(m,symbols=(CODE,"222222")),replace(m,source_sha256="")):
        with pytest.raises(ValueError):run(dataset(),membership={DAY:bad})


def test_peak_halt_and_cost_gate():
    assert run(dataset(),previous_peak=10_100_000)["orders"]==0
    r=replay({DAY:{CODE:dataset()}},replace(P,take_profit_pct=.4))
    assert not r["cost_target_ok"] and r["orders"]==0


def test_no_holdout_or_undefined_pf_cannot_pass():
    result=walk_forward({DAY:{CODE:dataset()}},P)
    assert not result["folds"] and not result["screen"]
    one=run(dataset())
    assert not validation_summary([one])["statistical_screen"]
    with pytest.raises(ValueError):validation_summary([one,one])


def test_rolling_folds_no_leakage():
    days=["2026-12-10",DAY,"2026-12-14","2026-12-15"]
    feed={d:{CODE:dataset()} for d in days}
    r=walk_forward(feed,P,train=2,test=1)
    assert [w["start"] for w in r["folds"]]==days[2:]
    assert all(f["train_end"]<f["start"] and not f["qualified"] for f in r["folds"])
    assert not r["screen"] and not r["live_approved"]
    assert r["reference_cost"]["sessions"]==r["unchanged_strategy"]["sessions"]==2
    assert r["capital_return_change_pp"] is None


def test_filter_sensitivity_is_not_promotion():
    rows=compare({DAY:{CODE:dataset()}},P)
    assert {"without_volume","without_rsi","strict_trend","capital_stress","later_fill"}<=rows.keys()
    assert not any(r["live_approved"] for r in rows.values())


@pytest.mark.parametrize("entries,days",[(1,260),(2,160)])
def test_stress_budget_keeps_existing_limits(entries,days):
    from portfolio_replay import stress_plan
    risk = Limits(max_entries=entries)
    plan = stress_plan(P,risk)
    assert 0 < plan["reduced_position_pct"] < risk.position_pct
    assert 0 < plan["approximate_streak_loss_pct"] < risk.halt_pct == .35
    assert plan["earliest_complete_sessions"] == days
    assert not plan["loss_guaranteed"] and not plan["live_approved"]
    result = walk_forward({DAY:{CODE:dataset()}},P,risk=risk)
    assert not result["promotion_eligible"] and not result["operational_equivalence"]
    assert result["conservative_cost"]["trades"] == 0
    assert not result["conservative_cost"]["statistical_screen"]


def test_expensive_securities_counted_once_without_taking_order_slots():
    result = run(dataset(),risk=Limits(entry_cap=1000))
    assert result["zero_qty"] == 1
    assert result["zero_qty_symbol_days"] == {CODE:1}
    assert result["opening_budget_blocked_symbol_days"] == {CODE:1}
    assert not result["trades"] and not result["orders"]


def test_no_silent_daily_diagnostic(tmp_path,capsys):
    import backtest
    assert backtest.main(["--csv",str(tmp_path/"not-accessed.csv")]) == 2
    assert "--diagnostic-only" in capsys.readouterr().out


@pytest.mark.parametrize("offset,stage,expected",[
    (-60,"candidate","unobserved"),(1,"candidate","unobserved"),
    (-59,"candidate","candidate"),(0,"candidate","candidate"),
    (0,"news","blocked"),(-5,"dart","blocked"),(-2,"flow","blocked")])
def test_filter_comparison_uses_only_past_same_config(tmp_path,offset,stage,expected):
    import config
    from runtime_evidence import config_digest,record_filter_stage
    from logger import TradeRecorder
    from portfolio_replay import match_filter_observations
    import json
    cfg = config.load_domestic_runtime()
    trial = run(dataset(),costs=ZERO)
    assert len(trial["proposals"]) == 1
    day,code,tm = trial["proposals"][0]
    stamp = dt.datetime.fromisoformat(day+"T"+tm+"+09:00")+dt.timedelta(seconds=offset)
    db = TradeRecorder(":memory:",tmp_path/"reports")
    try:
        record_filter_stage(db,cfg,stamp,day.replace("-",""),code,stage,
                            news_id="synthetic headline",dart_checked=True,factor=.7)
        raw = db.get_meta("filter_stage:v1:"+day.replace("-","")+":"+code+":"+stamp.isoformat(timespec="microseconds"))
        assert "synthetic headline" not in raw
        row = json.loads(raw)
        def check(rows):
            return match_filter_observations(trial["proposals"],rows,config_digest(cfg))
        assert check([row])[expected] == 1
        assert check([row])["trace"]==[]
        detailed=match_filter_observations(trial["proposals"],[row],config_digest(cfg),details=True)
        assert detailed["trace"][0]["verdict"]==expected
        assert check([])["unobserved"] == 1
        assert not check([row])["operational_equivalence"]
        with pytest.raises(ValueError):
            check([dict(row,config="0"*64)])
        if expected=="candidate":
            assert check([row,row])["ambiguous"] == 1
            assert check([dict(row,dart_checked=False)])["incomplete"] == 1
            assert check([dict(row,news_id_hash=None)])["incomplete"] == 1
    finally:
        db.close()


@pytest.mark.parametrize("low,halt",[(9800,False),(9700,True),(9200,True)])
def test_adverse_portfolio_tape_limits_two_simultaneous_orders_without_erasing_halt(low,halt):
    from portfolio_replay import CAPITAL_COST,stress_plan
    bars,hist=dataset()
    for i in range(7,len(bars)):
        bars[i]=replace(bars[i],open=low,high=low,low=low,close=low)
    data={DAY:{c:(bars,hist) for c in (CODE,"222222")}}
    result=replay(data,P,costs=CAPITAL_COST)
    assert result["trades"]==2 and result["halted"] is halt
    assert result["drawdown_pct"]<.315 if not halt else result["drawdown_pct"]>.35
    assert all(t.reason=="STOP_LOSS" for t in result["completed"])
    assert sum(t.quantity for t in result["completed"])<=87
    assert stress_plan(P,Limits())["initial_exposure_pct"]==pytest.approx(4.375)
    assert result["net"]==pytest.approx(result["closing_equity"]-Limits().capital)
    if low==9200:
        assert result["drawdown_pct"]>.5 and not result["live_approved"]


def test_primary_cost_pf_withheld_and_sensitivity_separate():
    r=walk_forward({DAY:{CODE:dataset()}},P)
    primary=r["primary_cost_review"]
    assert primary["profit_factor"] is primary["passed"] is None
    assert primary["minimum_pf"]==1.3 and primary["minimum_completed"]==200
    assert primary["daily_target_pct"]==primary["drawdown_target_pct"]==.5
    costs=r["cost_scenarios"]
    for key in ("fee_pct","slippage_pct","sell_tax_pct"):
        assert costs["fee_and_slippage_x2"][key]==costs["assumed"][key]*(1 if key=="sell_tax_pct" else 2)
    assert not r["double_fee_slippage_diagnostic"]["changes_acceptance"]
    assert not r["promotion_eligible"] and not r["screen"]


@pytest.mark.parametrize("bad",["quantity","price","duplicate","invalid_stop","invalid_slot","unpriced"])
def test_budget_rejects_ambiguous_exposures(bad):
    from portfolio_budget import Holding,portfolio_budget
    h=Holding(CODE,3,10000,9900,9900)
    args=dict(equity=1e7,floor=9_965_000,slots=2,stop_pct=2,buy_pct=.6,sell_pct=.9,
              extra_pct=.1,positions=[h],pending=[])
    used=portfolio_budget(**args).committed_loss
    assert used==3*(9900-9800*.99)
    if bad=="quantity": args["pending"]=[("222222",True,10000)]
    if bad=="price": args["positions"]=[replace(h,entry=float("nan"))]
    if bad=="duplicate": args["positions"]=[h,h]
    if bad=="invalid_stop": args["stop_pct"]=100
    if bad=="invalid_slot": args["slots"]=False
    if bad=="unpriced": args["pending"]=[("222222",2,0)]
    with pytest.raises(ValueError):
        portfolio_budget(**args)
