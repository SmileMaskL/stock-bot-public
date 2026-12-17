"""Offline KRX minute portfolio diagnostics. Never authorizes orders or updates a strategy.

Sessions are supplied by the private data validator. Timestamp = start of the minute.
The first signal and the recheck each require a completed candle. The model only
fills on a later opening print; minute volume is a liquidity proxy, not fill proof.
"""
from dataclasses import dataclass, replace
from datetime import date, time, datetime, timezone, timedelta
import math

import paper_profile as profile
from portfolio_budget import Holding, portfolio_budget
from backtest import CostModel
from entry_guard import recheck_limit, guard_entry
from kis_api import krx_tick
from strategy import (ExitAction, PositionState, StrategyParams, breakout_target, day_fraction, evaluate_entry,
                      evaluate_exit, is_entry_time)


@dataclass(frozen=True)
class Limits:
    capital: float = 10_000_000
    max_positions: int = profile.MAX_SYMBOLS
    max_entries: int = profile.MAX_ENTRIES
    position_pct: float = profile.POSITION_PCT
    entry_cap: int | None = None
    reserve_pct: float = profile.BUY_BUFFER
    halt_pct: float = profile.HALT_PCT
    chase_pct: float = 1.0
    stop_slip_pct: float = profile.SLIP_PCT
    extra_delay: int = 0


@dataclass(frozen=True)
class MemberList:
    # Must come from a point-in-time source, before the session opens.
    effective: str
    known_on: str
    symbols: tuple[str, ...]
    source_sha256: str


@dataclass(frozen=True)
class Trade:
    day: str
    code: str
    entry: str
    exit: str
    quantity: int
    spent: float
    received: float
    reason: str

    @property
    def net(self):
        return self.received - self.spent


@dataclass
class Lot:
    position: PositionState
    entered: str
    initial_qty: int
    spent: float
    received: float = 0.0


def positive(x):
    return type(x) in (float, int) and math.isfinite(x) and x > 0


def check_inputs(p, costs, risk):
    if (p.allow_overnight or not time(9) <= p.entry_start_time < p.entry_end_time < p.force_exit_time <= time(15, 19)
            or any(t.second or t.microsecond for t in (p.entry_start_time, p.entry_end_time, p.force_exit_time))):
        raise ValueError("regular intraday profiles only")
    if (not positive(risk.capital) or not all(type(x) is int and x > 0 for x in (risk.max_positions, risk.max_entries))
            or risk.entry_cap is not None and (type(risk.entry_cap) is not int or risk.entry_cap <= 0)
            or type(risk.extra_delay) is not int or not 0 <= risk.extra_delay <= 5):
        raise ValueError("invalid portfolio limits")
    for v in (risk.position_pct, risk.chase_pct, risk.halt_pct, p.stop_loss_pct, p.take_profit_pct):
        if not positive(v) or v > 100:
            raise ValueError("invalid threshold")
    for v in (risk.reserve_pct, risk.stop_slip_pct, costs.fee_pct, costs.sell_tax_pct, costs.slippage_pct):
        if type(v) not in (int, float) or not math.isfinite(v) or not 0 <= v < 10:
            raise ValueError("invalid cost")
    if (risk.max_positions > profile.MAX_SYMBOLS or risk.max_entries > profile.MAX_ENTRIES
            or risk.position_pct > profile.POSITION_PCT or risk.halt_pct > profile.HALT_PCT
            or risk.chase_pct > 1 or risk.reserve_pct < profile.BUY_BUFFER):
        raise ValueError("research cannot loosen the reference account controls")


