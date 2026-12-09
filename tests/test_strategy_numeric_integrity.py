"""Synthetic corrupt ledger observations must not become performance evidence."""
from copy import deepcopy

import pytest

from strategy_review import review
from trade_insights import build_round_trips


def news_pair(day='20261209'):
    return [
        dict(code='SYNTH', side='BUY', qty=1, price=100, trade_date=day,
             reason='ENTRY / source_commit ' + 'a' * 40 + ' / 뉴스선정 synthetic'),
        dict(code='SYNTH', side='SELL', qty=1, price=110, trade_date=day,
             reason='EOD_CLOSE', pnl=10),
    ]


@pytest.mark.parametrize('quantity', [True, 1.9, '1', 0, -1, None])
def test_corrupt_quantity_is_not_coerced_or_skipped_by_either_analysis(quantity):
    for side_index in (0, 1):
        rows = news_pair()
        rows[side_index]['qty'] = quantity
        for analyze in (review, build_round_trips):
            before = deepcopy(rows)
            with pytest.raises(ValueError, match='Invalid execution quantity'):
                analyze(rows)
            assert rows == before


@pytest.mark.parametrize('price', [float('nan'), float('inf'), 0, -1, True, '100', None])
def test_corrupt_partial_fill_price_cannot_be_skipped_to_make_clean_round_trip(price):
    rows = news_pair()
    # Silently ignoring this row would leave an apparently clean 1-buy/1-sell
    # episode, despite the actual entry quantity being unreconstructable.
    rows.insert(1, dict(rows[0], price=price))
    for analyze in (review, build_round_trips):
        with pytest.raises(ValueError, match='Invalid execution price'):
            analyze(rows)


@pytest.mark.parametrize('cost', [-1, float('nan'), float('inf'), True, '0.23', None])
def test_invalid_cost_is_never_replaced_by_a_rebate_or_zero(cost):
    for rows in ([], news_pair()):
        for analyze in (review, build_round_trips):
            with pytest.raises(ValueError, match='Invalid estimated cost assumption'):
                analyze(rows, cost_pct=cost)


@pytest.mark.parametrize('pnl', [None, float('nan'), float('inf'), float('-inf'), True, '10'])
def test_unknown_or_nonfinite_partial_pnl_excludes_whole_episode_not_next_clean_trade(pnl):
    rows = news_pair()
    rows[0]['qty'] = 2
    rows.insert(1, dict(rows[1], pnl=pnl))
    rows += news_pair('20261210')
    report = review(rows, cost_pct=0.23)
    assert report['exclusion_reasons'] == {'unknown_pnl': 1}
    assert report['news_strategy_validation']['news_marked']['trades'] == 1
    assert report['completed_episodes'][0]['open_date'] == '20261210'
    assert report['performance_evidence']['closed_trades'] == 1
    assert report['performance_evidence']['live_profitability_verified'] is False
    trips = build_round_trips(rows, cost_pct=0.23)
    assert len(trips) == 1 and trips[0].open_date == '20261210'


@pytest.mark.parametrize('external_first', [False, True])
def test_external_partial_exit_has_no_news_or_learning_credit(external_first):
    rows = news_pair()
    rows[0]['qty'] = 2
    rows.insert(1 if external_first else 2, dict(rows[1], reason='EXTERNAL synced'))
    rows += news_pair('20261210')
    before = deepcopy(rows)
    report = review(rows, cost_pct=0.23)
    assert report['exclusion_reasons'] == {'external_exit': 1}
    assert report['excluded_closed_episodes'] == 1
    assert report['news_strategy_validation']['news_marked']['trades'] == 1
    assert report['completed_episodes'][0]['open_date'] == '20261210'
    assert report['news_strategy_validation']['profitability_verified'] is False
    trips = build_round_trips(rows, cost_pct=0.23)
    assert len(trips) == 1 and trips[0].open_date == '20261210'
    assert rows == before


def test_real_zero_pnl_and_declared_zero_cost_are_numbers_not_missing_evidence():
    rows = news_pair()
    rows[-1].update(price=100, pnl=0)
    report = review(rows, cost_pct=0)
    assert report['observed_after_20261208']['trades'] == 1
    assert report['observed_after_20261208']['estimated_net_pnl'] == 0
    assert report['news_strategy_validation']['estimated_cost_pct_of_sale_value'] == 0
    assert report['news_strategy_validation']['cost_basis'].startswith('assumed_')
    assert report['news_strategy_validation']['profitability_verified'] is False
    assert build_round_trips(rows, cost_pct=0)[0].pnl == 0


def test_execution_notional_overflow_is_not_valid_performance_input():
    rows = news_pair()
    rows[0].update(qty=10**400, price=100.0)
    for analyze in (review, build_round_trips):
        with pytest.raises(ValueError, match='Invalid execution notional'):
            analyze(rows)
