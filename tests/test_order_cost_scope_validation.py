"""Conflicting scope or invalid fills cannot become reconciled broker costs."""
from copy import deepcopy
import json

import pytest

from order_cost_audit import reconcile


SCOPE = 'synthetic-account'
DAY = '20261209'


def fill(**changes):
    return dict({'id': 1, 'trade_date': DAY, 'odno': 'synthetic-order', 'code': 'SYNTH',
                 'side': 'BUY', 'qty': 2, 'price': 100}, **changes)


def cost(**changes):
    return dict({'trade_date': DAY, 'odno': 'synthetic-order', 'code': 'SYNTH', 'side': 'BUY',
                 'filled_qty': 2, 'filled_amount': 200, 'commission': '1.20', 'tax': '0'}, **changes)


def evidence(**changes):
    return dict({'schema': 1, 'account_scope': SCOPE, 'currency': 'KRW', 'orders': [cost()]}, **changes)


def daily(**changes):
    return dict({'trade_date': DAY, 'reported_daily_total_cost_krw': '1.20',
                 'reported_daily_buy_amount_krw': '200', 'reported_daily_sell_amount_krw': '0'}, **changes)


def audit(rows=None, document=None, observations=None, account_scope=SCOPE):
    return reconcile([fill()] if rows is None else rows,
        evidence() if document is None else document, account_scope=account_scope,
        daily_observations=[daily()] if observations is None else observations)


def assert_unverified(result):
    assert not result['source_authenticity_verified']
    assert not result['live_readiness_passed']
    assert not result['daily_cross_check']['final_settlement_verified']


@pytest.mark.parametrize('scope', ['synthetic-other', None, '', ' synthetic-account',
                                  True, 1, ['synthetic-account'], {'private': 'sensitive-placeholder'}])
def test_conflicting_or_malformed_per_order_account_scope_is_not_ignored(scope):
    document = evidence(orders=[cost(account_scope=scope)])
    before = deepcopy(document)
    result = audit(document=document)
    assert result['status'] == 'incomplete'
    assert result['evidence_input_status'] == 'invalid'
    assert result['orders_with_matched_costs'] == 0
    assert not result['daily_cross_check']['all_observed_days_match']
    assert document == before
    assert 'sensitive-placeholder' not in json.dumps(result)
    assert_unverified(result)


@pytest.mark.parametrize('scope', [None, '', ' synthetic-account ', True, 123,
                                  ['synthetic-account'], {'invalid': True}])
def test_equal_but_invalid_document_and_expected_scopes_cannot_authorize_match(scope):
    result = audit(document=evidence(account_scope=scope), account_scope=scope)
    assert result['status'] == 'incomplete'
    assert result['orders_with_matched_costs'] == 0
    assert_unverified(result)


@pytest.mark.parametrize('changes,issue', [
    ({'currency': 'USD'}, 'execution_currency_mismatch'),
    ({'currency': None}, 'execution_currency_mismatch'),
    ({'account_scope': 'synthetic-other'}, 'execution_account_scope_missing_or_mismatch'),
    ({'account_scope': None}, 'execution_account_scope_missing_or_mismatch'),
])
def test_explicit_execution_scope_conflict_cannot_match_krw_costs(changes, issue):
    rows = [fill(**changes)]
    before = deepcopy(rows)
    result = audit(rows=rows)
    assert result['execution_input_status'] == 'invalid'
    assert result['invalid_execution_rows'] == 1
    assert result['orders_with_matched_costs'] == 0
    assert result['matched_imported_cost_total_krw'] is None
    assert issue in result['issues']
    assert rows == before
    assert_unverified(result)


def test_matching_explicit_scopes_preserve_exact_partial_fill_matching():
    rows = [fill(id=1, qty=1, currency='KRW', account_scope=SCOPE),
            fill(id=2, qty=1, currency='KRW', account_scope=SCOPE)]
    document = evidence(orders=[cost(currency='KRW', account_scope=SCOPE)])
    result = audit(rows=rows, document=document, observations=[daily(currency='KRW', account_scope=SCOPE)])
    assert result['status'] == 'matched_imported_records'
    assert result['orders_with_matched_costs'] == 1
    assert result['matched_imported_cost_total_krw'] == '1.20'
    assert result['invalid_execution_rows'] == 0
    assert result['daily_cross_check']['all_observed_days_match']
    assert_unverified(result)