def validate(day, data, params, membership):
    import re
    if date.fromisoformat(day).isoformat() != day or date.fromisoformat(day).weekday() > 4 or not data:
        raise ValueError("invalid session")
    if membership is not None:
        members = membership[day]
        if (members.effective != day or date.fromisoformat(members.known_on) >= date.fromisoformat(day)
                or not re.fullmatch("[a-f0-9]{64}", members.source_sha256)
                or len(set(members.symbols)) != len(members.symbols) or set(data) != set(members.symbols)):
            raise ValueError("future or incomplete constituents")
    end = params.force_exit_time.hour * 60 + params.force_exit_time.minute - 540
    for code, (bars, history) in data.items():
        dates = [r["date"] for r in history]
        if (not re.fullmatch("[0-9]{6}", code) or len(history) < params.min_history
                or dates != sorted(set(dates)) or dates[-1] >= day.replace("-", "")
                or any(not re.fullmatch("[0-9]{8}", d) or date.fromisoformat(d[:4]+"-"+d[4:6]+"-"+d[6:]).weekday() > 4 for d in dates)):
            raise ValueError("future, missing or inconsistent history")
        for row in history:
            if (not all(positive(row[k]) for k in ("open","high","low","close","volume"))
                    or not row["low"] <= min(row["open"],row["close"]) <= max(row["open"],row["close"]) <= row["high"]):
                raise ValueError("invalid history")
        if len(bars) <= end:
            raise ValueError("missing closing minute")
        for i, b in enumerate(bars[:end+1]):
            if (b.t != time(9+i//60, i%60) or not all(positive(x) for x in (b.open,b.high,b.low,b.close))
                    or not b.low <= min(b.open,b.close) <= max(b.open,b.close) <= b.high
                    or type(b.volume) not in (int, float) or not math.isfinite(b.volume) or b.volume < 0):
                raise ValueError("minute gap or invalid OHLCV")
    return end


def tick_price(price, *, buy):
    tick = krx_tick(price)
    return (math.ceil if buy else math.floor)(price / tick) * tick


def summary(trades):
    wins = sum(t.net for t in trades if t.net > 0)
    losses = -sum(t.net for t in trades if t.net < 0)
    cost = sum(t.spent for t in trades)
    return {"trades":len(trades), "net":wins-losses,
            "turnover_return_pct":(wins-losses)*100/cost if cost else None,
            "profit_factor":wins/losses if losses else None}


@dataclass(frozen=True)
class Trial:
    """Offline hypotheses only. The default mirrors the original single-open replay."""
    opens: int = 1
    opening_range: bool = False
    failed_breakout_exit: bool = False
    initial_tick: bool = False
    reclaim: bool = False
    protect_gain: bool = False

    def __post_init__(self):
        if (type(self.opens) is not int or self.opens not in (1,3)
                or type(self.opening_range) is not bool or type(self.failed_breakout_exit) is not bool
                or type(self.initial_tick) is not bool or type(self.reclaim) is not bool
                or type(self.protect_gain) is not bool or self.opening_range and self.reclaim):
            raise ValueError("unsupported execution study")


def limit_check(b, limit, qty, costs, *, halted, in_session):
    """Next opening print plus adverse slippage, rounded up. Never infer a fill from the low."""
    raw = costs.buy_fill(b.open)
    charged = tick_price(raw,buy=True)
    reasons = []
    if halted:
        reasons.append("halt")
    if not in_session:
        reasons.append("outside_entry")
    if b.open % krx_tick(b.open):
        reasons.append("opening_off_tick")
    if b.open > limit:
        reasons.append("open_above_limit")
    elif raw > limit:
        reasons.append("slippage_above_limit")
    elif charged > limit:
        reasons.append("rounding_above_limit")
    if b.volume < qty:
        reasons.append("volume_below_quantity")
    return dict(at=b.t.isoformat(),opening=b.open,volume_proxy=b.volume,
                raw_with_slippage=raw,tick=krx_tick(raw),required_price=charged,
                excess_krw=max(0,charged-limit),reasons=reasons)


def reclaim_pick(data, index, eligible):
    """Buy a recovery through the intraday volume-weighted close after a pullback."""
    if index < 30:
        return None
    picks = []
    for code in sorted(eligible):
        bars = data[code][0]
        b = bars[index]
        prior = bars[:index]
        volume = sum(v.volume for v in prior)
        if not volume or b.close <= b.open or b.close <= bars[0].open:
            continue
        level = sum(v.close*v.volume for v in prior)/volume
        recent = prior[-10:]
        avg = sum(v.volume for v in recent)/len(recent)
        if (prior[-1].close <= level < b.close <= level*1.005 and
                min(v.low for v in recent)<=level*.995 and 0 < avg < b.volume):
            picks.append((-b.volume/avg,code,level))
    if picks:
        _,symbol,anchor = min(picks)
        return symbol,anchor
    return None


def opening_pick(data, volumes, consumed, index, when, params, chase_pct):
    """First observed crossing only. Rank all names on completed bars at the same time."""
    if index < 30:
        return None
    ranked = sorted(data,key=lambda c:(-data[c][0][index].close/data[c][0][0].open,c))
    for rank, code in enumerate(ranked):
        if code in consumed:
            continue
        bars, hist = data[code]
        b = bars[index]
        level = max(max(x.high for x in bars[:30]),breakout_target(
            bars[0].open,hist[-1]["high"],hist[-1]["low"],params.k))
        if b.close <= level:
            continue
        consumed.add(code)
        if rank*4 >= len(ranked) or b.close <= b.open:
            continue
        average = sum(x.volume for x in bars[index-20:index])/20
        if average <= 0 or b.volume <= average:
            continue
        sig = evaluate_entry(hist,bars[0].open,b.close,volumes[code],
                             replace(params,volume_ratio=0),day_fraction(when))
        if guard_entry(sig,b.close,chase_pct).buy:
            return code,level
    return None


def replay(sessions, params, *, costs=CostModel(), risk=Limits(), membership=None,
           previous_peak=None, trial=Trial()):
    """Replay without account access. Future tape only resolves previously submitted intents."""
    if type(trial) is not Trial:
        raise ValueError("unknown offline trial")
    check_inputs(params,costs,risk)
    cash = risk.capital
    peak = cash if previous_peak is None else previous_peak
    if not positive(peak) or peak < cash:
        raise ValueError("invalid initial peak")
    dd = worst_day = 0.
    trades, daily, proposals, intents = [], {}, [], []
    misses = unaffordable = submitted = 0
    unaffordable_by_code, open_price_blocks = {}, {}
    # Keep conservative planning costs even when modeling cheaper executions.
    buy_cost = max(profile.BUY_BUFFER,costs.fee_pct + costs.slippage_pct)
    sell_cost = max(profile.SELL_BUFFER,costs.fee_pct + costs.sell_tax_pct + costs.slippage_pct)
    planning_cost = buy_cost + sell_cost
    cost_ok = ((1+params.take_profit_pct/100)*(1-sell_cost/100) /
               (1+buy_cost/100)-1)*100 >= profile.MIN_NET
    if not sessions:
        raise ValueError("missing sessions")
    universe = None
    persistent_halt = cash <= peak*(1-risk.halt_pct/100)
    for day, data in sorted(sessions.items()):
        end = validate(day, data, params, membership)
        if membership is None:
            if universe is not None and set(data) != universe:
                raise ValueError("unexplained change to the study universe")
            universe = set(data)
        start = cash
        opening_room = max(0,start-peak*(1-risk.halt_pct/100))
        opening_budget = min(start*risk.position_pct/100, risk.entry_cap or start,
                             opening_room*100/(params.stop_loss_pct+planning_cost)/risk.max_positions,
                             .90*opening_room*100/(params.stop_loss_pct+planning_cost+risk.stop_slip_pct)
                             /risk.max_positions)
        for symbol,(bars,_) in data.items():
            unit = bars[0].open*(1+max(risk.reserve_pct,costs.fee_pct)/100)
            if unit > opening_budget:
                open_price_blocks[symbol] = open_price_blocks.get(symbol,0)+1
        high_water_halt = persistent_halt or cash <= peak * (1-risk.halt_pct/100)
        positions, pending, watching, used = {}, {}, {}, set()
        sold, bought, too_expensive = {}, {}, set()
        volumes = dict.fromkeys(data, 0.)
        consumed, anchors, below = set(), {}, {}
        opening_chosen = False
        eligible = {code for code,(bars,_) in data.items() if
                    bars[0].open*(1+max(risk.reserve_pct,costs.fee_pct)/100) <= opening_budget}
        def dispose(code, b, qty, why, level):
            nonlocal cash
            lot = positions[code]
            if qty > b.volume or qty < 1 or qty > lot.position.qty:
                raise ValueError("exit liquidity unverified; unresolved holding")
            stress = risk.stop_slip_pct if why in ("STOP_LOSS","HALT","TRAILING_STOP") else 0
            price = tick_price(costs.sell_fill(level)*(1-stress/100), buy=False)
            if price <= 0:
                raise ValueError("bad sale")
            proceeds = costs.sell_proceeds(price,qty)
            intents.append(dict(day=day,code=code,side="SELL",at=b.t.isoformat(),qty=qty,
                                limit=None,price=price,unadjusted=level,filled=qty,reason=why))
            cash += proceeds
            lot.received += proceeds
            lot.position.qty -= qty
            if lot.position.qty:
                lot.position.partial_taken = True
            else:
                trades.append(Trade(day,code,lot.entered,b.t.isoformat(),lot.initial_qty,
                                    lot.spent,lot.received,why))
                del positions[code]

        for i in range(end+1):
            tape = {c:v[0][i] for c,v in data.items()}
            for code, (qty,why) in sold.items():
                dispose(code,tape[code],qty,why,tape[code].open)
            sold = {}
            for code, (due,qty,limit) in list(pending.items()):
                if i != due:
                    continue
                del pending[code]
                b = tape[code]
                check = limit_check(b,limit,qty,costs,halted=high_water_halt,
                                    in_session=is_entry_time(b.t,params))
                price = check["required_price"]
                fill = not check["reasons"]
                intent = next(row for row in reversed(intents) if row["day"] == day
                              and row["code"] == code and row["side"] == "BUY")
                intent["checks"].append(check)
                # Keep the original quantity, price and risk reservation. No resubmission.
                if (not fill and not high_water_halt and is_entry_time(b.t,params)
                        and len(intent["checks"]) < trial.opens and i+1 < end
                        and is_entry_time(time(9+(i+1)//60,(i+1)%60),params)):
                    pending[code] = (i+1,qty,limit)
                    continue
                intent.update(price=price if fill else None,filled=qty if fill else 0,
                              outcome="filled" if fill else "unfilled",evaluated_at=b.t.isoformat())
                if not fill:
                    misses += 1
                    continue
                intent["unadjusted"] = b.open
                spent = costs.buy_cost(price,qty)
                if spent > cash:
                    raise ValueError("overcommitted cash")
                cash -= spent
                positions[code] = Lot(PositionState(code,qty,price,price),b.t.isoformat(),qty,spent)
                bought[code] = qty
            for code,b in tape.items():
                volumes[code] += b.volume
            for code,lot in list(positions.items()):
                b, pos = tape[code],lot.position
                if i == end:
                    dispose(code,b,pos.qty,"EOD_CLOSE",b.open)
                    continue
                stop = pos.avg_price*(1-params.stop_loss_pct/100)
                # Resolve adverse extremes first. No same-candle profit on a high.
                if b.low <= stop:
                    if bought.get(code,0)+pos.qty > b.volume:
                        raise ValueError("ambiguous same-minute liquidity")
                    dispose(code,b,pos.qty,"STOP_LOSS",min(b.open,b.low))
                    continue
                below[code] = below.get(code,0)+1 if b.close < anchors[code] else 0
                exits = (replace(params,take_profit_pct=min(params.take_profit_pct,params.stop_loss_pct))
                         if trial.failed_breakout_exit else params)
                signal = evaluate_exit(pos,b.close,b.t,exits)
                if trial.failed_breakout_exit and below[code] >= 2:
                    sold[code] = (pos.qty,"FAILED_BREAKOUT")
                elif signal.action != ExitAction.NONE:
                    sold[code] = (signal.qty,signal.action.value)
                elif (trial.protect_gain and pos.highest_price >= pos.avg_price*1.01
                      and b.close <= pos.highest_price*.995):
                    # Use completed closes only. The next opening may gap below break-even.
                    sold[code] = (pos.qty,"GAIN_RETRACE")
            bought.clear()
            equity = cash + sum(costs.sell_proceeds(costs.sell_fill(tape[c].close),lot.position.qty)
                                for c,lot in positions.items())
            peak = max(peak,equity)
            dd = max(dd, 100*(1-equity/peak))
            worst_day = max(worst_day,100*(1-equity/start))
            if equity <= max(start,peak)*(1-risk.halt_pct/100):
                persistent_halt = high_water_halt = True
                sold = {c:(lot.position.qty,"HALT") for c,lot in positions.items()}
                for row in intents:
                    if row["day"] == day and row.get("outcome") == "pending":
                        row["outcome"] = "halt"
                misses += len(pending)
                pending.clear()
            if not cost_ok or high_water_halt or len(used) >= risk.max_entries or i+1+risk.extra_delay >= end:
                continue
            when = time(9+(i+1)//60,(i+1)%60)
            if not is_entry_time(when,params):
                continue
            selection = None
            if trial.opening_range or trial.reclaim:
                if opening_chosen:
                    continue
                selection = (reclaim_pick(data,i,eligible) if trial.reclaim else
                             opening_pick(data,volumes,consumed,i,when,params,risk.chase_pct))
                if selection is None:
                    continue
                opening_chosen = True
            for code in ([selection[0]] if selection else sorted(tape)):
                if len(positions)+len(pending) >= risk.max_positions or len(used) >= risk.max_entries:
                    break
                if code in used:
                    continue
                b = tape[code]
                bars, history = data[code]
                old = watching.pop(code,None)
                if selection:
                    # This is a first-cross signal, not a second order or a hindsight substitute.
                    old = (i-1,b.close)
                if old is None:
                    # Cumulative volume up to the last completed bar only.
                    sig = evaluate_entry(history,bars[0].open,b.close,volumes[code],params,day_fraction(when))
                    if sig.buy:
                        if guard_entry(sig,b.close,risk.chase_pct).buy:
                            watching[code] = (i,b.close)
                    continue
                if old[0] != i-1:
                    continue
                fresh = dict(price=b.close, open=bars[0].open, volume=volumes[code], trading_halt=False)
                if trial.reclaim:
                    limit = tick_price(b.close,buy=False)
                    ceiling = selection[1] * (1+min(.5,risk.chase_pct)/100)
                else:
                    entry_params = replace(params,volume_ratio=0) if selection else params
                    approved,limit,_ = recheck_limit(history,old[1],fresh,entry_params,when,time(9),
                                                      risk.chase_pct,True)
                    if not limit:
                        continue
                    ceiling = approved.target_price*(1+risk.chase_pct/100)
                if selection and limit <= selection[1]:
                    continue
                if limit > ceiling:
                    continue
                if trial.initial_tick:
                    # Fix the ceiling before reading any future quote. No subsequent repricing.
                    plus = limit+krx_tick(limit)
                    if plus <= ceiling and plus % krx_tick(plus)==0:
                        limit = plus
                reserved = sum(costs.buy_cost(lim,q) for _,q,lim in pending.values())
                floor = max(start,peak)*(1-risk.halt_pct/100)
                risk_budget = max(0,equity-floor)*100/(params.stop_loss_pct+planning_cost)/risk.max_positions
                assigned = portfolio_budget(
                    equity=equity, floor=floor, slots=risk.max_positions, stop_pct=params.stop_loss_pct,
                    buy_pct=buy_cost, sell_pct=sell_cost, extra_pct=risk.stop_slip_pct,
                    positions=[Holding(c,lot.position.qty,lot.position.avg_price,tape[c].close,
                                       costs.sell_proceeds(costs.sell_fill(tape[c].close),1))
                               for c,lot in positions.items()],
                    pending=[(c,q,lim) for c,(_,q,lim) in pending.items()])
                budget = min(cash-reserved,equity*risk.position_pct/100,risk_budget,assigned.available)
                if risk.entry_cap is not None:
                    budget = min(budget,risk.entry_cap)
                qty = math.floor(budget/(max(old[1],limit)*(1+max(risk.reserve_pct,costs.fee_pct)/100)))
                if qty <= 0:
                    if code not in too_expensive:
                        unaffordable += 1
                        unaffordable_by_code[code] = unaffordable_by_code.get(code,0)+1
                        too_expensive.add(code)
                    continue
                anchors[code] = selection[1] if selection else approved.target_price
                pending[code] = (i+1+risk.extra_delay,qty,limit)
                proposals.append((day,code,when.isoformat()))
                intents.append(dict(day=day,code=code,side="BUY",at=when.isoformat(),qty=qty,
                                    limit=limit,decision_close=b.close,price=None,filled=0,
                                    reason="ENTRY",checks=[],outcome="pending"))
                submitted += 1
                used.add(code)
        if positions or pending or sold:
            raise ValueError("incomplete session close")
        daily[day] = cash-start
    return {**summary(trades),"halted":persistent_halt,"closing_equity":cash,"peak":peak,"orders":submitted,"missed":misses,"zero_qty":unaffordable,
            "capital_return_pct":100*(cash/risk.capital-1),"drawdown_pct":dd,"worst_day_pct":worst_day,
            "zero_qty_symbol_days":dict(sorted(unaffordable_by_code.items())),
            "opening_budget_blocked_symbol_days":dict(sorted(open_price_blocks.items())),
            "daily":daily,"completed":trades,"proposals":proposals,"intents":intents,"universe":"dated_input" if membership else "fixed_watchlist",
            "cost_target_ok":cost_ok,"costs_verified":False,"live_approved":False}


CAPITAL_COST = CostModel(profile.FEE_PCT,profile.TAX_PCT,profile.SLIP_PCT)
MIN_ROUND_TRIPS = 200


def stress_plan(params, risk, *, losses=8, train=60, test=20):
    """Fixed size planning approximation. Actual sizing contracts as headroom falls."""
    check_inputs(params,CAPITAL_COST,risk)
    if any(type(v) is not int or v < 1 for v in (losses,train,test)):
        raise ValueError("invalid stress scenario")
    unit_loss = params.stop_loss_pct + profile.BUY_BUFFER + profile.SELL_BUFFER + risk.stop_slip_pct
    initial = min(risk.position_pct,100*(risk.entry_cap or risk.capital)/risk.capital,
                  .90*100*risk.halt_pct/unit_loss/risk.max_positions,
                  100*risk.halt_pct/(unit_loss-risk.stop_slip_pct)/risk.max_positions)
    reduced = min(risk.position_pct, .90*risk.halt_pct*100/(losses*unit_loss))
    sessions = max(30, math.ceil(MIN_ROUND_TRIPS/risk.max_entries))
    return dict(consecutive_stops=losses, initial_exposure_pct=initial,
                estimated_first_loss_pct=initial*unit_loss/100,
                reduced_position_pct=reduced,
                approximate_streak_loss_pct=min(initial,reduced)*unit_loss*losses/100,
                earliest_complete_sessions=train + max(2,math.ceil(sessions/test))*test,
                minimum_round_trips=MIN_ROUND_TRIPS, halt_pct=risk.halt_pct,
                loss_guaranteed=False, live_approved=False)


def compare(sessions, params, risk=Limits(), membership=None):
    """One intervention at a time. This table does not nominate the winning parameter."""
    rules = {
        "reference": (params,risk,CostModel()),
        "three_percent_exposure": (params,replace(risk,position_pct=min(3.,risk.position_pct)),CostModel()),
        "without_volume": (replace(params,volume_ratio=0),risk,CostModel()),
        "without_rsi": (replace(params,rsi_min=0,rsi_max=100),risk,CostModel()),
        "strict_trend": (replace(params,trend_price_ma=0),risk,CostModel()),
        "reduced_target": (replace(params,take_profit_pct=2.,stop_loss_pct=1.5),risk,CostModel()),
        "less_chasing": (params,replace(risk,chase_pct=min(.5,risk.chase_pct)),CostModel()),
        "later_fill": (params,replace(risk,extra_delay=1),CostModel()),
        "no_slippage_diagnostic": (params,risk,CostModel(.015,.2,0)),
        "higher_fees": (params,risk,CostModel(.03,.2,.1)),
        "capital_stress": (params,risk,CAPITAL_COST),
        "smaller_entries": (params,replace(risk,position_pct=stress_plan(params,risk)["reduced_position_pct"]),CostModel()),
    }
    return {name:replay(sessions,p,costs=c,risk=r,membership=membership) for name,(p,r,c) in rules.items()}


def validation_summary(results):
    """Count completed round trips only. Never treat undefined PF as excellent."""
    combined = [t for result in results for t in result["completed"]]
    total = summary(combined)
    # walk_forward carries the account and peak between non-overlapping windows.
    days = [day for r in results for day in r["daily"]]
    if days != sorted(set(days)) or any(t.day not in r["daily"] for r in results for t in r["completed"]):
        raise ValueError("overlapping or disordered validation")
    reasons = []
    if len(results) < 2 or len(days) < 30:
        reasons.append("insufficient_validation_sessions")
    if len(combined) < MIN_ROUND_TRIPS:
        reasons.append("insufficient_round_trips")
    if any(r["trades"] and r["profit_factor"] is None for r in results):
        reasons.append("profit_factor_undefined_no_loss_sample")
    if any(r["net"] <= 0 or (r["profit_factor"] or 0) < 1.3 for r in results) or (total["profit_factor"] or 0) < 1.3:
        reasons.append("cost_adjusted_profit_factor")
    if any(r["drawdown_pct"] > profile.TARGET_PCT or r["worst_day_pct"] > profile.TARGET_PCT or r["halted"] for r in results):
        reasons.append("drawdown_or_day_loss")
    starting = results[0]["closing_equity"]-sum(results[0]["daily"].values()) if results else None
    account_return = 100*total["net"]/starting if starting and combined else None
    return {**total, "capital_return_pct":account_return, "sessions":len(days),"failed_checks":reasons,"statistical_screen":not reasons,
            "live_approved":False}


def walk_forward(sessions, params, *, risk=Limits(), train=60, test=20, membership=None):
    """Rolling train-only selection. Evaluate on later, disjoint windows.
    Fixed grid, conservative selection on training costs; no investment authority.
    """
    if any(type(n) is not int or n <= 0 for n in (train,test)):
        raise ValueError("invalid windows")
    days = sorted(sessions)
    folds, normal, stress, baseline, conservative = [], [], [], [], []
    choices = (params, replace(params,volume_ratio=max(1.8,params.volume_ratio)),
               replace(params,take_profit_pct=2.,stop_loss_pct=1.5))
    if membership is None and len({tuple(sorted(v)) for v in sessions.values()}) > 1:
        raise ValueError("unexplained universe switch across windows")
    for i in range(train,len(days)-test+1,test):
        if any(rows and rows[-1]["halted"] for rows in (normal,stress,baseline,conservative)):
            break
        learning = {day:sessions[day] for day in days[i-train:i]}
        holdout = {day:sessions[day] for day in days[i:i+test]}
        scores = []
        for p in choices:
            stats = replay(learning,p,risk=risk,costs=CostModel(.03,.2,.1),membership=membership)
            pf = stats["profit_factor"]
            scores.append((bool(stats["trades"] >= 10 and pf and pf >= 1.3 and stats["net"] > 0
                                and not stats["halted"] and stats["drawdown_pct"] <= profile.TARGET_PCT
                                and stats["worst_day_pct"] <= profile.TARGET_PCT),
                           stats["net"],-stats["drawdown_pct"]))
        winner = max(range(len(scores)), key=scores.__getitem__)
        qualified = scores[winner][0]
        if not qualified:
            winner = 0  # still show the predeclared baseline for a failed training window
        folds.append(dict(train_end=days[i-1], start=days[i], end=days[i+test-1],
                          selected=winner, qualified=qualified))
        for out,cost,decision in ((normal,CostModel(),winner), (stress,CostModel(.03,.2,.1),winner),
                                  (baseline,CostModel(),0), (conservative,CAPITAL_COST,winner)):
            capital = out[-1]["closing_equity"] if out else risk.capital
            peak = out[-1]["peak"] if out else risk.capital
            out.append(replay(holdout,choices[decision],risk=replace(risk,capital=capital),costs=cost,
                              membership=membership,previous_peak=peak))
    stats, adverse = validation_summary(normal), validation_summary(stress)
    reference = validation_summary(baseline)
    conservative_stats = validation_summary(conservative)
    matched = bool(folds and len(folds) == (len(days)-train)//test and reference["sessions"] == stats["sessions"] and
                   all(w["qualified"] for w in folds) and reference["trades"] and stats["trades"])
    improvement = (stats["net"]-reference["net"])*100/risk.capital if matched else None
    sensitivity_ok = bool(stress and not any(v["halted"] for v in stress)
                          and (adverse["profit_factor"] or 0)>=1 and adverse["net"]>=0
                          and matched and adverse["sessions"]==stats["sessions"])
    return dict(folds=folds, reference_cost=stats, stressed_cost=adverse,
                primary_cost_review=dict(status="unavailable_without_authenticated_order_costs",
                    profit_factor=None, passed=None, minimum_pf=1.3, minimum_completed=MIN_ROUND_TRIPS,
                    daily_target_pct=profile.TARGET_PCT, drawdown_target_pct=profile.TARGET_PCT),
                cost_scenarios=dict(assumed=vars(CostModel()), fee_and_slippage_x2=vars(CostModel(.03,.2,.1)),
                                    conservative=vars(CAPITAL_COST)),
                double_fee_slippage_diagnostic=dict(pf_threshold=1., passed=sensitivity_ok,
                    status="assumptions_only", changes_acceptance=False),
                conservative_cost=conservative_stats,
                plan=stress_plan(params,risk,train=train,test=test),
                unchanged_strategy=reference, capital_return_change_pp=improvement,
                screen=stats["statistical_screen"] and adverse["statistical_screen"] and
                       conservative_stats["statistical_screen"] and matched and improvement > 0,
                operational_equivalence=False, promotion_eligible=False,
                blockers=["unverified_broker_costs","news_and_orderbook_not_replayed",
                          "independent_registration_not_checked",
                          "fixed_universe" if membership is None else "verify_constituent_provenance"],
                live_approved=False)


def match_filter_observations(proposals, rows, config_hash, *, details=False):
    """Compare a frozen reference replay to already observed decisions, without changing returns."""
    import re
    if not re.fullmatch("[a-f0-9]{64}",config_hash):
        raise ValueError("invalid configuration digest")
    kst = timezone(timedelta(hours=9))
    samples = {}
    for r in rows:
        stamp = datetime.fromisoformat(r["at"])
        if (stamp.utcoffset() != timedelta(hours=9) or r["config"] != config_hash
                or not re.fullmatch("[0-9]{6}",r["code"]) or r["ai_enabled"] is not False
                or r["stage"] not in ("ai","chase","news","dart","flow","sizing","quote","candidate")):
            raise ValueError("unmatched filter history")
        samples.setdefault((stamp.date().isoformat(),r["code"]),[]).append((stamp,r))
    counts = {"candidate":0,"blocked":0,"unobserved":0,"ambiguous":0,"incomplete":0}
    if len(set(proposals)) != len(proposals):
        raise ValueError("duplicate proposal")
    trace = []
    for day,code,when in proposals:
        cutoff = datetime.combine(date.fromisoformat(day),time.fromisoformat(when),tzinfo=kst)
        events = [r for stamp,r in samples.get((day,code),[]) if 0 <= (cutoff-stamp).total_seconds() < 60]
        if not events:
            verdict = "unobserved"
        elif len(events) > 1:
            verdict = "ambiguous"
        elif events[0]["stage"] != "candidate":
            verdict = "blocked"
        else:
            event = events[0]
            ok = (event["dart_checked"] is True and positive(event["factor"]) and event["factor"] <= 1
                  and re.fullmatch("[a-f0-9]{64}",event["news_id_hash"] or ""))
            verdict = "candidate" if ok else "incomplete"
        counts[verdict] += 1
        if details:
            trace.append(dict(day=day,code=code,at=when,verdict=verdict,
                              stage=events[0]["stage"] if len(events)==1 else None))
    return dict(counts, live_approved=False, operational_equivalence=False,trace=trace)
