"""Synthetic workflow history only. Missing-session errors must remain actionable."""
from datetime import datetime, timedelta

import pytest

import github_watchdog as wd

NOW = datetime(2026, 12, 21, 10, 57, tzinfo=wd.KST)


def row(status, **changes):
    run = dict(repository={'full_name': wd.PUBLIC_REPO}, head_branch='main',
               path='.github/workflows/paper.yml', event='schedule',
               created_at=(NOW - timedelta(minutes=4)).isoformat(), status=status)
    run.update(changes)
    return run


@pytest.mark.parametrize('runs,expected', [
    ([], 'no_scheduled_run_visible_today'),
    ([row('completed')], 'scheduled_run_ended_without_session'),
    ([row('completed'), row('pending')], 'scheduled_run_waiting'),
    ([row('waiting'), row('in_progress')], 'scheduled_run_active_without_session'),
    ([row('pending', head_branch='test')], 'schedule_evidence_unavailable'),
    ([row('queued', event='workflow_dispatch')], 'schedule_evidence_unavailable'),
    ([row('pending', created_at='2026-12-21T11:06:00+09:00')], 'schedule_evidence_unavailable'),
    ([row('pending', created_at='2026-12-21T09:00:00')], 'schedule_evidence_unavailable'),
    ([row('unknown')], 'schedule_evidence_unavailable'),
])
def test_only_today_scheduled_main_runs(monkeypatch, runs, expected):
    def get(path):
        assert path == ('actions/workflows/paper.yml/runs?branch=main&event=schedule'
                        '&per_page=100&created=%3E%3D2026-12-20T15:00:00Z')
        return {'workflow_runs': runs, 'total_count': len(runs)}
    monkeypatch.setattr(wd, 'api', get)
    assert wd.session_diagnostic(NOW) == expected


def test_partial_page_cannot_be_treated_as_empty(monkeypatch):
    monkeypatch.setattr(wd, 'api', lambda path: {'workflow_runs': [], 'total_count': 1})
    assert wd.session_diagnostic(NOW) == 'schedule_evidence_unavailable'


@pytest.mark.parametrize('unavailable', [True, False])
def test_missing_morning_session_still_fails(tmp_path, monkeypatch, capsys, unavailable):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW

    def get(path):
        if unavailable:
            raise OSError('do not print API diagnostics')
        return {'workflow_runs': [row('pending')], 'total_count': 1}

    event = tmp_path / 'schedule.json'
    event.write_text('{}')
    alarms = []
    monkeypatch.setenv('GITHUB_EVENT_PATH', str(event))
    monkeypatch.setenv('PAPER_ENABLED', 'true')
    monkeypatch.setattr(wd, 'datetime', Clock)
    monkeypatch.setattr(wd, 'api', get)
    monkeypatch.setattr(wd, 'alarm', lambda issues: alarms.append(issues) or 1)
    monkeypatch.setattr(wd, 'inspect_private', lambda *a: ['morning_session_not_started'])
    assert wd.main() == 1
    assert alarms == [['morning_session_not_started']]
    code = 'schedule_evidence_unavailable' if unavailable else 'scheduled_run_waiting'
    assert capsys.readouterr().out.strip() == 'SESSION_DIAGNOSTIC: ' + code
