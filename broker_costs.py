"""Preserve reported daily cost totals without inventing fee/tax allocations."""
from decimal import Decimal, InvalidOperation


def daily_costs(summary):
    values={}
    for field in ('thdt_tlex_amt','thdt_buy_amt','thdt_sll_amt'):
        raw=summary.get(field)
        if raw is None or str(raw).strip()=='':
            values[field]=None
            continue
        try:
            if isinstance(raw,bool): raise ValueError('boolean amount')
            value=Decimal(str(raw).replace(',','').strip())
            if not value.is_finite() or value<0: raise ValueError('invalid amount')
            values[field]=format(value,'f')
        except (InvalidOperation,ValueError):
            values[field]=None
    return {'source':'KIS inquire-balance output2','reported_daily_total_cost_krw':values['thdt_tlex_amt'],
            'reported_daily_buy_amount_krw':values['thdt_buy_amt'],
            'reported_daily_sell_amount_krw':values['thdt_sll_amt'],
            'status':'reported_aggregate' if values['thdt_tlex_amt'] is not None else 'unavailable',
            'fee_tax_split_verified':False,'per_order_cost_verified':False,
            'final_settlement_verified':False,
            'usage':'Cumulative daily aggregate; never sum snapshots or subtract again from broker equity PnL'}
