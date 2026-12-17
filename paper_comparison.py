"""Offline private paper comparison. Never imports a broker client or writes to a ledger."""
from collections import Counter,defaultdict
from contextlib import closing
from datetime import datetime,timedelta
from decimal import Decimal
import hashlib
import io
import json
import re
import sqlite3
import zipfile

from settlement_review import compare_costs, episode_cost, order_key


def check(ok):
    if not ok:
        raise ValueError("Paper evidence validation failed")


def unique(pairs):
    check(len(pairs)==len(dict(pairs)))
    return dict(pairs)


def decode(raw):
    return json.loads(raw,object_pairs_hook=unique)


def paper_state(payload, key, *, statement=None,digest=None):
    """Decrypt the account-bound snapshot in memory, never extract arbitrary ZIP paths."""
    check(0 < len(payload) <= 96*1024**2)
    with zipfile.ZipFile(io.BytesIO(key.decrypt(payload))) as z:
        names = z.namelist()
        check(len(names)==len(set(names)) and not any(n.endswith(("-wal","-shm","-journal")) for n in names))
        check(z.getinfo("trades.db").file_size <= 128*1024**2)
        raw = z.read("trades.db")
    check(raw[:16]==b"SQLite format 3\0" and raw[18:20] in (b"\1\1",b"\2\2"))
    with closing(sqlite3.connect(":memory:")) as db:
        db.deserialize(raw[:18]+b"\1\1"+raw[20:])
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA query_only=ON")
        check(db.execute("PRAGMA integrity_check").fetchall()==[("ok",)])
        check(not db.execute("PRAGMA foreign_key_check").fetchall())
        check(not db.execute("SELECT 1 FROM sqlite_master WHERE type IN ('trigger','view')").fetchone())
        db.row_factory = sqlite3.Row
        meta = {r["key"]:r["value"] for r in db.execute(
            "SELECT key,value FROM meta WHERE key IN ('account','runtime_features_v1','contest_period_v1') "
            "OR key LIKE 'order_context:v1:%' OR key LIKE 'broker_costs:%' OR key LIKE 'filter_stage:v1:%'")}
        scope = meta["account"]
        check(re.fullmatch("[0-9a-f]{16}",scope) and decode(meta["runtime_features_v1"])["mode"]=="virtual")
        orders = [dict(r) for r in db.execute("SELECT * FROM orders ORDER BY id")]
        fills = [dict(r) for r in db.execute("SELECT * FROM executions ORDER BY id")]
        days = {r["trade_date"]:dict(r) for r in db.execute("SELECT trade_date,kill_switch,report_done FROM daily_state")}
    index = {o["id"]:o for o in orders}
    by_order = defaultdict(list)
    for f in fills:
        check(f["order_id"] in index and order_key(f)==order_key(index[f["order_id"]])
              and type(f["qty"]) is int and f["qty"]>0 and f["price"]>0)
        order=index[f["order_id"]]
        local_time(order["ts"],order["trade_date"])
        # A delayed reconciliation may be recorded on a later date. It is not broker execution time.
        recorded=datetime.fromisoformat(f["ts"])
        check(recorded.utcoffset()==timedelta(hours=9) and recorded>=datetime.fromisoformat(order["ts"]))
        by_order[f["order_id"]].append(f)
    identities=set()
    for o in orders:
        local_time(o["ts"],o["trade_date"])
        check(type(o["qty"]) is int and o["qty"]>0 and type(o["filled_qty"]) is int
              and o["order_type"] in ("MARKET","LIMIT") and re.fullmatch("[0-9A-Z]{6}",o["code"]))
        legs=by_order[o["id"]]
        check(sum(f["qty"] for f in legs)==o["filled_qty"] and 0 <= o["filled_qty"] <= o["qty"]
              and o["side"] in ("BUY","SELL") and o["status"] in
              ("FILLED","CANCELLED","CANCELED","EXPIRED","REJECTED","PARTIAL","PENDING_SUBMIT","SUBMITTED","UNCERTAIN"))
        if o["status"]=="FILLED":
            check(o["filled_qty"]==o["qty"] and o["qty"]>0)
        if legs:
            check(re.fullmatch("[0-9]{1,20}",o["odno"]) and int(o["odno"])>0)
            key_id = (o["trade_date"],int(o["odno"]))
            check(o["odno"] and key_id not in identities and o["status"] not in ("REJECTED","PENDING_SUBMIT"))
            identities.add(key_id)
            check(abs(sum(Decimal(str(f["price"]))*f["qty"] for f in legs)
                      -Decimal(str(o["avg_fill_price"]))*o["filled_qty"])<=Decimal("0.000001"))
        encoded=meta.get("order_context:v1:"+str(o["id"]))
        context = decode(encoded) if encoded else {}
        if encoded:
            check(type(context["schema"]) is int and context["schema"]==1 and context["scope"]==scope and context["mode"]=="virtual"
                  and context["day"]==o["trade_date"] and context["period"]==meta.get("contest_period_v1"))
        o["context"]=context
    obs=[]
    for k,v in meta.items():
        if k.startswith("broker_costs:"):
            row=decode(v)
            check(k=="broker_costs:"+row["trade_date"])
            obs.append(row)
    costs,usable=compare_costs(fills,scope,obs,statement=statement,digest=digest)
    return dict(orders=orders,fills=by_order,days=days,costs=costs,usable=usable,
                period=meta.get("contest_period_v1"),digest=hashlib.sha256(payload).hexdigest(),
                observations=[decode(v) for k,v in meta.items() if k.startswith("filter_stage:v1:")])


