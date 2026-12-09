"""Read-only loss attribution and observational before/after comparison.

Historical filters hold recorded quantities/exits fixed: NOT a portfolio backtest.
No order API is imported or called here.
"""
import re
from collections import Counter
from trade_insights import (entry_kind_of, episode_entry_kind, execution_amounts,
                            finite_number, validate_cost_pct)

COHORT_START = '20261208'


def entry_provenance(reason):
    reason = reason or ''
    match = re.search(r' / source_commit ([0-9a-f]{40})(?= /|$)', reason)
    return (match.group(1) if match else 'unknown', ' / 뉴스선정 ' in reason)


def episodes(rows, cost_pct=0.23, *, exclusions=None):
    validate_cost_pct(cost_pct)
    active, closed = {}, []
    for row in rows:
        code = row['code']; qty, price, notional = execution_amounts(row)
        if row['side'] == 'BUY':
            cur = active.setdefault(code, dict(code=code, open_date=row['trade_date'],
                entry_kind=entry_kind_of(row.get('reason')), entry_reason=row.get('reason') or '',
                qty=0, bought_qty=0, entry_notional=0., sale_notional=0., gross_pnl=0.,
                exit_reasons=[], known=True, entry_provenance=[], entry_kinds=[], experimental_exit=False,
                external_exit=False))
            kind = entry_kind_of(row.get('reason'))
            if kind not in cur['entry_kinds']:
                cur['entry_kinds'].append(kind)
            provenance = entry_provenance(row.get('reason'))
            if provenance not in cur['entry_provenance']:
                cur['entry_provenance'].append(provenance)
            cur['qty'] += qty; cur['bought_qty'] += qty; cur['entry_notional'] += notional
            if not finite_number(cur['entry_notional']):
                raise ValueError('Invalid cumulative entry notional')
        elif row['side'] == 'SELL' and code in active:
            cur = active[code]
            cur['qty'] -= qty; cur['sale_notional'] += notional
            if not finite_number(cur['sale_notional']):
                raise ValueError('Invalid cumulative sale notional')
            cur['exit_reasons'].append(row.get('reason') or 'UNKNOWN')
            if entry_kind_of(row.get('reason')) == 'TEST_ORDER':
                cur['experimental_exit'] = True
            if entry_kind_of(row.get('reason')) == 'EXTERNAL':
                cur['external_exit'] = True
            if not finite_number(row.get('pnl')):
                cur['known'] = False
            else:
                cur['gross_pnl'] += float(row['pnl'])
                if not finite_number(cur['gross_pnl']):
                    cur['known'] = False
            if cur['qty'] <= 0:
                kind = episode_entry_kind(cur['entry_kinds'])
                rejected = ('unmatched_quantity' if cur['qty'] != 0 else
                            'unverified_or_experimental_entry' if kind is None else
                            'experimental_exit' if cur['experimental_exit'] else
                            'external_exit' if cur['external_exit'] else
                            'unknown_pnl' if not cur['known'] else None)
                if rejected is None:
                    cur['entry_kind'] = kind
                    cur['close_date'] = row['trade_date']
                    origins = cur['entry_provenance']
                    cur['source_commit'] = origins[0][0] if len(origins)==1 else 'mixed'
                    cur['news_cohort'] = ('news_marked' if origins[0][1] else 'without_news_marker') if len(origins)==1 and kind!='MIXED_STRATEGY' else 'mixed_entry_provenance'
                    cur['avg_entry_price'] = cur['entry_notional']/cur['bought_qty']
                    cur['estimated_cost'] = cur['sale_notional']*(cost_pct/100)
                    cur['estimated_net_pnl'] = cur['gross_pnl']-cur['estimated_cost']
                    if not all(finite_number(cur[field]) for field in ('estimated_cost', 'estimated_net_pnl')):
                        raise ValueError('Invalid estimated episode costs or net PnL')
                    match = re.search(r'기준가 ([\d,]+(?:\.\d+)?)', cur['entry_reason'])
                    target = float(match[1].replace(',','')) if match else None
                    cur['breakout_extension_pct'] = (cur['avg_entry_price']/target-1)*100 if target and cur['entry_kind']=='ENTRY' else None
                    closed.append(cur)
                elif exclusions is not None:
                    exclusions.append(rejected)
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



