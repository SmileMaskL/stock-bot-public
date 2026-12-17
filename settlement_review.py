"""Local-only settlement reconciliation. A file digest is not issuer authentication."""
import csv
from datetime import datetime
from decimal import Decimal
import hashlib
import io
import re

from order_cost_audit import amount, reconcile

FIELDS = ("account_scope","trade_date","odno","code","side","filled_qty","filled_amount",
          "commission","tax","currency","settled")
KOREAN = ("계좌지문","주문일","주문번호","종목코드","매매구분","총체결수량","총체결금액",
          "수수료","세금","통화","정산확정")


def require(ok):
    if not ok:
        raise ValueError("Settlement evidence unavailable or inconsistent")


def csv_statement(raw, digest, scope):
    """Strict interchange for an ORIGINAL export or a privately normalized derivative.

    No spreadsheet evaluation. Keep leading zeroes. Only non-negative whole KRW amounts.
    """
    require(0 < len(raw) <= 8_000_000 and hashlib.sha256(raw).hexdigest() == digest)
    require(isinstance(scope,str) and re.fullmatch("[0-9a-f]{16}",scope))
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("cp949")
    table = csv.reader(io.StringIO(text),strict=True)
    heading = tuple(next(table,()))
    require(heading in (FIELDS,KOREAN))
    orders = []
    seen = set()
    for fields in table:
        require(len(fields) == len(FIELDS) and len(orders)<50000)
        row = dict(zip(FIELDS,fields))
        row["side"] = {"매수":"BUY","매도":"SELL"}.get(row["side"],row["side"])
        require(row.pop("settled") in ("true","확정") and row["currency"] == "KRW"
                and row["account_scope"] == scope and row["side"] in ("BUY","SELL")
                and re.fullmatch("[0-9]{8}",row["trade_date"])
                and re.fullmatch("[0-9A-Z]{6}",row["code"])
                and re.fullmatch("[0-9]{1,20}",row["odno"]) and int(row["odno"])>0)
        require(datetime.strptime(row["trade_date"],"%Y%m%d").weekday()<5)
        identity = (row["trade_date"],int(row["odno"]))
        require(identity not in seen)
        seen.add(identity)
        for k in ("filled_qty","filled_amount","commission","tax"):
            require(re.fullmatch("(?:0|[1-9][0-9]{0,15})",row[k]))
            row[k] = int(row[k])
        require(row["filled_qty"] > 0 and row["filled_amount"] > row["tax"]+row["commission"]
                and (row["side"] != "BUY" or row["tax"] == 0))
        orders.append(row)
    require(orders)
    return dict(schema=1,currency="KRW",account_scope=scope,orders=orders)


def order_key(row):
    return tuple(row[k] for k in ("trade_date","odno","code","side"))


def compare_costs(fills, scope, observations, *, statement=None, digest=None):
    require((statement is None) == (digest is None))
    evidence = csv_statement(statement,digest,scope) if statement is not None else None
    result = reconcile(fills,evidence,account_scope=scope,daily_observations=observations)
    cross = result["daily_cross_check"]
    if evidence:
        require(not result["issues"] and result["orders_with_matched_costs"] == len(evidence["orders"])
                and not result["invalid_execution_rows"] and not result["unidentified_execution_rows"])
    daily = {r["trade_date"]:r["status"] for r in cross["days"]}
    usable = {}
    for row in (evidence or {}).get("orders",[]):
        # A partial day's costs can match an order, but cannot establish the day's net result.
        if daily.get(row["trade_date"]) == "observed_cost_match":
            usable[order_key(row)] = (row["commission"],row["tax"])
    by_side = {}
    for side in ("BUY","SELL"):
        covered = [row for row in (evidence or {}).get("orders",[]) if row["side"]==side and order_key(row) in usable]
        if covered:
            total = sum(x["filled_amount"] for x in covered)
            by_side[side] = {k+"_pct":float(100*Decimal(sum(x[k] for x in covered))/total)
                             for k in ("commission","tax")}
    return dict(filled_orders=result["orders_with_fills"], matched=result["orders_with_matched_costs"],
                daily_cross_checked=len(usable), daily_status=daily, file_digest=digest,
                observed_rates_for_diagnostics=by_side, issues=result["issues"],
                origin_authenticated=False, broker_rates_verified=False, final_settlement_verified=False,
                live_approved=False), usable


def episode_cost(orders, fills_by_order, usable):
    """Order fees are applied once, even for split fills. No second charge to account equity."""
    gross = Decimal(0)
    commission = tax = qty = 0
    spent = Decimal(0)
    if not orders:
        return None
    for order in orders:
        legs = fills_by_order.get(order["id"],[])
        if not legs or order_key(order) not in usable:
            return None
        value = sum(amount(x["price"])*amount(x["qty"]) for x in legs)
        fee,levy = usable[order_key(order)]
        commission += fee
        tax += levy
        if order["side"]=="BUY":
            spent += value+fee
            gross -= value
            qty += order["filled_qty"]
        else:
            gross += value
            qty -= order["filled_qty"]
        if qty < 0:
            return None
    if qty or not spent:
        return None
    net = gross-commission-tax
    return dict(gross_krw=float(gross),commission_krw=commission,tax_krw=tax,
                imported_net_krw=float(net),imported_return_pct=float(net*100/spent),
                double_commission_net_krw=float(net-commission),origin_authenticated=False)
