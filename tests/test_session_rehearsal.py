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
        apply_cumulative_fill({'SYNTH':3},dict(code='SYNTH',side='SELL',qty=3),qty)
