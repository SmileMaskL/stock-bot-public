"""A balance shortage is not proof of ownership. Emergency paper exits only."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import math
import json
import hashlib
import os
import re
from runtime_evidence import config_digest
from typing import Callable

URGENT = frozenset({"KILL_SWITCH","STOP_LOSS","TRAILING_STOP","EOD_CLOSE","DART_EXIT"})


@dataclass(frozen=True)
class SellPermit:
    quantity: int
    recheck: Callable[[int], bool]


def verified_remainder(day, code, owned, held, avg, matched_at, now, executions, details):
    """Very narrow exception: one confirmed bot entry, then fully filled manual reductions.

    A previously balanced snapshot is required. No inference from a quantity difference,
    average price alone, other-day fills, a partial response or a pending order.
    """
    if (not 0 < held < owned or matched_at.date() != now.date()
            or now.strftime("%Y%m%d") != day or now < matched_at):
        return False
    fills = [e for e in executions if e["code"] == code]
    if not fills or len({e["order_id"] for e in fills}) != 1:
        return False
    original = fills[0]["odno"]
    if (not isinstance(original,str) or not original.isascii() or not original.isdigit()
            or any(e["side"] != "BUY" or e["odno"] != original for e in fills)
            or sum(e["qty"] for e in fills) != owned
            or not math.isclose(sum(e["qty"]*e["price"] for e in fills), owned*avg, abs_tol=1e-6)):
        return False
    seen, reduction = set(), 0
    for r in details:
        if not r["code"] or r["order_date"] != day or r.get("date_inferred",False):
            return False
        if r["code"] != code:
            continue
        number, qty, price = r["odno"], r["filled_qty"], r["avg_price"]
        if (not isinstance(number,str) or not number.isascii() or not number.isdigit() or not int(number)
                or int(number) in seen or type(qty) is not int or qty <= 0
                or type(r["ord_qty"]) is not int or r["ord_qty"] != qty
                or any(type(r[k]) is not int or r[k] != 0 for k in ("remaining_qty","rejected_qty"))
                or r["cancelled"] is not False or type(price) not in (int,float)
                or not math.isfinite(price) or price <= 0):
            return False
        seen.add(int(number))
        stamp = r["order_time"]
        if len(stamp) != 6 or not stamp.isdigit():
            return False
        ordered = datetime.strptime(day+stamp, "%Y%m%d%H%M%S").replace(tzinfo=now.tzinfo)
        if ordered > now or ordered.hour < 9:
            return False
        if int(number) == int(original):
            if (number != original or r["side"] != "BUY" or qty != owned or ordered > matched_at
                    or not math.isclose(price,avg,abs_tol=1e-6)):
                return False
        elif r["side"] == "SELL" and ordered > matched_at:
            reduction += qty
        else:
            return False
    return int(original) in seen and reduction == owned-held


def _identity(db, cfg, scope, day, code, qty, avg):
    if (not scope or scope != db.get_meta("account") or not re.fullmatch("[0-9a-f]{16}",scope)
            or cfg.mode != "virtual"):
        return None
    source = os.getenv("GITHUB_SHA","")
    if not re.fullmatch("[0-9a-f]{40}",source):
        return None
    fills = [row for row in db.executions_on(day) if row["code"] == code]
    if not fills or db.owned_shares(code,day) != qty:
        return None
    details = [scope,day,code,qty,avg,source,config_digest(cfg),db.get_meta("contest_period_v1"),fills]
    return hashlib.sha256(json.dumps(details,sort_keys=True,allow_nan=False).encode()).hexdigest()


def observation_key(day, code):
    return f"inventory_normal:v1:{day}:{code}"


def invalidate_observation(db,day,code):
    key = observation_key(day,code)
    if db.get_meta(key) not in (None,"invalid"):
        db.set_meta(key,"invalid")


def record_normal(db,cfg,scope,day,code,qty,avg,now):
    identity = _identity(db,cfg,scope,day,code,qty,avg)
    if (identity and now.strftime("%z") == "+0900" and now.strftime("%Y%m%d") == day
            and not db.in_transaction and not db.open_orders()):
        payload = dict(identity=identity,observed_at=now.isoformat())
        db.set_meta(observation_key(day,code),json.dumps(payload,sort_keys=True))


def restore_normal(db,cfg,scope,day,code,qty,avg,now):
    # A prior observation is context for the external reduction check only.
    # It cannot by itself permit any sell or change the bot position.
    if db.in_transaction or db.open_orders() or now.strftime("%z") != "+0900":
        return None
    raw = db.get_meta(observation_key(day,code))
    if not raw or raw == "invalid":
        return None
    try:
        saved = json.loads(raw)
        observed = datetime.fromisoformat(saved["observed_at"])
        identity = _identity(db,cfg,scope,day,code,qty,avg)
        if (not identity or saved != dict(identity=identity,observed_at=observed.isoformat())
                or raw != json.dumps(saved,sort_keys=True) or observed.strftime("%z") != "+0900"
                or observed.strftime("%Y%m%d") != day or now.date() != observed.date()
                or not 0 <= (now-observed).total_seconds() <= 1800):
            return None
        return qty,avg,observed
    except (KeyError,TypeError,ValueError,OverflowError):
        return None
