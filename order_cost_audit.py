"""Read-only structural reconciliation of broker cost evidence, never allocation."""
from collections import Counter
from decimal import Decimal,InvalidOperation


def amount(value):
    if isinstance(value,bool) or value is None: raise ValueError('Invalid amount')
    try: n=Decimal(str(value))
    except InvalidOperation as exc: raise ValueError('Invalid amount') from exc
    if not n.is_finite() or n<0: raise ValueError('Invalid amount')
    return n


def reconcile(executions, evidence=None, *, account_scope=None, daily_observations=None):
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
    matched=set(); issues=[]; total=Decimal(0); cost_by_day={}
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
                cost_by_day[key[0]]=cost_by_day.get(key[0],Decimal(0))+commission+tax
                matched.add(key)
            except ValueError as exc:
                issues.append(str(exc))
    return {'status':'matched_imported_records' if groups and len(matched)==len(groups) and not issues and not unidentified else 'incomplete',
            'unidentified_execution_rows':unidentified,'orders_with_fills':len(groups),'orders_with_matched_costs':len(matched),
            'orders_missing_costs':len(groups)-len(matched),
            'matched_imported_cost_total_krw':format(total,'f') if matched else None,
            'issues':sorted(set(issues)), 'source_authenticity_verified':False,
            'daily_cross_check':daily_cross_check(groups, matched, cost_by_day, daily_observations or [], unidentified),
            'live_readiness_passed':False,
            'limitations':['Daily aggregate costs are not assigned pro-rata to individual orders.',
                          'Matching an imported record does not authenticate its broker origin.',
                          'Final settlement and account/period coverage require independent review.']}


def daily_cross_check(groups, matched, cost_by_day, observations, unidentified=0):
    """Compare only fully covered days; an intraday match is never settlement proof."""
    results=[]
    for day in sorted({key[0] for key in groups}):
        keys={key for key in groups if key[0]==day}
        records=[r for r in observations if r.get('trade_date')==day]
        result={'trade_date':day,'status':'missing_daily_observation'}
        if unidentified or not keys.issubset(matched):
            result['status']='incomplete_order_cost_coverage'
        elif len(records)>1:
            result['status']='ambiguous_daily_observations'
        elif records:
            row=records[0]
            try:
                buy=sum((groups[k]['amount'] for k in keys if k[3]=='BUY'),Decimal(0))
                sell=sum((groups[k]['amount'] for k in keys if k[3]=='SELL'),Decimal(0))
                if any(k[3] not in ('BUY','SELL') for k in keys):
                    raise ValueError('invalid_side')
                reported=amount(row.get('reported_daily_total_cost_krw'))
                result['cost_difference_krw']=format(cost_by_day[day]-reported,'f')
                notional_ok=(buy==amount(row.get('reported_daily_buy_amount_krw')) and
                             sell==amount(row.get('reported_daily_sell_amount_krw')))
                result['status']=('daily_notional_mismatch' if not notional_ok else
                                  'observed_cost_match' if cost_by_day[day]==reported else 'daily_cost_mismatch')
            except ValueError:
                result['status']='invalid_daily_observation'
        results.append(result)
    return {'days':results,'final_settlement_verified':False,
            'all_observed_days_match':bool(results) and all(r['status']=='observed_cost_match' for r in results),
            'warning':'Same-day observations may be provisional or from a different cutoff; never summed or substituted for settled costs.'}
