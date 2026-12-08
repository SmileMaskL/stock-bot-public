import pytest
from equity_risk import equity_risk
from readiness import readiness


def sample(value, minute=0, day='20261208'):
    return dict(trade_date=day,ts=f'{day[:4]}-{day[4:6]}-{day[6:]}T10:{minute:02}:00+09:00',total_equity=value)


def check(rows):
    return equity_risk(rows,start_date='2026-12-08',as_of='2026-12-09')


def test_unrealized_decline_is_visible_without_any_closed_trade():
    r=readiness([],[],as_of='2026-12-09',balances=[sample(100),sample(120,1),sample(90,2)])
    risk=r['equity_risk']
    assert risk['unadjusted_observed_max_drawdown_pct']==25
    assert r['completed_strategy_round_trips']==0
    assert not risk['risk_acceptance_passed']
    assert r['assessment']['overall_score_out_of_10'] is None


@pytest.mark.parametrize('rows',[[],[sample(100)]])
def test_insufficient_marks_are_unknown_not_zero_risk(rows):
    assert check(rows)['unadjusted_observed_max_drawdown_pct'] is None


@pytest.mark.parametrize('value',[float('nan'),float('inf'),0,-1,True,'100'])
def test_invalid_mark_does_not_produce_valid_risk_metric(value):
    r=check([sample(100),sample(value,1),sample(90,2)])
    assert r['invalid_samples']==1
    assert r['unadjusted_observed_max_drawdown_pct'] is None


def test_sorting_cohort_and_future_filter_and_sampling_gaps():
    r=check([sample(90,10),sample(100),sample(1000,day='20261207'),sample(1,day='20261210')])
    assert r['sample_count']==2
    assert r['unadjusted_observed_max_drawdown_pct']==10
    assert r['max_same_day_sampling_gap_seconds']==600
    assert not r['cash_flows_verified']


def test_overnight_gap_not_reported_as_intraday_gap():
    r=check([sample(100),sample(90,day='20261209')])
    assert r['max_same_day_sampling_gap_seconds']==0
    assert r['days_observed']==2
