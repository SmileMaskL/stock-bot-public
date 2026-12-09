from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml

from github_session_window import SessionWindowError, session_window_open


def at(value):
    return datetime.fromisoformat(value)


@pytest.mark.parametrize('stamp,segment,allowed', [
    ('2026-12-09T00:05:00+09:00', 'am', False),
    ('2026-12-09T08:29:59+09:00', 'am', False),
    ('2026-12-09T08:30:00+09:00', 'am', True),
    ('2026-12-09T08:45:00+09:00', 'am', True),
    ('2026-12-09T11:59:59+09:00', 'am', True),
    ('2026-12-09T12:00:00+09:00', 'am', False),
    ('2026-12-09T11:59:59+09:00', 'pm', False),
    ('2026-12-09T12:00:00+09:00', 'pm', True),
    ('2026-12-09T15:49:59+09:00', 'pm', True),
    ('2026-12-09T15:50:00+09:00', 'pm', False),
])
def test_morning_and_afternoon_boundaries(stamp, segment, allowed):
    assert session_window_open(segment, at(stamp), session_date='2026-12-09') is allowed


def test_delayed_morning_can_skip_and_handoff_to_same_day_afternoon():
    now = at('2026-12-09T13:05:00+09:00')
    assert not session_window_open('am', now, session_date='2026-12-09')
    assert session_window_open('pm', now, session_date='2026-12-09')


@pytest.mark.parametrize('stamp', ['2026-12-10T08:55:00+09:00', '2026-12-10T12:05:00+09:00'])
def test_previous_day_dependent_afternoon_cannot_adopt_current_date(stamp):
    with pytest.raises(SessionWindowError, match='current KST day'):
        session_window_open('pm', at(stamp), session_date='2026-12-09')


@pytest.mark.parametrize('session_date', [None, '', False, 20261209, '20261209',
                                         '2026-12-9', '2026-02-29', ' 2026-12-09'])
def test_missing_or_malformed_afternoon_handoff_never_opens_window(session_date):
    with pytest.raises(SessionWindowError):
        session_window_open('pm', at('2026-12-09T12:05:00+09:00'), session_date=session_date)


def test_handoff_date_is_kst_and_not_the_clock_timezone_date():
    midnight_utc = at('2026-12-09T03:00:00+00:00')
    assert session_window_open('pm', midnight_utc, session_date='2026-12-09')
    morning_utc = at('2026-12-08T23:55:00+00:00')
    assert session_window_open('am', morning_utc, session_date='2026-12-09')
    assert not session_window_open('pm', morning_utc, session_date='2026-12-09')


def test_morning_clock_rollover_after_output_date_is_also_rejected():
    with pytest.raises(SessionWindowError):
        session_window_open('am', at('2026-12-10T00:00:00+09:00'), session_date='2026-12-09')


@pytest.mark.parametrize('clock', [None, '2026-12-09T12:05:00+09:00', datetime(2026, 12, 9, 12, 5)])
def test_invalid_clock_does_not_open_any_session(clock):
    with pytest.raises(SessionWindowError):
        session_window_open('pm', clock, session_date='2026-12-09')


def test_workflow_passes_morning_kst_date_to_afternoon_instead_of_regenerating_it():
    workflow = yaml.safe_load((Path(__file__).parents[1] / '.github/workflows/paper.yml').read_text(encoding='utf-8'))
    morning, afternoon = workflow['jobs']['morning'], workflow['jobs']['afternoon']
    step = next(step for step in morning['steps'] if step.get('id') == 'paper_session')
    assert 'TZ=Asia/Seoul date +%F' in step['run']
    assert 'session_date=$PAPER_SESSION_DATE' in step['run']
    assert morning['outputs']['session_date'] == '${{ steps.paper_session.outputs.session_date }}'
    pm = next(step for step in afternoon['steps'] if 'github_paper_runner.py --segment pm' in step.get('run', ''))
    assert pm['env']['PAPER_SESSION_DATE'] == '${{ needs.morning.outputs.session_date }}'
