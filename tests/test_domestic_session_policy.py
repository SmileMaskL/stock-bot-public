from datetime import datetime

import pytest

from domestic_session_policy import LIVE, session_plan


def plan(mode, stamp, **kw):
    return session_plan(mode, datetime.fromisoformat(stamp), **kw)


@pytest.mark.parametrize('hour', ['08:10', '15:40', '16:00', '19:59'])
def test_paper_never_inherits_live_hours(hour):
    p = plan('virtual', f'2026-12-08T{hour}:00+09:00')
    assert p['current_candidates'] == []
    assert not p['order_submission_enabled']


@pytest.mark.parametrize('hour,names', [
    ('08:00', ['nxt_pre']), ('08:50', []),
    ('09:00', ['krx_regular']), ('09:01', ['krx_regular', 'nxt_regular']),
    ('15:20', []), ('15:30', []), ('15:40', ['nxt_after']),
    ('16:00', ['nxt_after', 'krx_after']), ('20:00', []),
])
def test_live_windows_and_gaps(hour, names):
    p = plan('real', f'2026-12-08T{hour}:00+09:00')
    assert [x['name'] for x in p['current_candidates']] == names
    assert all(x['blocking_reasons'] for x in p['current_candidates'])
    assert not p['order_submission_enabled']


def test_verified_clock_is_not_live_permission_and_nxt_eligibility_not_inherited():
    p = plan('real', '2026-12-08T17:00:00+09:00', trading_day=True,
             verified_sessions=('krx_after',), eligible_venues=('KRX',))
    nxt, krx = p['current_candidates']
    assert nxt['blocking_reasons']
    assert krx['time_and_capability_checks_passed']
    assert not p['order_submission_enabled']


def test_weekend_overrides_bad_calendar_input():
    p = plan('real', '2026-12-12T17:00:00+09:00', trading_day=True,
             verified_sessions=('krx_after',), eligible_venues=('KRX',))
    assert all('trading_day_not_verified' in s['blocking_reasons'] for s in p['current_candidates'])


def test_timezone_and_exit_phases():
    p = plan('real', '2026-12-08T10:50:00+00:00')
    assert all(s['phase'] == 'flatten' for s in p['current_candidates'])
    assert all(s['order_type'] == 'LIMIT' for s in p['sessions'])
    with pytest.raises(ValueError):
        plan('real', '2026-12-08T17:00:00')


def test_all_sessions_leave_reconciliation_time_before_close():
    for s in LIVE:
        assert s.start < s.entry_end < s.flatten_at < s.end


@pytest.mark.parametrize('sessions,venues', [
    ('not_nxt_after', 'NOT_NXT'),
    ({'nxt_after': False}, {'NXT': False}),
    (None, ('NXT',)),
    (('nxt_after',), None),
    (('nxt_after', False), ('NXT',)),
    (('nxt_after',), ('NXT', 'unverified venue')),
])
def test_malformed_capability_evidence_cannot_verify_live_session(sessions, venues):
    result = plan('real', '2026-12-08T17:00:00+09:00', trading_day=True,
                  verified_sessions=sessions, eligible_venues=venues)
    nxt = next(s for s in result['current_candidates'] if s['name'] == 'nxt_after')
    assert nxt['time_and_capability_checks_passed'] is False
    assert any(reason.endswith('_evidence_invalid') for reason in nxt['blocking_reasons'])
    assert result['order_submission_enabled'] is False


def test_explicit_json_capability_lists_keep_preview_checks_without_live_permission():
    result = plan('real', '2026-12-08T17:00:00+09:00', trading_day=True,
                  verified_sessions=['nxt_after'], eligible_venues=['NXT'])
    nxt = next(s for s in result['current_candidates'] if s['name'] == 'nxt_after')
    assert nxt['time_and_capability_checks_passed'] is True
    assert result['order_submission_enabled'] is False
