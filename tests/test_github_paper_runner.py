import io
import json
import sqlite3
import zipfile
from datetime import datetime
from zoneinfo import ZoneInfo
import pytest
from cryptography.fernet import Fernet, InvalidToken
from github_paper_runner import pack_state, unpack_state, eligible, State


@pytest.mark.parametrize('present',[False,True])
def test_private_cost_evidence_is_passed_to_automatic_audit_only_when_available(tmp_path,monkeypatch,present):
    import github_paper_runner as runner
    from types import SimpleNamespace
    reports=tmp_path/'reports';reports.mkdir()
    evidence=reports/'order-cost-evidence.json'
    if present: evidence.write_text('{"account_scope":"synthetic","orders":[]}')
    def run(command,**kwargs):
        assert ('--cost-evidence' in command)==present
        if present: assert command[command.index('--cost-evidence')+1]==str(evidence)
        (reports/'latest-audit.json').write_text(json.dumps({'live_readiness_observation':{}}))
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(runner.subprocess,'run',run)
    assert runner.private_audit(tmp_path,None)


def test_private_daily_readiness_is_preserved_for_day_over_day_comparison(tmp_path, monkeypatch):
    import github_paper_runner as runner
    from types import SimpleNamespace
    reports=tmp_path/'reports'; reports.mkdir()
    prior=reports/'readiness-20260101.json'; prior.write_text('prior evidence')
    def run(*args, **kwargs):
        (reports/'latest-audit.json').write_text(json.dumps({'live_readiness_observation':
            {'completed_strategy_round_trips': 0, 'live_authorized': False}}))
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(runner.subprocess,'run',run)
    monkeypatch.setenv('GITHUB_SHA','synthetic-commit')
    assert runner.private_audit(tmp_path, None)
    target=reports/f'readiness-{runner.datetime.now(runner.KST):%Y%m%d}.json'
    assert json.loads(target.read_text())['source_commit']=='synthetic-commit'
    assert prior.read_text()=='prior evidence'

def test_wal_encrypted_backup_preserves_uncheckpointed_rows(tmp_path):
    data = tmp_path/'data'; data.mkdir()
    db = sqlite3.connect(data/'trades.db')
    db.execute('PRAGMA journal_mode=WAL')
    db.execute('CREATE TABLE private_data(value TEXT)')
    db.execute('INSERT INTO private_data VALUES (?)', ('sensitive-placeholder',))
    db.commit()
    key = Fernet.generate_key().decode()
    payload = pack_state(data, key)
    assert b'sensitive-placeholder' not in payload
    restored = tmp_path/'restored'
    unpack_state(payload, restored, key)
    with sqlite3.connect(restored/'trades.db') as check:
        assert check.execute('SELECT value FROM private_data').fetchone() == ('sensitive-placeholder',)
    db.close()

@pytest.mark.parametrize('path', ['../escape', '/escape', 'logs/../../escape', 'logs\\escape', '.env'])
def test_reject_archive_paths(tmp_path, path):
    out=io.BytesIO()
    with zipfile.ZipFile(out,'w') as z: z.writestr(path, 'data')
    key=Fernet.generate_key()
    with pytest.raises(RuntimeError):
        unpack_state(Fernet(key).encrypt(out.getvalue()), tmp_path/'out', key.decode())

def test_wrong_key_fails(tmp_path):
    with pytest.raises(InvalidToken):
        unpack_state(Fernet(Fernet.generate_key()).encrypt(b'data'), tmp_path, Fernet.generate_key().decode())

@pytest.mark.parametrize('change', [{'owner':'laptop'}, {'dirty':True}, {'schema':2}, {'enabled_until':'2026-12-06'}])
def test_fail_closed_controls(change):
    meta={'schema':1,'owner':'github','dirty':False,'enabled_until':'2026-12-20'}
    meta.update(change)
    with pytest.raises(RuntimeError): eligible(meta,'1','am',datetime(2026,12,7,tzinfo=ZoneInfo('Asia/Seoul')))

def test_completed_segment_not_repeated():
    meta={'schema':1,'owner':'github','dirty':False,'enabled_until':'2026-12-20','completed':['2026-12-07:am']}
    now=datetime(2026,12,7,tzinfo=ZoneInfo('Asia/Seoul'))
    assert eligible(meta,'1','am',now) is False
    assert eligible(meta,'1','pm',now) is True

def test_extension_after_contest_still_requires_exclusive_clean_state():
    meta={'schema':1,'owner':'github','dirty':False,'enabled_until':'2026-12-20'}
    now=datetime(2027,1,4,tzinfo=ZoneInfo('Asia/Seoul'))
    with pytest.raises(RuntimeError): eligible(meta,'1','am',now)
    assert eligible(meta,'1','am',now,continue_after_contest=True)
    for change in ({'dirty':True},{'owner':'laptop'}):
        with pytest.raises(RuntimeError): eligible({**meta,**change},'1','am',now,continue_after_contest=True)
    meta['completed']=['2027-01-04:am']
    assert not eligible(meta,'1','am',now,continue_after_contest=True)

