from order_cost_audit import reconcile
import pytest


def fill(qty=1):
    return dict(trade_date='20260102',odno='synthetic',code='SYNTH',side='BUY',qty=qty,price=100)


def evidence(**changes):
    row=dict(trade_date='20260102',odno='synthetic',code='SYNTH',side='BUY',filled_qty=2,
             filled_amount=200,commission='1.20',tax='0')
    row.update(changes)
    return {'account_scope':'synthetic-account','orders':[row]}


def test_partial_fills_match_one_cost_record_without_repeated_charges():
    r=reconcile([fill(),fill()],evidence(),account_scope='synthetic-account')
    assert r['orders_with_matched_costs']==1
    assert r['matched_imported_cost_total_krw']=='1.20'
    assert not r['source_authenticity_verified'] and not r['live_readiness_passed']


@pytest.mark.parametrize('changes',[{'filled_qty':1},{'filled_amount':201},{'tax':None},
                                   {'commission':'NaN'},{'side':'SELL'},{'trade_date':'20260103'}])
def test_mismatched_or_missing_cost_evidence_not_accepted(changes):
    r=reconcile([fill(2)],evidence(**changes),account_scope='synthetic-account')
    assert r['status']=='incomplete' and r['orders_with_matched_costs']==0


def test_scope_duplicates_and_absence_are_not_estimated_into_matches():
    e=evidence();e['orders']*=2
    assert reconcile([fill(2)],e,account_scope='synthetic-account')['status']=='incomplete'
    assert reconcile([fill(2)],evidence(),account_scope='another-account')['status']=='incomplete'
    r=reconcile([fill(2)])
    assert r['orders_missing_costs']==1 and r['matched_imported_cost_total_krw'] is None


def test_unidentified_fill_prevents_complete_reconciliation():
    missing=fill();missing['odno']=''
    r=reconcile([fill(2),missing],evidence(),account_scope='synthetic-account')
    assert r['unidentified_execution_rows']==1 and r['status']=='incomplete'
