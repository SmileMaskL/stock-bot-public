"""Offline, exploratory execution study. Only aggregates leave the simulator by default."""
from collections import Counter
from dataclasses import asdict, replace
import math

from backtest import CostModel
from portfolio_replay import CAPITAL_COST, Limits, Trial, krx_tick, replay


HYPOTHESES = {
    "reference": Trial(),
    "rest": Trial(opens=3),
    "rest_exit": Trial(opens=3, failed_breakout_exit=True),
    "tick_exit": Trial(initial_tick=True, failed_breakout_exit=True),
    "tick_exit_trail": Trial(initial_tick=True, failed_breakout_exit=True, protect_gain=True),
    "opening_tick_exit_trail": Trial(opening_range=True, initial_tick=True,
                                     failed_breakout_exit=True, protect_gain=True),
    "opening_rest_exit": Trial(opens=3, opening_range=True, failed_breakout_exit=True),
    "opening_tick": Trial(opening_range=True, initial_tick=True),
    "opening_tick_exit": Trial(opening_range=True, initial_tick=True, failed_breakout_exit=True),
    "reclaim_rest_exit": Trial(opens=3, reclaim=True, failed_breakout_exit=True),
    "reclaim_tick_exit": Trial(initial_tick=True, reclaim=True, failed_breakout_exit=True),
}
CASES = {
    "base": (CostModel(), 0),
    "double_fee_slip": (CostModel(.03,.2,.1), 0),
    "one_minute_delay": (CostModel(), 1),
    "capital_stress": (CAPITAL_COST, 0),
}


def breakdown(intents, costs, net):
    """Sum each actual fill once. Use transaction prices to avoid charging slippage twice."""
    gross = fees = tax = impact = basis = 0.
    for row in intents:
        q = row["filled"]
        if not q:
            continue
        buy = row["side"] == "BUY"
        sign = -1 if buy else 1
        raw = row["unadjusted"]*q
        amount = row["price"]*q
        gross += sign*raw
        fees += amount*costs.fee_pct/100
        impact += sign*(raw-amount)
        if buy:
            basis += amount
        else:
            tax += amount*costs.sell_tax_pct/100
    if not math.isclose(gross-fees-tax-impact,net,abs_tol=1e-5):
        raise ValueError("fill cost mismatch")
    return dict(unadjusted_gross=gross,commission=fees,sell_tax=tax,
                slippage_and_ticks=impact,buy_notional=basis,net=net)


def describe(result, costs, *, details=False):
    buys = [r for r in result["intents"] if r["side"]=="BUY"]
    if len(buys)!=result["orders"] or any(r["outcome"]=="pending" for r in buys):
        raise ValueError("unresolved entry")
    counts = Counter()
    for row in buys:
        if not row["filled"]:
            reasons = {r for v in row["checks"] for r in v["reasons"]}
            counts.update(reasons or {row["outcome"]})
    out = {k:result[k] for k in ("orders","trades","missed","zero_qty","turnover_return_pct",
            "capital_return_pct","drawdown_pct","worst_day_pct","halted","profit_factor")}
    out.update(breakdown(result["intents"],costs,result["net"]))
    out["miss_causes"] = dict(counts)
    out["positive_after_costs"] = result["net"]>0 if result["trades"] else None
    # Concentration diagnostic on observed outcomes. Removing a trade does not resize other orders.
    closed = result["completed"]
    out["wins"] = sum(t.net>0 for t in closed)
    out["losses"] = sum(t.net<0 for t in closed)
    out["without_best_net"] = result["net"]-max(t.net for t in closed) if len(closed)>1 else None
    out["off_tick_checks"] = sum("opening_off_tick" in check["reasons"]
                                 for row in buys for check in row["checks"])
    out["observed_risk_target_breached"] = (result["drawdown_pct"]>.5 or result["worst_day_pct"]>.5)
    out["orders_are_estimates"] = True
    if details:
        out["orders_private"] = result["intents"]
    return out


def execution_review(sessions, params, *, chase_pct, membership=None, details=False):
    """One immutable set of alternatives. No rank-based selection or change to approval."""
    if not sessions:
        raise ValueError("missing sessions")
    cases = {}
    for label, cap in (("capped",50_000),("profile",None)):
        limits = Limits(chase_pct=chase_pct)
        if cap:
            limits = replace(limits,entry_cap=cap,max_positions=1,max_entries=1)
        results = {}
        for name, trial in HYPOTHESES.items():
            rows = {}
            base_fills = None
            for scenario,(costs,delay) in CASES.items():
                r = replay(sessions,params,risk=replace(limits,extra_delay=delay),
                           costs=costs,membership=membership,trial=trial)
                rows[scenario] = describe(r,costs,details=details)
                cohort = {(t.day,t.code,t.quantity,t.entry,t.exit) for t in r["completed"]}
                if scenario=="base":
                    base_fills = cohort
                rows[scenario].update(same_completed_sample_as_base=bool(cohort and cohort==base_fills),
                                      matched_completions=len(cohort & base_fills))
            results[name] = dict(assumptions=asdict(trial),cases=rows,
                positive_in_all_cases=all(v["positive_after_costs"] is True and not v["halted"]
                                          and not v["observed_risk_target_breached"]
                                          for v in rows.values()))
        cases[label] = results
    off_tick = sum(b.open%krx_tick(b.open)!=0 for data in sessions.values()
                   for bars,_ in data.values() for b in bars if b.t<=params.force_exit_time)
    affordable = [sum(bars[0].open*1.006<=50_000 for bars,_ in data.values()) for data in sessions.values()]
    return dict(sessions=len(sessions), hypotheses=cases, off_tick_opens=off_tick,
                affordable_at_open_min=min(affordable), affordable_at_open_max=max(affordable),
                cost_assumptions={k:dict(**asdict(cost),extra_delay=delay) for k,(cost,delay) in CASES.items()},
                minute_volume_is_proxy=True, independent_evidence=False, verified_costs=False,
                broker_execution_confirmed=False, live_approved=False, promotion_eligible=False)