def performance_evidence(trades):
    """Closed-trade diagnostics only, not portfolio drawdown or proof of alpha."""
    net = [t['estimated_net_pnl'] for t in trades]
    gains = sum(max(0, p) for p in net)
    losses = -sum(min(0, p) for p in net)
    streak = longest = 0
    for p in net:
        streak = streak + 1 if p < 0 else 0
        longest = max(longest, streak)
    scenarios = []
    for bps in (0, 10, 30):
        # Additional execution cost on both entry and exit notionals.
        stressed = sum(t['estimated_net_pnl'] -
                       (t['entry_notional'] + t['sale_notional'])*bps/10000 for t in trades)
        scenarios.append({'extra_cost_bps_each_side':bps,
                          'estimated_net_pnl':round(stressed, 2) if trades else None})
    return {'closed_trades':len(trades),
            'win_rate_pct':round(sum(p>0 for p in net)/len(net)*100, 2) if net else None,
            'mean_net_pnl':round(sum(net)/len(net), 2) if net else None,
            'profit_factor':round(gains/losses, 4) if losses else None,
            'profit_factor_status':'measured' if losses else 'no_loss_denominator' if net else 'no_samples',
            'max_consecutive_losses':longest if net else None,
            'worst_closed_trade_net_pnl':round(min(net),2) if net else None,
            'cost_sensitivity':scenarios,
            'account_max_drawdown_pct':None,
            'out_of_sample_verified':False, 'live_profitability_verified':False,
            'limitations':['Estimated fees; extra-cost scenarios are diagnostics, not measured slippage.',
                          'Closed trades omit unrealized losses; account drawdown is not inferred.',
                          'Date-based cohorts may contain different source/policy versions.',
                          'No independent holdout, benchmark or market-regime validation is implied.']}


def review(rows, cost_pct=0.23):
    exclusions = []
    trades = episodes(rows,cost_pct,exclusions=exclusions)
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
            'excluded_closed_episodes':len(exclusions),
            'exclusion_reasons':dict(Counter(exclusions)),
            'performance_evidence':performance_evidence(after),
            'news_strategy_validation':{
                'news_marked':summarize([t for t in after if t['news_cohort']=='news_marked']),
                'without_news_marker':summarize([t for t in after if t['news_cohort']=='without_news_marker']),
                'mixed_entry_provenance':summarize([t for t in after if t['news_cohort']=='mixed_entry_provenance']),
                'by_source_commit':{commit:summarize([t for t in after if t['source_commit']==commit])
                                    for commit in sorted({t['source_commit'] for t in after})},
                'status':'controlled_comparison_incomplete', 'profitability_verified':False,
                'estimated_cost_pct_of_sale_value':cost_pct,
                'cost_basis':'assumed_round_trip_cost_applied_to_sale_value_not_broker_settlement',
                'excluded_closed_episodes':len(exclusions),
                'exclusion_reasons':dict(Counter(exclusions)),
                'blocking_evidence':['Order-level settled costs not verified',
                                     'No concurrent comparable baseline or out-of-sample market-regime coverage',
                                     'Missing full intraday price paths for rejected candidates'],
                'warning':'Observed groups, not causal A/B evidence; no marker does not prove news was absent'},
            'limitations':[
                'Replay selects recorded trades only; misses rejected opportunities and capital redeployment.',
                'Recorded exit price/quantity is held fixed; not an executable full-portfolio simulation.',
                'Traded-notional return is not account return or an independent statistical improvement estimate.',
                'Before/after periods have different markets and code versions; not causal A/B proof.',
                'Intraday price paths and contemporaneous bid/ask are missing: changed exits and limit-fill PnL cannot be reconstructed.',
                'Cost estimate excludes unknown additional live slippage; retain broker account returns separately.',
                'Malformed execution amounts invalidate analysis; unknown or non-finite realized PnL and external exits are excluded, not treated as zero.',
            ]}
