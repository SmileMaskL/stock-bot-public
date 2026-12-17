"""Domestic portfolio loss budgeting shared by the simulator and the paper candidate."""
from dataclasses import dataclass
import math


def price(value):
    if type(value) not in (int,float) or not math.isfinite(value) or value <= 0:
        raise ValueError("invalid exposure valuation")
    return value


@dataclass(frozen=True)
class Holding:
    code: str
    quantity: int
    entry: float
    market: float
    # Per share amount actually included in current equity (potentially net of costs).
    carrying: float


@dataclass(frozen=True)
class Budget:
    headroom: float
    committed_loss: float
    available: float


def portfolio_budget(*, equity, floor, slots, stop_pct, buy_pct, sell_pct, extra_pct,
                     positions, pending):
    """Reserve losses to the worse of the stop or current price. Never credit a sale in flight."""
    if (type(slots) is not int or slots <= 0
            or any(type(x) not in (int,float) or not math.isfinite(x) or x < 0
                   for x in (buy_pct,sell_pct,extra_pct))):
        raise ValueError("invalid loss profile")
    loss_pct = price(stop_pct)+buy_pct+sell_pct+extra_pct
    if loss_pct >= 100:
        raise ValueError("invalid loss assumption")
    room = max(0., price(equity)-price(floor))
    codes = set()
    used = 0.
    for h in positions:
        if (not h.code or h.code in codes or type(h.quantity) is not int or h.quantity <= 0
                or price(h.carrying) > price(h.market)):
            raise ValueError("invalid inventory")
        codes.add(h.code)
        worst = min(h.market, price(h.entry)*(1-stop_pct/100))*(1-(sell_pct+extra_pct)/100)
        used += h.quantity*max(0., h.carrying-worst)
    for code,q,limit in pending:
        if type(q) is not int or q <= 0 or not code:
            raise ValueError("invalid unfilled quantity")
        codes.add(code)
        used += q*price(limit)*loss_pct/100
    # Keep 10% of remaining room for gaps, beyond the account's pre-existing reserve.
    remaining_slots = slots-len(codes)
    available = (max(0., .90*room-used)*100/loss_pct/remaining_slots if remaining_slots > 0 else 0.)
    return Budget(room,used,available)


def ledger_budget(db, snapshot, day, equity, cap, slots, *, code=None, exclude=None):
    """Read remaining buy quantities from the journal on every check, including after restart."""
    if snapshot is None or snapshot[0] != day or snapshot[1] != equity or cap.day != day:
        return 0.
    positions = snapshot[2]
    ledger = {s['code']:s for s in db.all_positions() if s['qty']}
    if set(ledger) != {h.code for h in positions} or code in ledger:
        return 0.
    for h in positions:
        state = ledger[h.code]
        if (state['qty'] != h.quantity or state['avg_price'] != h.entry
                or db.owned_shares(h.code,state['entry_date']) != h.quantity):
            return 0.
    pending = []
    found = exclude is None
    for order in db.open_orders():
        if order["id"] == exclude:
            if found or order["status"]!="PENDING_SUBMIT" or order["code"]!=code or order["side"]!="BUY":
                return 0.
            found = True
            continue
        if (order["trade_date"] != day or order["side"] != "BUY" or order["order_type"] != "LIMIT"
                or order["code"] == code or order["status"] == "UNCERTAIN"):
            return 0.
        q = order["qty"]-order["filled_qty"]
        if (not 0 < q <= order["qty"] or (order["filled_qty"] and
                (order["code"] not in ledger or ledger[order["code"]]["qty"] != order["filled_qty"]))):
            return 0.
        pending.append((order["code"],q,order["price"]))
    if not found:
        return 0.
    p = cap.p
    start = price(db.get_daily_state(day)["start_equity"])
    peak = price(cap.peak)
    floor = max(start*(1-(p['daily_target_pct']-p['reserve_pct'])/100),
                peak*(1-(p['drawdown_target_pct']-p['reserve_pct'])/100))
    return portfolio_budget(equity=equity, floor=floor, slots=slots,
                            stop_pct=p['stop_loss_pct'],
                            buy_pct=p['buy_fee_pct']+p['slippage_each_side_pct'],
                            sell_pct=p['sell_fee_pct']+p['sell_tax_pct']+p['slippage_each_side_pct'],
                            extra_pct=p['slippage_each_side_pct'],
                            positions=positions,pending=pending).available
