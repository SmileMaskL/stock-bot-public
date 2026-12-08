"""Cost evidence cannot resolve contradictory identities or fabricate provenance."""
from copy import deepcopy
from decimal import localcontext
import json

import pytest

from order_cost_audit import parse_evidence, reconcile


def execution(**changes):
    return dict({'trade_date':'20261208','odno':'synthetic-order','code':'SYNTH',
                 'side':'BUY','qty':2,'price':100}, **changes)


def cost(**changes):
    return dict({'trade_date':'20261208','odno':'synthetic-order','code':'SYNTH',
                 'side':'BUY','filled_qty':2,'filled_amount':200,
                 'commission':'1.20','tax':'0'}, **changes)


def audit(executions, records):
    return reconcile(executions, {'account_scope':'synthetic-account','orders':records},
                     account_scope='synthetic-account')


@pytest.mark.parametrize('conflict',[{'side':'SELL'},{'code':'DIFFERENT'}])
def test_same_dated_number_with_conflicting_identity_is_not_two_matched_orders(conflict):
    rows=[execution(),execution(**conflict)]
    records=[cost(),cost(**conflict)]
    before=deepcopy((rows,records))
    result=audit(rows,records)
    assert result['status']=='incomplete'
    assert result['ambiguous_order_identities']==1
    assert result['orders_with_matched_costs']==0
    assert result['matched_imported_cost_total_krw'] is None
    assert 'ambiguous_order_identity_requires_broker_context' in result['issues']
    assert (rows,records)==before
    assert not result['source_authenticity_verified']
    assert not result['live_readiness_passed']


def test_conflicting_extra_cost_record_cannot_leave_original_identity_matched():
    result=audit([execution()],[cost(),cost(code='OTHER')])
    assert result['orders_with_matched_costs']==0
    assert result['ambiguous_order_identities']==1


def test_ambiguity_does_not_discard_independent_unambiguous_cost():
    result=audit([execution(),execution(side='SELL'),execution(odno='independent')],
                 [cost(),cost(side='SELL'),cost(odno='independent',commission='2.50')])
    assert result['orders_with_matched_costs']==1
    assert result['orders_missing_costs']==2
    assert result['matched_imported_cost_total_krw']=='2.50'
    assert result['status']=='incomplete'


def test_order_number_reuse_on_another_date_is_separate_and_valid():
    result=audit([execution(),execution(trade_date='20261209',side='SELL')],
                 [cost(),cost(trade_date='20261209',side='SELL')])
    assert result['status']=='matched_imported_records'
    assert result['orders_with_matched_costs']==2
    assert result['ambiguous_order_identities']==0


def test_partial_fills_and_exact_duplicate_cost_records_still_have_distinct_rules():
    result=audit([execution(qty=1),execution(qty=1)],[cost()])
    assert result['orders_with_matched_costs']==1
    duplicate=audit([execution()],[cost(),cost()])
    assert duplicate['orders_with_matched_costs']==0
    assert 'duplicate_cost_records' in duplicate['issues']


@pytest.mark.parametrize('field',['commission','tax','filled_amount'])
@pytest.mark.parametrize('value',['1e1000000','1e-1000000','-1','NaN',None,True])
def test_malformed_or_extreme_cost_inputs_remain_unknown_without_crash(field,value):
    result=audit([execution()],[cost(**{field:value})])
    assert result['evidence_input_status']=='invalid'
    assert result['orders_with_matched_costs']==0
    assert result['status']=='incomplete'
    assert not result['source_authenticity_verified']


def test_decimal_costs_remain_exact_even_under_low_caller_precision():
    commission='0.123456789012345678901234567890123456789'
    tax='0.000000000000000000000000000000000000001'
    with localcontext() as context:
        context.prec=5
        context.Emax=1
        context.Emin=-1
        result=audit([execution()],[cost(commission=commission,tax=tax)])
        assert (context.prec,context.Emax,context.Emin)==(5,1,-1)
    assert result['matched_imported_cost_total_krw']=='0.123456789012345678901234567890123456790'


def test_untrusted_provenance_flags_and_daily_matching_cannot_self_certify_costs():
    evidence={'schema':1,'account_scope':'synthetic-account','source_authenticity_verified':True,
              'final_settlement_verified':True,'orders':[cost(commission='0',tax='0')]}
    parsed=parse_evidence(json.dumps(evidence).encode())
    result=reconcile([execution()],parsed,account_scope='synthetic-account',daily_observations=[
        {'trade_date':'20261208','reported_daily_total_cost_krw':'0',
         'reported_daily_buy_amount_krw':'200','reported_daily_sell_amount_krw':'0'}])
    assert result['orders_with_matched_costs']==1
    assert result['daily_cross_check']['all_observed_days_match']
    assert not result['source_authenticity_verified']
    assert not result['daily_cross_check']['final_settlement_verified']
    assert not result['live_readiness_passed']