def test_private_audit_failure_does_not_print_private_output(tmp_path,monkeypatch,capsys):
    from github_paper_runner import private_audit
    import subprocess
    def fail(*args,**kwargs):
        assert kwargs['stdout'] is sink
        assert kwargs['stderr']==subprocess.STDOUT
        raise subprocess.TimeoutExpired('private analysis',60)
    monkeypatch.setattr('github_paper_runner.subprocess.run',fail)
    with (tmp_path/'private.log').open('wb') as sink:
        assert private_audit(tmp_path,sink) is False
    assert capsys.readouterr().out==''

def test_push_failure_is_not_suppressed(tmp_path, monkeypatch):
    (tmp_path/'control.json').write_text(json.dumps({'dirty':False}))
    state=State(tmp_path)
    calls=[]
    def fake_git(folder,*args):
        calls.append(args)
        if args[0]=='push': raise RuntimeError('conflict')
    monkeypatch.setattr('github_paper_runner.git',fake_git)
    state.meta['dirty']=True
    with pytest.raises(RuntimeError): state.publish()
    assert calls[-1] == ('push','origin','HEAD:runtime-state')
    assert not any('--force' in call for call in calls)


@pytest.fixture
def synthetic_session(tmp_path, monkeypatch):
    """Real runner/State lifecycle; all processes, Git, signals and DB I/O mocked."""
    import signal
    from pathlib import Path
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    import github_paper_runner as runner

    class FixedDate(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 9, 9, 0, tzinfo=runner.KST)

    h=SimpleNamespace(stop_phase=None, stopped=False, handlers={}, pushed=[],
                      calls=[], child=SimpleNamespace(returncode=0))
    h.initial_meta={'schema':1,'owner':'github','dirty':False,'enabled_until':'2026-12-20'}
    h.child.terminate=MagicMock()
    h.child.wait=MagicMock(return_value=0)
    h.child.kill=MagicMock()

    def maybe_stop(phase):
        if h.stop_phase==phase and not h.stopped:
            h.stopped=True
            h.handlers[signal.SIGTERM](signal.SIGTERM,None)

    def poll():
        maybe_stop('terminal_poll')
        return h.child.returncode
    h.child.poll=poll

    def fake_git(folder,*args):
        h.calls.append(args)
        folder=Path(folder)
        if args[0]=='clone':
            dest=Path(args[-1]); dest.mkdir(parents=True)
            (dest/'ledger.enc').write_bytes(b'synthetic ciphertext')
            (dest/'control.json').write_text(json.dumps(h.initial_meta))
        elif 'commit' in args:
            meta=json.loads((folder/'control.json').read_text())
            if meta['dirty'] is False:
                maybe_stop('final_commit')
        elif args[0]=='push':
            h.pushed.append(json.loads((folder/'control.json').read_text()))
            if h.pushed[-1]['dirty'] is False:
                maybe_stop('final_push')
        return b''

    def unpack(payload,data,key):
        data.mkdir(parents=True)

    def pack(data,key):
        maybe_stop('final_pack')
        return b'synthetic checkpoint ciphertext'

    def queue(*args):
        maybe_stop('final_alerts')
        return 0

    for name,value in {
        'GITHUB_REPOSITORY':runner.PUBLIC_REPO,'GITHUB_REF':'refs/heads/main',
        'STATE_ENCRYPTION_KEY':'synthetic','GITHUB_RUN_ID':'synthetic-run',
        'GITHUB_RUN_ATTEMPT':'1','GITHUB_SHA':'synthetic-commit',
        'RUNNER_TEMP':str(tmp_path),'STATE_DEPLOY_KEY':'synthetic',
        'STATE_KNOWN_HOSTS':'synthetic','ACTIONS_STEP_DEBUG':'false','ACTIONS_RUNNER_DEBUG':'false',
    }.items():
        monkeypatch.setenv(name,value)
    monkeypatch.setattr(runner,'datetime',FixedDate)
    monkeypatch.setattr(runner,'git',fake_git)
    monkeypatch.setattr(runner,'unpack_state',unpack)
    monkeypatch.setattr(runner,'pack_state',pack)
    monkeypatch.setattr('server_runner.prepare_config',lambda source,data:data/'synthetic-runtime.yaml')
    monkeypatch.setattr(runner.signal,'signal',lambda sig,handler:h.handlers.update({sig:handler}))
    monkeypatch.setattr(runner.subprocess,'Popen',MagicMock(return_value=h.child))
    monkeypatch.setattr('fill_alerts.queue_fills',queue)
    monkeypatch.setattr('fill_alerts.execution_max',lambda *_:0)
    monkeypatch.setattr(runner,'private_audit',lambda *_:True)
    h.execute=runner.execute
    return h


