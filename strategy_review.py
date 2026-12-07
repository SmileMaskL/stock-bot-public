"""Read-only loss attribution and observational before/after comparison.

Historical filters hold recorded quantities/exits fixed: NOT a portfolio backtest.
No order API is imported or called here.
"""
import re
from trade_insights import LEARNED_KINDS, entry_kind_of

COHORT_START = '20261208'


def episodes(rows, cost_pct=0.23):
    active, closed = {}, []
    for row in rows:
        code = row['code']; qty = int(row['qty']); price = float(row['price'])
        if qty <= 0 or price <= 0:
            continue
        if row['side'] == 'BUY':
            cur = active.setdefault(code, dict(code=code, open_date=row['trade_date'],
                entry_kind=entry_kind_of(row.get('reason')), entry_reason=row.get('reason') or '',
                qty=0, bought_qty=0, entry_notional=0., sale_notional=0., gross_pnl=0.,
                exit_reasons=[], known=True))
            cur['qty'] += qty; cur['bought_qty'] += qty; cur['entry_notional'] += qty*price
        elif row['side'] == 'SELL' and code in active:
            cur = active[code]
            cur['qty'] -= qty; cur['sale_notional'] += qty*price
            cur['exit_reasons'].append(row.get('reason') or 'UNKNOWN')
            if row.get('pnl') is None:
                cur['known'] = False
            else:
                cur['gross_pnl'] += float(row['pnl'])
            if cur['qty'] <= 0:
                if cur['qty'] == 0 and cur['known'] and cur['entry_kind'] in LEARNED_KINDS:
                    cur['close_date'] = row['trade_date']
                    cur['avg_entry_price'] = cur['entry_notional']/cur['bought_qty']
                    cur['estimated_cost'] = cur['sale_notional']*cost_pct/100
                    cur['estimated_net_pnl'] = cur['gross_pnl']-cur['estimated_cost']
                    match = re.search(r'기준가 ([\d,]+(?:\.\d+)?)', cur['entry_reason'])
                    target = float(match[1].replace(',','')) if match else None
                    cur['breakout_extension_pct'] = (cur['avg_entry_price']/target-1)*100 if target and cur['entry_kind']=='ENTRY' else None
                    closed.append(cur)
                del active[code]
    return closed


def summarize(trades):
    basis = sum(t['entry_notional'] for t in trades)
    net = sum(t['estimated_net_pnl'] for t in trades)
    return {'trades':len(trades), 'gross_pnl':round(sum(t['gross_pnl'] for t in trades),2),
            'estimated_cost':round(sum(t['estimated_cost'] for t in trades),2),
            'estimated_net_pnl':round(net,2), 'entry_notional':round(basis,2),
            'net_return_on_traded_notional_pct':round(net/basis*100,4) if basis else None,
            'net_winners':sum(t['estimated_net_pnl']>0 for t in trades)}


def review(rows, cost_pct=0.23):
    trades = episodes(rows,cost_pct)
    before = [t for t in trades if t['open_date'] < COHORT_START]
    after = [t for t in trades if t['open_date'] >= COHORT_START]
    technical = [t for t in before if t['entry_kind']=='ENTRY']
    guarded = [t for t in technical if t['breakout_extension_pct'] is not None and t['breakout_extension_pct']<=1+1e-9]
    return {'baseline_before_20261208':summarize(before), 'observed_after_20261208':summarize(after),
            'baseline_by_exit': {kind:summarize([t for t in before if kind == t['exit_reasons'][-1]])
                                 for kind in sorted({t['exit_reasons'][-1] for t in before})},
            'historical_fixed_fill_filter_replay': {
                'all_baseline':summarize(before), 'exclude_ai_momentum':summarize(technical),
                'exclude_ai_and_over_1pct_chase':summarize(guarded)},
            'completed_episodes':trades,
            'limitations':[
                'Replay selects recorded trades only; misses rejected opportunities and capital redeployment.',
                'Recorded exit price/quantity is held fixed; not an executable full-portfolio simulation.',
                'Traded-notional return is not account return or an independent statistical improvement estimate.',
                'Before/after periods have different markets and code versions; not causal A/B proof.',
                'Intraday price paths and contemporaneous bid/ask are missing: changed exits and limit-fill PnL cannot be reconstructed.',
                'Cost estimate excludes unknown additional live slippage; retain broker account returns separately.',
            ]}
