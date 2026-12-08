"""Read-only structural reconciliation of broker cost evidence, never allocation."""
from collections import Counter
from decimal import Decimal,InvalidOperation


def amount(value):
    if isinstance(value,bool) or value is None: raise ValueError('Invalid amount')
    try: n=Decimal(str(value))
    except InvalidOperation as exc: raise ValueError('Invalid amount') from exc
    if not n.is_finite() or n<0: raise ValueError('Invalid amount')
    return n


def reconcile(executions, evidence=None, *, account_scope=None):
    groups={}
    unidentified=0
    for row in executions:
        if not row.get('odno'):
            unidentified+=1
            continue
        key=(row['trade_date'],str(row['odno']),row['code'],row['side'])
        qty=amount(row['qty']); price=amount(row['price'])
        g=groups.setdefault(key,{'qty':Decimal(0),'amount':Decimal(0)})
        g['qty']+=qty; g['amount']+=qty*price
    evidence=evidence or {}
    records=evidence.get('orders',[])
    scope_ok=bool(account_scope and evidence.get('account_scope')==account_scope)
    keys=[(r.get('trade_date'),str(r.get('odno','')),r.get('code'),r.get('side')) for r in records]
    duplicate=any(n>1 for n in Counter(keys).values())
    matched=set(); issues=[]; total=Decimal(0)
    if records and not scope_ok: issues.append('account_scope_missing_or_mismatch')
    if duplicate: issues.append('duplicate_cost_records')
    if scope_ok and not duplicate:
        for key,row in zip(keys,records):
            try:
                if key not in groups: raise ValueError('unknown_order')
                g=groups[key]
                if amount(row.get('filled_qty'))!=g['qty']: raise ValueError('quantity_mismatch')
                if amount(row.get('filled_amount'))!=g['amount']: raise ValueError('amount_mismatch')
                commission=amount(row.get('commission')); tax=amount(row.get('tax'))
                total+=commission+tax
                matched.add(key)
            except ValueError as exc:
                issues.append(str(exc))
    return {'status':'matched_imported_records' if groups and len(matched)==len(groups) and not issues and not unidentified else 'incomplete',
            'unidentified_execution_rows':unidentified,'orders_with_fills':len(groups),'orders_with_matched_costs':len(matched),
            'orders_missing_costs':len(groups)-len(matched),
            'matched_imported_cost_total_krw':format(total,'f') if matched else None,
            'issues':sorted(set(issues)), 'source_authenticity_verified':False,
            'live_readiness_passed':False,
            'limitations':['Daily aggregate costs are not assigned pro-rata to individual orders.',
                          'Matching an imported record does not authenticate its broker origin.',
                          'Final settlement and account/period coverage require independent review.']}
