from datetime import datetime, timedelta
import json
import pytest
from session_rehearsal import evaluate, apply_cumulative_fill
from market_sessions import KST


def scenario(**overrides):
    now=datetime(2026,12,8,19,51,tzinfo=KST)
    args=dict(session_name='nxt_after',venue='NXT',trading_day=True,
              verified_sessions=('nxt_after',),eligible_venues=('NXT',),quote_code='SYNTH',
              quote_at=now,bid=100,ask=101,holdings={'SYNTH':3},pending=[],reconciled=True,
              previous_session='nxt_after')
    args.update(overrides)
    return evaluate(now,**args)


def test_unfilled_exit_keeps_exposure_and_never_submits():
    r=scenario()
    assert r['actions'][0]['kind']=='limit_exit_intent'
    assert r['retained_holdings']=={'SYNTH':3}
    assert 'exit_fill_not_verified' in r['blockers']
    assert not r['order_submission_enabled']


def test_transition_cancel_keeps_original_venue_and_blocks_entry():
    r=scenario(previous_session='krx_regular',pending=[{'order_id':'fake','venue':'KRX'}])
    assert r['actions']==[{'kind':'cancel_intent','order_id':'fake','venue':'KRX'}]
    assert r['retained_holdings']['SYNTH']==3
    assert 'pending_orders_require_reconciliation' in r['blockers']


@pytest.mark.parametrize('overrides',[
    {'trading_day':None},{'verified_sessions':()},{'eligible_venues':()},
    {'reconciled':False},{'bid':float('nan')},{'ask':99},{'bid':True},
    {'quote_at':datetime(2026,12,8,19,50,tzinfo=KST)},
    {'quote_at':datetime(2026,12,8,19,52,tzinfo=KST)},
    {'holdings':{'OTHER':2}}, {'session_name':'nxt_pre'},
])
def test_missing_capability_or_bad_quote_never_produces_order_intent(overrides):
    r=scenario(**overrides)
    assert r['blockers'] and not r['actions']
    assert not r['order_submission_enabled']


def test_restart_partial_fill_replay_is_idempotent():
    order=dict(code='SYNTH',side='SELL',qty=3,filled_qty=0)
    held,order=apply_cumulative_fill({'SYNTH':3},order,1)
    held,order=json.loads(json.dumps([held,order]))
    held,order=apply_cumulative_fill(held,order,1)
    assert held['SYNTH']==2
    held,order=apply_cumulative_fill(held,order,3)
    assert held['SYNTH']==0


@pytest.mark.parametrize('qty',[-1,4,True,1.5])
def test_invalid_fill_cannot_erase_exposure(qty):
    with pytest.raises(ValueError):
        apply_cumulative_fill({'SYNTH':3},dict(code='SYNTH',side='SELL',qty=3,filled_qty=0),qty)


@pytest.mark.parametrize('missing', ['filled_qty', 'qty', 'side'])
def test_incomplete_restored_order_is_not_treated_as_an_unfilled_new_order(missing):
    order = dict(code='SYNTH', side='SELL', qty=3, filled_qty=1)
    del order[missing]
    holdings = {'SYNTH': 2}
    original_order = dict(order)
    with pytest.raises(ValueError):
        apply_cumulative_fill(holdings, order, 1)
    assert holdings == {'SYNTH': 2} and order == original_order


@pytest.mark.parametrize('pending', [None, False, 0, {}, ''])
def test_unknown_pending_snapshot_cannot_authorize_flat_restart_entry(pending):
    now = datetime(2026, 12, 8, 16, 1, tzinfo=KST)
    result = evaluate(
        now, session_name='nxt_after', venue='NXT', trading_day=True,
        verified_sessions=('nxt_after',), eligible_venues=('NXT',),
        quote_code='SYNTH', quote_at=now, bid=100, ask=101,
        holdings={'SYNTH': 0}, pending=pending, reconciled=True,
        previous_session='krx_regular',
    )
    assert result['blockers'] == ['restored_pending_orders_invalid']
    assert result['actions'] == []
    assert result['retained_holdings'] == {'SYNTH': 0}
    assert result['order_submission_enabled'] is False


@pytest.mark.parametrize('pending', [
    [None],
    [{'order_id': 'original'}],
    [{'order_id': True, 'venue': 'KRX'}],
    [{'order_id': ' original', 'venue': 'KRX'}],
    [{'order_id': 'original', 'venue': 'not_KRX'}],
    [{'order_id': 'original', 'venue': 'KRX'}, {'order_id': 'original', 'venue': 'NXT'}],
    [{'order_id': 1, 'venue': 'KRX'}, {'order_id': '1', 'venue': 'NXT'}],
])
def test_malformed_original_order_cannot_generate_transition_cancel_or_erase_exposure(pending):
    result = scenario(previous_session='krx_regular', pending=pending)
    assert result['blockers'] == ['restored_pending_orders_invalid']
    assert result['actions'] == []
    assert result['retained_holdings'] == {'SYNTH': 3}
    assert result['order_submission_enabled'] is False