@pytest.mark.parametrize('phase',['terminal_poll','final_alerts','final_pack','final_commit','final_push'])
def test_stop_before_clean_release_keeps_published_dirty_state(synthetic_session,phase):
    h=synthetic_session
    h.stop_phase=phase
    prior_completed=['2026-12-08:am','2026-12-08:pm']
    prior_session={'run_id':'prior-synthetic-run:1','trade_date':'2026-12-08','segment':'pm'}
    h.initial_meta.update(completed=prior_completed,last_completed_session=prior_session)
    with pytest.raises(RuntimeError,match='Session interrupted'):
        h.execute('am')
    assert h.stopped
    assert h.pushed[-1]['dirty'] is True
    if phase=='final_push':
        # A signal during network I/O cannot be made atomic with remote Git.
        # Once observed, restore dirty state even if the clean push succeeded.
        assert [meta['dirty'] for meta in h.pushed]==[True,False,True]
    else:
        assert all(meta['dirty'] is True for meta in h.pushed)
    assert h.pushed[-1]['completed']==prior_completed
    assert h.pushed[-1]['last_completed_session']==prior_session
    assert h.pushed[-1]['active_run']=='synthetic-run:1'
    assert h.pushed[-1]['active_segment']=='am'
    with pytest.raises(RuntimeError,match='requires private reconciliation'):
        eligible(h.pushed[-1],'next-synthetic-run','pm',datetime(2026,12,9,12,tzinfo=ZoneInfo('Asia/Seoul')))
    h.child.terminate.assert_not_called()
    h.child.kill.assert_not_called()


@pytest.mark.parametrize('returncode',[0,1])
def test_terminal_child_result_controls_clean_handoff_without_stop(synthetic_session,returncode):
    h=synthetic_session
    h.child.returncode=returncode
    if returncode:
        with pytest.raises(RuntimeError,match='Paper session failed'):
            h.execute('am')
        assert all(meta['dirty'] is True for meta in h.pushed)
    else:
        assert h.execute('am')==0
        assert [meta['dirty'] for meta in h.pushed]==[True,False]
        assert h.pushed[-1]['completed']==['2026-12-09:am']
    assert not h.stopped


@pytest.mark.parametrize('stamp,session_date,blocked_error', [
    ('2026-12-09T08:55:00+09:00', '2026-12-09', False),
    ('2026-12-09T15:50:00+09:00', '2026-12-09', False),
    ('2026-12-10T08:55:00+09:00', '2026-12-09', True),
    ('2026-12-10T12:05:00+09:00', '2026-12-09', True),
    ('2026-12-09T12:05:00+09:00', None, True),
    ('2026-12-09T12:05:00+09:00', 'invalid-date', True),
])
def test_pm_window_and_handoff_block_before_ownership_or_child(
        synthetic_session, monkeypatch, stamp, session_date, blocked_error):
    import github_paper_runner as runner
    from github_session_window import SessionWindowError
    from types import SimpleNamespace
    monkeypatch.setattr(runner, 'datetime', SimpleNamespace(now=lambda *_:datetime.fromisoformat(stamp)))
    if session_date is None:
        monkeypatch.delenv('PAPER_SESSION_DATE', raising=False)
    else:
        monkeypatch.setenv('PAPER_SESSION_DATE', session_date)
    if blocked_error:
        with pytest.raises(SessionWindowError):
            synthetic_session.execute('pm')
    else:
        assert synthetic_session.execute('pm')==0
    assert synthetic_session.pushed==[]
    runner.subprocess.Popen.assert_not_called()


def test_same_day_afternoon_can_run_and_publish_normal_completion(synthetic_session,monkeypatch):
    import github_paper_runner as runner
    from types import SimpleNamespace
    monkeypatch.setattr(runner, 'datetime', SimpleNamespace(now=lambda *_:datetime(2026,12,9,12,5,tzinfo=runner.KST)))
    monkeypatch.setenv('PAPER_SESSION_DATE','2026-12-09')
    assert synthetic_session.execute('pm')==0
    assert [meta['dirty'] for meta in synthetic_session.pushed]==[True,False]
    assert synthetic_session.pushed[-1]['last_completed_session']['segment']=='pm'
    assert synthetic_session.pushed[-1]['last_completed_session']['trade_date']=='2026-12-09'


def test_child_initialization_phase_does_not_inherit_stale_parent_segment(synthetic_session,monkeypatch):
    import os
    import github_paper_runner as runner
    monkeypatch.setenv('PAPER_ACTIVE_SEGMENT','pm')
    assert synthetic_session.execute('am')==0
    child_env=runner.subprocess.Popen.call_args.kwargs['env']
    assert child_env['PAPER_ACTIVE_SEGMENT']=='am'
    assert child_env['GITHUB_RUN_ID']=='synthetic-run'
    assert child_env['GITHUB_RUN_ATTEMPT']=='1'
    assert os.environ['PAPER_ACTIVE_SEGMENT']=='pm'
