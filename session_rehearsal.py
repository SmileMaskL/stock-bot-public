"""Offline session-transition rehearsal. No broker, secrets or production DB.
Consumes the session policy and synthetic broker observations; never sends orders.
"""
from datetime import datetime
import math
from domestic_session_policy import session_plan


def _valid_holdings(holdings):
    """Restored exposure must never be inferred from coercible quantities."""
    return isinstance(holdings, dict) and all(
        isinstance(code, str) and bool(code) and code == code.strip()
        and type(qty) is int and qty >= 0
        for code, qty in holdings.items()
    )


def evaluate(now, *, session_name, venue, trading_day, verified_sessions,
             eligible_venues, quote_code, quote_at, bid, ask, holdings, pending, reconciled,
             previous_session=None):
    plan = session_plan('real', now, trading_day=trading_day,
                        verified_sessions=verified_sessions, eligible_venues=eligible_venues)
    result = {'order_submission_enabled':False, 'actions':[], 'blockers':[],
              'retained_holdings':dict(holdings) if isinstance(holdings, dict) else None,
              'rehearsal_only':True}
    if not _valid_holdings(holdings):
        # A malformed restart snapshot is not evidence that the account is
        # flat, nor may its quantities be turned into synthetic exit intents.
        result['blockers'].append('restored_holdings_invalid')
        return result
    selected = [s for s in plan['current_candidates'] if s['name']==session_name and s['venue']==venue]
    if len(selected)!=1:
        result['blockers'].append('session_not_active')
        return result
    session = selected[0]
    result['blockers'].extend(session['blocking_reasons'])
    if reconciled is not True:
        result['blockers'].append('broker_reconciliation_required')
    if pending:
        result['blockers'].append('pending_orders_require_reconciliation')
        # Cancel remains on the ORIGINAL venue; cancel acknowledgment is not a fill.
        if previous_session != session_name or session['phase']=='flatten':
            result['actions'] = [{'kind':'cancel_intent','order_id':o['order_id'],
                                  'venue':o['venue']} for o in pending]
        return result
    if result['blockers']:
        return result
    age = (now-quote_at).total_seconds() if quote_at and quote_at.tzinfo else None
    valid = (age is not None and 0 <= age <= 5 and
             all(isinstance(v,(int,float)) and not isinstance(v,bool) and math.isfinite(v) and v>0
                 for v in (bid,ask)) and bid<=ask)
    if not valid:
        result['blockers'].append('quote_invalid_or_stale')
        return result
    if previous_session and previous_session != session_name and any(holdings.values()):
        result['blockers'].append('carry_exposure_requires_review')
    if session['phase']=='flatten' and any(code != quote_code and qty>0 for code,qty in holdings.items()):
        result['blockers'].append('per_instrument_quote_required')
        return result
    if session['phase']=='flatten':
        result['actions'] = [{'kind':'limit_exit_intent','code':code,'qty':qty,'venue':venue,
                              'reference_bid':bid} for code,qty in holdings.items() if qty>0]
        result['blockers'].append('exit_fill_not_verified') if result['actions'] else None
    elif session['phase']=='entry_window' and not result['blockers']:
        result['actions'] = [{'kind':'entry_evaluation_only','venue':venue}]
    return result


def apply_cumulative_fill(holdings, order, cumulative_qty):
    """Idempotent synthetic cumulative-fill application, including replay/restart."""
    if not _valid_holdings(holdings):
        raise ValueError('Invalid persisted holdings')
    if (not isinstance(order, dict) or not isinstance(order.get('code'), str)
            or not order['code'] or order['code'] != order['code'].strip()):
        raise ValueError('Invalid persisted order identity')
    last = order.get('filled_qty',0)
    values = [last,order['qty'],*holdings.values()]
    if any(isinstance(v,bool) or not isinstance(v,int) or v<0 for v in values) or order['qty']==0:
        raise ValueError('Invalid persisted quantity')
    if isinstance(cumulative_qty,bool) or not isinstance(cumulative_qty,int):
        raise ValueError('Invalid cumulative quantity')
    if not 0 <= last <= cumulative_qty <= order['qty']:
        raise ValueError('Non-monotonic or excessive fill')
    delta = cumulative_qty-last
    sign = 1 if order['side']=='BUY' else -1 if order['side']=='SELL' else None
    if sign is None:
        raise ValueError('Invalid side')
    result = dict(holdings)
    qty = result.get(order['code'],0)+sign*delta
    if qty < 0:
        raise ValueError('Fill exceeds verified holding')
    result[order['code']] = qty
    return result, {**order,'filled_qty':cumulative_qty}
