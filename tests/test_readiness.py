from readiness import readiness
from review_schedule import review_schedule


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
    assert r['assessment']['overall_score_out_of_10'] is None
    assert r['assessment']['implementation_completion_pct'] is None
    policy = r['assessment']['score_policy']
    assert policy['desired_review_target_out_of_10'] == 9.9
    assert policy['scale_max'] == 10
    assert policy['minimum_fraction_in_each_category'] == 0.9
    assert policy['weights'] == {'profitability': 4, 'stability': 4, 'execution_integration': 2}
    assert policy['live_authorized'] is False
    assert all(row['status'] == 'not_verified' for row in r['assessment']['requirements'])


def test_blocker_report_explains_acceptance_without_claiming_live_completion():
    from readiness_blockers import blocker_lines, assessment_requirements
    text = '\n'.join(blocker_lines())
    for row in assessment_requirements()['requirements']:
        assert row['reason'] in text and row['acceptance'] in text
    assert '미측정' in text
    assert '개선 목표: 9.9점 / 10점' in text
    assert '기존 영역별 최소 기준 90%' in text
    assert '표본 수·테스트 통과율이 99%여도 9.9점 달성을 뜻하지 않습니다' in text


def test_future_cohort_has_zero_elapsed_progress():
    r = readiness([], [], as_of='2026-12-07')
    assert r['calendar_observation_days'] == 0
    assert r['remaining_calendar_days_to_initial_review'] == 57


def test_readiness_uses_audits_selected_cost_assumption():
    r = readiness(trip('20261209'), [], as_of='2026-12-09', cost_pct=1)
    assert r['estimated_net_pnl'] == -0.01


def test_incomplete_review_extends_at_deadline_not_every_daily_check():
    before = readiness([], [], as_of='2027-02-01')
    due = readiness([], [], as_of='2027-02-02')
    later = readiness([], [], as_of='2027-02-03')
    assert before['next_review_date'] == '2027-02-02'
    assert due['next_review_date'] == later['next_review_date'] == '2027-02-16'
    assert due['remaining_days_to_next_review'] == 14
    assert later['remaining_days_to_next_review'] == 13
    assert due['extension_reasons'] and not due['live_authorized']


def test_elapsed_time_and_full_sample_still_extend_for_unverified_code():
    rows = sum((trip('20261209') for _ in range(100)), [])
    r = readiness(rows, [], as_of='2027-03-02')
    assert r['extension_count'] == 3
    assert r['next_review_date'] == '2027-03-16'
    assert not r['live_authorized']


def test_complete_evidence_requires_manual_review_never_automatic_live():
    r = review_schedule({'as_of':'2027-02-02','earliest_observation_review_date':'2027-02-02',
                         'completed_strategy_round_trips':100,'unverified_gates':[]})
    assert r['extension_count'] == 0
    assert r['extension_status'] == 'manual_review_required'
    assert r['confirmed_live_start_date'] is None