def test_distinct_restored_orders_keep_each_original_cancellation_route():
    pending = json.loads(json.dumps([
        {'order_id': 'original-krx', 'venue': 'KRX'},
        {'order_id': 'original-nxt', 'venue': 'NXT'},
        {'order_id': 3, 'venue': 'SOR'},
    ]))
    result = scenario(previous_session='krx_regular', pending=pending)
    assert result['actions'] == [dict(kind='cancel_intent', **order) for order in pending]
    assert result['retained_holdings'] == {'SYNTH': 3}
    assert result['order_submission_enabled'] is False


def test_negative_capability_mapping_blocks_rehearsal_exit_intent():
    result = scenario(verified_sessions={'nxt_after': False}, eligible_venues={'NXT': False})
    assert result['actions'] == []
    assert result['blockers']
    assert result['retained_holdings'] == {'SYNTH': 3}


@pytest.mark.parametrize('quote_at', [
    '2026-12-08T19:51:00+09:00', True, 123, {}, ['2026-12-08'],
    datetime(2026, 12, 8, 19, 51),
])
def test_malformed_restored_quote_time_blocks_without_crashing_or_exit_intent(quote_at):
    result = scenario(quote_at=quote_at)
    assert result['blockers'] == ['quote_invalid_or_stale']
    assert result['actions'] == []
    assert result['retained_holdings'] == {'SYNTH': 3}
    assert result['order_submission_enabled'] is False


def entry_scenario(**overrides):
    now = datetime(2026, 12, 8, 16, 1, tzinfo=KST)
    args = dict(session_name='nxt_after', venue='NXT', trading_day=True,
                verified_sessions=('nxt_after',), eligible_venues=('NXT',),
                quote_code='SYNTH', quote_at=now, bid=100, ask=101,
                holdings={'SYNTH': 3}, pending=[], reconciled=True,
                previous_session='nxt_after')
    args.update(overrides)
    return evaluate(now, **args)


def test_missing_previous_session_cannot_clear_restored_exposure_for_entry():
    result = entry_scenario(previous_session=None)
    assert result['blockers'] == ['carry_exposure_requires_review']
    assert result['actions'] == []
    assert result['retained_holdings'] == {'SYNTH': 3}
    assert result['order_submission_enabled'] is False
    assert result['rehearsal_only'] is True


def test_missing_previous_session_allows_flat_initial_rehearsal_without_authorizing_orders():
    result = entry_scenario(previous_session=None, holdings={})
    assert result['blockers'] == []
    assert result['actions'] == [{'kind': 'entry_evaluation_only', 'venue': 'NXT'}]
    assert result['order_submission_enabled'] is False


@pytest.mark.parametrize('previous_session', [False, 0, '', ' nxt_after', 'nxt_after ',
                                            'unknown', [], {}])
def test_malformed_previous_session_is_not_assumed_current_or_flat(previous_session):
    for holdings in ({}, {'SYNTH': 3}):
        result = entry_scenario(previous_session=previous_session, holdings=holdings)
        assert result['blockers'] == ['restored_session_invalid']
        assert result['actions'] == []
        assert result['retained_holdings'] == holdings
        assert result['order_submission_enabled'] is False


def test_missing_session_provenance_preserves_exit_intent_but_never_claims_review_complete():
    result = scenario(previous_session=None)
    assert result['actions'] == [dict(kind='limit_exit_intent', code='SYNTH', qty=3,
                                      venue='NXT', reference_bid=100)]
    assert result['blockers'] == ['carry_exposure_requires_review', 'exit_fill_not_verified']
    assert result['retained_holdings'] == {'SYNTH': 3}
    assert result['order_submission_enabled'] is False


@pytest.mark.parametrize('quote_code', [None, False, 0, '', ' SYNTH', 'SYNTH ', 'SY NTH',
                                       'SYNTH\n', {}, []])
def test_unidentified_quote_cannot_pass_flat_entry_checks(quote_code):
    result = entry_scenario(quote_code=quote_code, holdings={})
    assert result['blockers'] == ['quote_invalid_or_stale']
    assert result['actions'] == []
    assert result['retained_holdings'] == {}
    assert result['order_submission_enabled'] is False


@pytest.mark.parametrize('code', ['SYNTH', 'BRK.B', 'BRK-B'])
def test_quote_identity_accepts_symbol_punctuation_and_exact_freshness_boundary(code):
    stamp = datetime(2026, 12, 8, 16, 1, tzinfo=KST) - timedelta(seconds=5)
    result = entry_scenario(quote_code=code, quote_at=stamp, holdings={}, previous_session=None)
    assert result['blockers'] == []
    assert result['actions'] == [{'kind': 'entry_evaluation_only', 'venue': 'NXT'}]
    assert result['order_submission_enabled'] is False
