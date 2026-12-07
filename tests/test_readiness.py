from readiness import readiness


def trip(day, reason='ENTRY'):
    return [dict(code='TEST', side='BUY', qty=1, price=100, trade_date=day, reason=reason),
            dict(code='TEST', side='SELL', qty=1, price=101, trade_date=day, pnl=1)]


def test_old_strategy_and_test_trades_do_not_inflate_new_cohort():
    r = readiness(trip('20261207')+trip('20261208','TEST_ORDER')+trip('20261209'),
                  [{'trade_date':'20261207'}, {'trade_date':'20261209'}], as_of='2026-12-09')
    assert r['completed_strategy_round_trips'] == 1
    assert r['remaining_trades_to_initial_review'] == 99
    assert r['days_with_account_reports'] == 1
    assert r['confirmed_live_start_date'] is None
    assert r['earliest_observation_review_date'] == '2027-02-02'


def test_elapsed_time_and_full_sample_never_authorize_live():
    rows = sum((trip('20261209') for _ in range(100)), [])
    r = readiness(rows, [], as_of='2027-03-02')
    assert r['sample_target_progress_pct'] == 100
    assert r['remaining_calendar_days_to_initial_review'] == 0
    assert r['unverified_gates'] and not r['live_authorized']
    assert r['confirmed_live_start_date'] is None


def test_future_cohort_has_zero_elapsed_progress():
    r = readiness([], [], as_of='2026-12-07')
    assert r['calendar_observation_days'] == 0
    assert r['remaining_calendar_days_to_initial_review'] == 57


def test_readiness_uses_audits_selected_cost_assumption():
    r = readiness(trip('20261209'), [], as_of='2026-12-09', cost_pct=1)
    assert r['estimated_net_pnl'] == -0.01
