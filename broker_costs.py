"""Preserve reported daily cost totals without inventing fee/tax allocations."""
from decimal import Decimal, InvalidOperation
import re


# Technical parsing/output limits, not broker rates or estimated costs. Match
# the order evidence amount budget without coupling the API adapter to audits.
MAX_AMOUNT_DIGITS=128
MAX_AMOUNT_INPUT_CHARS=MAX_AMOUNT_DIGITS*4
PLAIN_AMOUNT=re.compile(r'[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?')
GROUPED_AMOUNT=re.compile(r'[+-]?[0-9]{1,3}(?:,[0-9]{3})+(?:\.[0-9]*)?(?:[eE][+-]?[0-9]+)?')


def _reported_amount(raw):
    """Keep valid decimals exact; malformed/missing amounts remain unknown."""
    if raw is None or isinstance(raw,bool) or not isinstance(raw,(str,int,float,Decimal)):
        return None
    try:
        text=str(raw)
        if len(text)>MAX_AMOUNT_INPUT_CHARS:
            return None
        text=text.strip()
        pattern=GROUPED_AMOUNT if ',' in text else PLAIN_AMOUNT
        if pattern.fullmatch(text) is None:
            return None
        value=Decimal(text.replace(',',''))
        if not value.is_finite() or value<0:
            return None
        digits=max(value.adjusted()+1,1)+max(-value.as_tuple().exponent,0)
        if digits>MAX_AMOUNT_DIGITS:
            return None
        return format(value,'f')
    except (InvalidOperation,ValueError,TypeError,OverflowError):
        return None


def daily_costs(summary):
    values={}
    for field in ('thdt_tlex_amt','thdt_buy_amt','thdt_sll_amt'):
        values[field]=_reported_amount(summary.get(field))
    return {'source':'KIS inquire-balance output2','reported_daily_total_cost_krw':values['thdt_tlex_amt'],
            'reported_daily_buy_amount_krw':values['thdt_buy_amt'],
            'reported_daily_sell_amount_krw':values['thdt_sll_amt'],
            'status':'reported_aggregate' if values['thdt_tlex_amt'] is not None else 'unavailable',
            'fee_tax_split_verified':False,'per_order_cost_verified':False,
            'final_settlement_verified':False,
            'usage':'Cumulative daily aggregate; never sum snapshots or subtract again from broker equity PnL'}