@pytest.mark.parametrize('changes', [
    {'qty': 0}, {'qty': -1}, {'qty': True}, {'qty': '0.5'}, {'qty': None},
    {'price': 0}, {'price': -1}, {'price': float('nan')}, {'price': '1e1000000'},
    {'trade_date': '20260230'}, {'trade_date': 'sensitive-placeholder'},
    {'odno': 123}, {'code': ['SYNTH']}, {'side': 'UNKNOWN'},
    {'id': None}, {'id': True}, {'id': 0},
])
def test_invalid_extra_partial_fill_cannot_be_dropped_to_complete_remaining_costs(changes):
    result = audit(rows=[fill(), fill(**{'id': 2, **changes})])
    assert result['status'] == 'incomplete'
    assert result['execution_input_status'] == 'invalid'
    assert result['invalid_execution_rows'] == 1
    assert result['orders_with_matched_costs'] == 0
    assert 'invalid_execution_record' in result['issues']
    assert result['daily_cross_check']['days'][0]['status'] == 'incomplete_order_cost_coverage'
    assert 'sensitive-placeholder' not in json.dumps(result)
    assert_unverified(result)


def test_fractional_fills_summing_to_an_integer_are_not_domestic_integer_fills():
    result = audit(rows=[fill(id=1, qty='0.5'), fill(id=2, qty='1.5')])
    assert result['status'] == 'incomplete' and result['invalid_execution_rows'] == 2
    assert result['orders_with_matched_costs'] == 0
    assert result['matched_imported_cost_total_krw'] is None


def test_duplicate_execution_id_is_not_a_second_partial_fill():
    result = audit(rows=[fill(qty=1), fill(qty=1)])
    assert result['invalid_execution_rows'] == 1
    assert 'duplicate_execution_records' in result['issues']
    assert result['orders_with_matched_costs'] == 0
    assert not result['daily_cross_check']['all_observed_days_match']
    # Legacy rows without IDs can still represent legitimate distinct fills;
    # identical quantity/price alone is not proof of duplicate execution.
    row = fill(qty=1); row.pop('id')
    valid = audit(rows=[dict(row), dict(row)])
    assert valid['orders_with_matched_costs'] == 1
    assert valid['matched_imported_cost_total_krw'] == '1.20'


@pytest.mark.parametrize('changes,status', [
    ({'currency': 'USD'}, 'daily_currency_mismatch'),
    ({'currency': None}, 'daily_currency_mismatch'),
    ({'account_scope': 'synthetic-other'}, 'daily_account_scope_missing_or_mismatch'),
    ({'account_scope': None}, 'daily_account_scope_missing_or_mismatch'),
    ({'account_scope': {'private': 'sensitive-placeholder'}}, 'daily_account_scope_missing_or_mismatch'),
])
def test_equal_daily_amounts_from_conflicting_scope_do_not_cross_check(changes, status):
    result = audit(observations=[daily(**changes)])
    assert result['orders_with_matched_costs'] == 1  # the independent per-order import still matches structurally
    assert result['daily_cross_check']['days'][0]['status'] == status
    assert not result['daily_cross_check']['all_observed_days_match']
    assert 'sensitive-placeholder' not in json.dumps(result)
    assert_unverified(result)


@pytest.mark.parametrize('observations', [False, {'private': 'sensitive-placeholder'}, [None], ['invalid']])
def test_malformed_daily_observation_container_is_visible_not_a_crash(observations):
    result = audit(observations=observations)
    assert result['daily_cross_check']['days'][0]['status'] == 'invalid_daily_observation'
    assert not result['daily_cross_check']['all_observed_days_match']
    assert 'sensitive-placeholder' not in json.dumps(result)


def test_malformed_execution_records_do_not_erase_independent_audit_output():
    result = audit(rows=[fill(), None, 'sensitive-placeholder'])
    assert result['orders_with_fills'] == 1
    assert result['invalid_execution_rows'] == 2
    assert result['orders_with_matched_costs'] == 0
    assert result['status'] == 'incomplete'
    assert 'sensitive-placeholder' not in json.dumps(result)
    assert_unverified(result)
