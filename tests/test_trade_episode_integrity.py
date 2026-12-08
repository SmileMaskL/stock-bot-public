"""Synthetic provenance cases shared by readiness and learning statistics."""
import pytest

from trade_insights import LearnStats, build_round_trips, episode_entry_kind


def execution(side, *, qty=1, reason='ENTRY', pnl=None, date='20261208'):
    return dict(code='SYNTH', side=side, qty=qty, price=100,
                reason=reason, pnl=pnl, trade_date=date)


@pytest.mark.parametrize('extra_kind', ['TEST_ORDER', 'EXTERNAL', None])
@pytest.mark.parametrize('extra_first', [False, True])
def test_any_unverified_scale_in_is_excluded_from_learning(extra_kind, extra_first):
    buys = [execution('BUY'), execution('BUY', reason=extra_kind)]
    if extra_first:
        buys.reverse()
    assert build_round_trips(buys + [execution('SELL', qty=2, reason='EOD_CLOSE', pnl=3)]) == []


def test_mixed_genuine_entry_keeps_total_loss_without_assigning_to_first_kind():
    rows = [execution('BUY'), execution('BUY', reason='AI_MOMENTUM'),
            execution('SELL', qty=2, reason='EOD_CLOSE', pnl=-3)]
    trips = build_round_trips(rows, cost_pct=0.25)
    assert len(trips) == 1
    assert trips[0].kind == 'MIXED_STRATEGY'
    assert trips[0].pnl == pytest.approx(-3.5)
    stats = LearnStats(trips)
    assert stats.by_kind('ENTRY') == stats.by_kind('AI_MOMENTUM') == []
    assert sum(t.pnl for t in stats.trips) == pytest.approx(-3.5)


def test_partial_test_exit_is_excluded_and_next_clean_cycle_survives():
    rows = [execution('BUY', qty=2), execution('SELL', reason='EOD_CLOSE', pnl=2),
            execution('SELL', reason='TEST_ORDER synthetic', pnl=2),
            execution('BUY', date='20261209'),
            execution('SELL', reason='EOD_CLOSE', pnl=-1, date='20261209')]
    trips = build_round_trips(rows)
    assert len(trips) == 1
    assert trips[0].open_date == trips[0].close_date == '20261209'
    assert trips[0].pnl == -1


def test_oversell_is_not_a_matched_round_trip():
    rows = [execution('BUY'), execution('SELL', qty=2, reason='EOD_CLOSE', pnl=10)]
    assert build_round_trips(rows) == []


def test_partial_fills_of_one_kind_stay_one_cost_adjusted_episode():
    rows = [execution('BUY'), execution('BUY'),
            execution('SELL', reason='TAKE_PROFIT', pnl=2),
            execution('SELL', reason='EOD_CLOSE', pnl=1)]
    trips = build_round_trips(rows, cost_pct=0.25)
    assert len(trips) == 1 and trips[0].kind == 'ENTRY'
    assert trips[0].pnl == pytest.approx(2.5)


def test_empty_episode_has_no_strategy_attribution():
    assert episode_entry_kind([]) is None
