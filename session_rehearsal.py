"""Offline session-transition rehearsal. No broker, secrets or production DB.
Consumes the session policy and synthetic broker observations; never sends orders.
"""
from datetime import datetime
import math
from domestic_session_policy import LIVE, PAPER, session_plan

SESSION_NAMES = frozenset(session.name for session in PAPER + LIVE)


def _valid_holdings(holdings):
    """Restored exposure must never be inferred from coercible quantities."""
    return isinstance(holdings, dict) and all(
        isinstance(code, str) and bool(code) and code == code.strip()
        and type(qty) is int and qty >= 0
        for code, qty in holdings.items()
    )


def _valid_pending(pending):
    """Only an explicit order list proves empty or routable restored orders."""
    if not isinstance(pending, (list, tuple)):
        return False
    identities = set()
    for order in pending:
        if not isinstance(order, dict):
            return False
        order_id = order.get('order_id')
        valid_id = (type(order_id) is int and order_id > 0) or (
            isinstance(order_id, str) and bool(order_id) and order_id == order_id.strip())
        if not valid_id or order.get('venue') not in ('KRX', 'NXT', 'SOR'):
            return False
        # JSON/import paths may restore the same identifier as 1 or "1".
        # Keep the original value in intents, but reject ambiguous aliases.
        identity = str(order_id)
        if identity in identities:
            return False
        identities.add(identity)
    return True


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
    if not _valid_pending(pending):
        # None/False/{} are unknown snapshots, not proof of an empty order
        # queue. A malformed original venue must not produce a cancel intent.
        result['blockers'].append('restored_pending_orders_invalid')
        return result
    selected = [s for s in plan['current_candidates'] if s['name']==session_name and s['venue']==venue]
    if len(selected)!=1:
        result['blockers'].append('session_not_active')
        return result
    session = selected[0]
    result['blockers'].extend(session['blocking_reasons'])
    if reconciled is not True:
        result['blockers'].append('broker_reconciliation_required')
    if previous_session is not None and (
            not isinstance(previous_session, str) or previous_session not in SESSION_NAMES):
        result['blockers'].append('restored_session_invalid')
    if pending:
        result['blockers'].append('pending_orders_require_reconciliation')
        # Cancel remains on the ORIGINAL venue; cancel acknowledgment is not a fill.
        if previous_session != session_name or session['phase']=='flatten':
            result['actions'] = [{'kind':'cancel_intent','order_id':o['order_id'],
                                  'venue':o['venue']} for o in pending]
        return result
    if result['blockers']:
        return result
    age = ((now-quote_at).total_seconds()
           if isinstance(quote_at, datetime) and quote_at.tzinfo is not None else None)
    valid = (isinstance(quote_code, str) and bool(quote_code)
             and not any(char.isspace() for char in quote_code)
             and age is not None and 0 <= age <= 5 and
             all(isinstance(v,(int,float)) and not isinstance(v,bool) and math.isfinite(v) and v>0
                 for v in (bid,ask)) and bid<=ask)
    if not valid:
        result['blockers'].append('quote_invalid_or_stale')
        return result
    # An absent previous session is legal for a flat first start, but cannot
    # establish that restored exposure belongs to the current session.
    if previous_session != session_name and any(holdings.values()):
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
    # A missing replay checkpoint is unknown, not proof of zero prior fills.
    # Defaulting it to zero can apply the same cumulative fill a second time.
    last = order.get('filled_qty')
    values = [last,order.get('qty'),*holdings.values()]
    if any(isinstance(v,bool) or not isinstance(v,int) or v<0 for v in values) or order['qty']==0:
        raise ValueError('Invalid persisted quantity')
    if isinstance(cumulative_qty,bool) or not isinstance(cumulative_qty,int):
        raise ValueError('Invalid cumulative quantity')
    if not 0 <= last <= cumulative_qty <= order['qty']:
        raise ValueError('Non-monotonic or excessive fill')
    delta = cumulative_qty-last
    sign = 1 if order.get('side')=='BUY' else -1 if order.get('side')=='SELL' else None
    if sign is None:
        raise ValueError('Invalid side')
    result = dict(holdings)
    qty = result.get(order['code'],0)+sign*delta
    if qty < 0:
        raise ValueError('Fill exceeds verified holding')
    result[order['code']] = qty
    return result, {**order,'filled_qty':cumulative_qty}