def local_time(raw,day):
    t = datetime.fromisoformat(raw)
    check(t.utcoffset()==timedelta(hours=9) and t.strftime("%Y%m%d")==day)
    return t.strftime("%H:%M:%S")


def compare_orders(state,model,days,*,source,config_hash,period):
    """One-to-one same-minute comparison. Keep version drift, exit legs and gaps explicit."""
    check(re.fullmatch("[a-f0-9]{40}",source) and re.fullmatch("[a-f0-9]{64}",config_hash))
    check(isinstance(period,str) and re.fullmatch("[a-f0-9]{64}",period))
    days = set(days)
    actual, expected = defaultdict(list),defaultdict(list)
    paper_orders=defaultdict(list)
    def index(d,code,side,when):
        return (d,code,side,when[:5])
    for row in model["intents"]:
        check(row["day"] in days)
        expected[index(row["day"],row["code"],row["side"],row["at"])].append(row)
    for order in state["orders"]:
        day=order["trade_date"]
        d=datetime.strptime(day,"%Y%m%d").date().isoformat()
        if d not in days:
            continue
        code,side=order["code"],order["side"]
        stamp=local_time(order["ts"],day)
        legs=state["fills"].get(order["id"],[])
        ctx=order["context"]
        bound=(ctx.get("source")==source and ctx.get("config")==config_hash
               and state["period"]==period and ctx.get("period")==period)
        observed=dict(at=stamp,qty=order["qty"],filled=order["filled_qty"],
                      limit=order["price"] if order["order_type"]=="LIMIT" else None,
                      price=order["avg_fill_price"] if legs else None, version_match=bound,
                      status=order["status"],last_recorded=legs[-1]["ts"] if legs else None,
                      reason=next((v for v in ("STOP_LOSS","EOD_CLOSE","KILL_SWITCH","TRAILING_STOP",
                        "TAKE_PROFIT_PARTIAL","DART_EXIT","ENTRY") if (order["reason"] or "").startswith(v)),"other"))
        actual[index(d,code,side,stamp)].append(observed)
        if order["filled_qty"]:
            paper_orders[d,code].append(order)
    detail=[]
    for group in sorted(set(expected)|set(actual)):
        day,code,side,minute=group
        observed,projected=actual[group],expected[group]
        state_day=state["days"].get(day.replace("-",""))
        if len(projected)==1 and projected[0]["reason"]=="HALT":
            projected=[dict(projected[0],reason="KILL_SWITCH")]
        if max(len(observed),len(projected))>1:
            status="ambiguous"
        elif not state_day or not state_day["report_done"]:
            status="paper_day_unconfirmed"
        elif not observed:
            status="model_only_halt_recorded" if state_day["kill_switch"] else "model_only"
        elif not projected:
            status="paper_only"
        elif not observed[0]["version_match"]:
            status="unbound_or_other_version"
        elif observed[0]["status"] in ("UNCERTAIN","PENDING_SUBMIT","PARTIAL","SUBMITTED"):
            status="unresolved"
        else:
            status="same_minute"
        compared = [k for k in ("qty","limit","filled","price","reason")
                    if status=="same_minute" and observed[0][k]!=projected[0][k]]
        detail.append(dict(day=day,code=code,side=side,minute=minute,classification=status,
                           paper=observed,simulation=projected,differences=compared))
    episodes=[]
    closed={(t.day,t.code):t for t in model["completed"]}
    check(len(closed)==len(model["completed"]) and all(day in days for day,code in closed))
    for key in sorted(set(paper_orders)|set(closed)):
        d,code=key
        model_trade=closed.get(key)
        observed=paper_orders[key]
        imported=episode_cost(observed,state["fills"],state["usable"])
        related=[row for row in detail if (row["day"],row["code"])==key]
        aligned=bool(model_trade and observed and related and all(
            row["classification"]=="same_minute" and not row["differences"]
            and row["paper"][0]["status"]=="FILLED" for row in related))
        # Always keep old or unresolved paper outcomes out of candidate aggregates.
        eligible=bool(observed and related and all(row["classification"]=="same_minute"
            and row["paper"][0]["status"]=="FILLED" for row in related))
        if not eligible:
            imported=None
        episodes.append(dict(day=d,code=code,aligned=aligned,imported=imported,
                             diagnostic_net_difference_krw=(model_trade.net-imported["imported_net_krw"]
                                 if model_trade and imported else None),
                             simulation_net_krw=model_trade.net if model_trade else None,
                             verified_return_change_pp=None))
    complete=bool(episodes and all(row["aligned"] and row["imported"] for row in episodes)
                  and all(row["classification"]=="same_minute" and not row["differences"] for row in detail)
                  and all(state["days"].get(d.replace("-",""),{}).get("report_done")==1 for d in days))
    diagnostic_pf=None
    if complete:
        net=[row["imported"]["imported_net_krw"] for row in episodes]
        losses=-sum(x for x in net if x<0)
        diagnostic_pf=sum(x for x in net if x>0)/losses if losses else None
    return dict(counts=dict(Counter(row["classification"] for row in detail)),orders=detail,
                unresolved_orders=sum(o["status"] in ("UNCERTAIN","PENDING_SUBMIT","PARTIAL","SUBMITTED")
                                      for group in actual.values() for o in group),
                imported_paper_pf_diagnostic=diagnostic_pf, settled_pf=None,
                order_differences=sum(bool(r["differences"]) for r in detail),
                closed_comparisons=episodes,
                out_of_range_orders=sum(datetime.strptime(o["trade_date"],"%Y%m%d").date().isoformat()
                                        not in days for o in state["orders"]),
                unconfirmed_days=sorted(d for d in days if not state["days"].get(d.replace("-",""),{}).get("report_done")),
                halted_days=sorted(d for d in days if state["days"].get(d.replace("-",""),{}).get("kill_switch")),
                source=source, config=config_hash, period_bound=state["period"]==period,
                source_snapshot=state["digest"],operational_equivalence=False,live_approved=False)
