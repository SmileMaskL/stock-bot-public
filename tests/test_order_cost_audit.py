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


def daily(**changes):
    from broker_costs import daily_costs
    row=daily_costs(dict(thdt_tlex_amt='1.20',thdt_buy_amt='200',thdt_sll_amt='0'))
    row['trade_date']='20260102'
    row.update(changes)
    return row


def check_daily(observations, supplied=None):
    return reconcile([fill(2)],supplied or evidence(),account_scope='synthetic-account',
                     daily_observations=observations)['daily_cross_check']


def test_daily_match_remains_provisional_not_settlement_proof():
    r=check_daily([daily()])
    assert r['all_observed_days_match']
    assert not r['final_settlement_verified']
    assert r['days'][0]['cost_difference_krw']=='0.00'


@pytest.mark.parametrize('changes,status',[
    ({'reported_daily_total_cost_krw':'1.21'},'daily_cost_mismatch'),
    ({'reported_daily_buy_amount_krw':'201'},'daily_notional_mismatch'),
    ({'reported_daily_sell_amount_krw':'50'},'daily_notional_mismatch'),
    ({'reported_daily_total_cost_krw':None},'invalid_daily_observation'),
    ({'reported_daily_total_cost_krw':'NaN'},'invalid_daily_observation'),
])
def test_daily_cost_and_turnover_mismatches_cannot_pass(changes,status):
    r=check_daily([daily(**changes)])
    assert not r['all_observed_days_match']
    assert r['days'][0]['status']==status


def test_daily_duplicates_are_not_summed_or_arbitrarily_selected():
    r=check_daily([daily(),daily()])
    assert r['days'][0]['status']=='ambiguous_daily_observations'
    assert not r['all_observed_days_match']


def test_missing_day_and_incomplete_order_costs_cannot_pass():
    assert check_daily([])['days'][0]['status']=='missing_daily_observation'
    r=check_daily([daily()],evidence(tax=None))
    assert r['days'][0]['status']=='incomplete_order_cost_coverage'
    assert not r['all_observed_days_match']


def test_zero_actual_cost_is_valid_but_missing_cost_is_not_zero():
    r=check_daily([daily(reported_daily_total_cost_krw='0')],evidence(commission='0',tax='0'))
    assert r['all_observed_days_match']
    assert not reconcile([],daily_observations=[])['daily_cross_check']['all_observed_days_match']
