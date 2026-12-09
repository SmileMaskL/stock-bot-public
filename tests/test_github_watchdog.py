from datetime import datetime,timedelta,time
from zoneinfo import ZoneInfo
import pytest
from github_watchdog import assess
from github_watchdog import queue_snapshot_fills
from fill_alerts import NotificationLedgerAheadError,NotificationLedgerIntegrityError


def test_integrity_failure_never_receives_checkpoint_lag_grace(monkeypatch):
    def failure(*args):
        exc=NotificationLedgerIntegrityError('synthetic')
        exc.cursor_advanced_at=NOW.isoformat()
        raise exc
    monkeypatch.setattr('fill_alerts.queue_fills',failure)
    for active in (True,False):
        assert queue_snapshot_fills('unused','unused','unused',active=active,now=NOW)==['notification_ledger_integrity_requires_review']


def test_newer_live_fill_notice_can_precede_active_checkpoint(monkeypatch):
    def ahead(*args):
        exc=NotificationLedgerAheadError('synthetic')
        exc.cursor_advanced_at=(NOW-timedelta(minutes=1)).isoformat()
        raise exc
    monkeypatch.setattr('fill_alerts.queue_fills',ahead)
    assert queue_snapshot_fills('unused','unused','unused',active=True,now=NOW)==[]
    assert queue_snapshot_fills('unused','unused','unused',active=False)==['notification_cursor_ahead_of_closed_ledger']


def test_snapshot_race_exception_does_not_hide_other_notification_failures(monkeypatch):
    def failure(*args):raise RuntimeError('synthetic')
    monkeypatch.setattr('fill_alerts.queue_fills',failure)
    assert queue_snapshot_fills('unused','unused','unused',active=True)==['private_fill_alert_queue_failed']


def test_cursor_lag_grace_is_bounded_even_if_trading_checkpoint_is_fresh(monkeypatch):
    for timestamp in (None,(NOW-timedelta(minutes=13)).isoformat(),(NOW+timedelta(seconds=1)).isoformat(),'invalid'):
        def ahead(*args):
            exc=NotificationLedgerAheadError('synthetic')
            if timestamp is not None:exc.cursor_advanced_at=timestamp
            raise exc
        monkeypatch.setattr('fill_alerts.queue_fills',ahead)
        assert queue_snapshot_fills('unused','unused','unused',active=True,now=NOW)==['notification_cursor_checkpoint_gap_requires_review']

NOW=datetime(2026,12,7,10,tzinfo=ZoneInfo('Asia/Seoul'))
ACTIVE={'owner':'github','dirty':True,'completed':[]}

def test_running_dirty_is_normal():
    assert assess(ACTIVE,NOW,NOW,NOW,'in_progress')==[]

def test_failed_session_is_not_unlocked():
    before=ACTIVE.copy()
    assert assess(ACTIVE,NOW,NOW,NOW,'completed')==['interrupted_session_requires_reconciliation']
    assert ACTIVE==before

def test_stale_checkpoint_and_frozen_child():
    issues=assess(ACTIVE,NOW,NOW-timedelta(minutes=13),NOW-timedelta(minutes=16),'in_progress')
    assert 'private_checkpoint_stale' in issues
    assert 'trading_heartbeat_stale' in issues

def test_private_errors_are_fixed_codes_only():
    assert assess(ACTIVE,NOW,NOW,NOW,'in_progress',2,1)==['private_runtime_errors_detected','uncertain_orders_require_review']

def test_missing_schedule_detected():
    assert assess({'owner':'github','dirty':False},NOW,NOW,None,None)==['morning_session_not_started']

def test_handoff_grace_and_afternoon_detection():
    state={'owner':'github','dirty':False,'completed':['2026-12-07:am']}
    assert assess(state,NOW.replace(hour=12,minute=5),NOW,None,None)==[]
    assert assess(state,NOW.replace(hour=12,minute=16),NOW,None,None)==['afternoon_session_not_started']

def test_clean_close_and_failed_audit():
    state={'owner':'github','dirty':False,'completed':['2026-12-07:pm']}
    assert assess(state,NOW.replace(hour=16,minute=11),NOW,None,None)==[]
    state.update(last_audit_date='2026-12-07',last_audit_ok=False)
    assert assess(state,NOW.replace(hour=16,minute=11),NOW,None,None)==['private_daily_audit_failed']


def test_normal_post_market_idle_does_not_raise_false_heartbeat_alert():
    end=NOW.replace(hour=15,minute=40)
    beat=NOW.replace(hour=15,minute=16)
    assert assess(ACTIVE,end,end,beat,'in_progress') == []
    assert assess(ACTIVE,end,end-timedelta(minutes=13),beat,'in_progress') == ['private_checkpoint_stale']
    assert assess(ACTIVE,end,end,beat,'in_progress',heartbeat_close=time(16)) == ['trading_heartbeat_stale']


def test_clean_runner_exit_does_not_hide_unsettled_or_uncertain_orders():
    now=NOW.replace(hour=15,minute=55)
    closed={'owner':'github','dirty':False,'completed':['2026-12-07:pm'],
            'last_audit_date':'2026-12-07','last_audit_ok':True}
    assert assess(closed,now,now,None,None,unsettled_orders=1)==['unsettled_orders_after_session']
    assert assess(closed,now,now,None,None,uncertain_orders=1,unsettled_orders=1)==['uncertain_orders_require_review']
    assert assess(closed,now,now,None,None)==[]


def test_normal_active_partial_fill_and_midday_handoff_are_not_closed_session_incidents():
    assert assess(ACTIVE,NOW,NOW,NOW,'in_progress',unsettled_orders=1)==[]
    handoff={'owner':'github','dirty':False,'completed':['2026-12-07:am']}
    now=NOW.replace(hour=12,minute=5)
    assert assess(handoff,now,now,None,None,unsettled_orders=1)==[]


def test_first_snapshot_missing_heartbeat_has_fixed_verified_startup_grace():
    start=NOW.replace(hour=9,minute=12,second=0)
    for seconds in (6,300,420):
        now=start+timedelta(seconds=seconds)
        assert assess(ACTIVE,now,now,None,'in_progress',active_started_at=start)==[]
    # A continually refreshed wrapper checkpoint must not extend startup.
    for seconds in (421,900,3600):
        now=start+timedelta(seconds=seconds)
        assert assess(ACTIVE,now,now,None,'in_progress',active_started_at=start)==['trading_heartbeat_stale']


@pytest.mark.parametrize('start',[None,'invalid',NOW.replace(tzinfo=None),NOW+timedelta(seconds=1),
                                 NOW-timedelta(minutes=8)])
def test_unverified_future_or_delayed_start_does_not_hide_missing_heartbeat(start):
    assert assess(ACTIVE,NOW,NOW,None,'in_progress',active_started_at=start)==['trading_heartbeat_stale']


def test_startup_grace_does_not_hide_old_checkpoints_errors_or_uncertain_orders():
    start=NOW-timedelta(seconds=30)
    assert assess(ACTIVE,NOW,NOW,None,'in_progress',recent_errors=1,uncertain_orders=1,
                  active_started_at=start)==['private_runtime_errors_detected','uncertain_orders_require_review']
    assert assess(ACTIVE,NOW,NOW-timedelta(minutes=13),None,'in_progress',active_started_at=start)==[
        'private_checkpoint_stale','trading_heartbeat_stale']
    assert assess(ACTIVE,NOW,NOW,None,'completed',active_started_at=start)==[
        'interrupted_session_requires_reconciliation']
    assert assess(ACTIVE,NOW,NOW,None,'queued',active_started_at=start)==['trading_heartbeat_stale']


def test_old_session_heartbeat_receives_only_bounded_startup_allowance():
    start=NOW-timedelta(minutes=1)
    old_heartbeat=NOW-timedelta(days=1)
    assert assess(ACTIVE,NOW,NOW,old_heartbeat,'in_progress',active_started_at=start)==[]
    later=start+timedelta(minutes=8)
    assert assess(ACTIVE,later,later,old_heartbeat,'in_progress',active_started_at=start)==['trading_heartbeat_stale']
    # Once a current-session heartbeat exists, its ordinary freshness rule
    # remains authoritative. No renewed checkpoint can hide a frozen child.
    current=start+timedelta(seconds=10)
    assert assess(ACTIVE,NOW,NOW,current,'in_progress',active_started_at=start)==[]
    later=current+timedelta(minutes=16)
    assert assess(ACTIVE,later,later,current,'in_progress',active_started_at=start)==['trading_heartbeat_stale']


def synthetic_start_evidence():
    meta={**ACTIVE,'active_run':'123456:2','active_segment':'am','session_source_commit':'synthetic-source'}
    run={'id':123456,'run_attempt':2,'status':'in_progress','head_sha':'synthetic-source'}
    job={'name':'morning','run_id':123456,'status':'in_progress','head_sha':'synthetic-source',
         'started_at':(NOW-timedelta(seconds=30)).isoformat()}
    return meta,run,job


@pytest.mark.parametrize('segment,name',[('am','morning'),('pm','afternoon')])
def test_start_evidence_is_pinned_to_exact_attempt_and_segment(monkeypatch,segment,name):
    from github_watchdog import active_job_started_at
    meta,run,job=synthetic_start_evidence()
    meta['active_segment']=segment
    job['name']=name
    calls=[]
    def fake_api(path):
        calls.append(path)
        return {'total_count':1,'jobs':[job]}
    monkeypatch.setattr('github_watchdog.api',fake_api)
    assert active_job_started_at(meta,run)==NOW-timedelta(seconds=30)
    assert calls==['actions/runs/123456/attempts/2/jobs?per_page=100']


@pytest.mark.parametrize('change',[
    {'active_run':'123456'}, {'active_run':'123456:0'}, {'active_run':'123456:1'},
    {'active_segment':'unknown'}, {'session_source_commit':'another-source'},
])
def test_invalid_lease_evidence_never_uses_another_run_start(monkeypatch,change):
    from github_watchdog import active_job_started_at
    meta,run,_=synthetic_start_evidence()
    meta.update(change)
    monkeypatch.setattr('github_watchdog.api',lambda *_:pytest.fail('Unbound job lookup'))
    assert active_job_started_at(meta,run) is None


@pytest.mark.parametrize('change',[
    {'id':999999}, {'run_attempt':1}, {'run_attempt':True}, {'status':'queued'},
    {'status':'completed'}, {'head_sha':'another-source'},
])
def test_nonmatching_run_evidence_never_grants_startup_grace(monkeypatch,change):
    from github_watchdog import active_job_started_at
    meta,run,_=synthetic_start_evidence()
    run.update(change)
    monkeypatch.setattr('github_watchdog.api',lambda *_:pytest.fail('Unbound job lookup'))
    assert active_job_started_at(meta,run) is None


@pytest.mark.parametrize('change',[
    {'name':'afternoon'}, {'run_id':999999}, {'status':'completed'}, {'head_sha':'another-source'},
    {'started_at':None}, {'started_at':'invalid'}, {'started_at':'2026-12-07T10:00:00'},
])
def test_invalid_job_evidence_is_not_startup_evidence(monkeypatch,change):
    from github_watchdog import active_job_started_at
    meta,run,job=synthetic_start_evidence()
    job.update(change)
    monkeypatch.setattr('github_watchdog.api',lambda *_:{'total_count':1,'jobs':[job]})
    assert active_job_started_at(meta,run) is None


@pytest.mark.parametrize('case',['duplicate','incomplete','failed_api'])
def test_ambiguous_or_unavailable_job_metadata_does_not_grant_grace(monkeypatch,case):
    from github_watchdog import active_job_started_at
    meta,run,job=synthetic_start_evidence()
    def fake_api(path):
        if case=='failed_api':
            raise OSError('Synthetic API unavailable')
        return {'total_count':2,'jobs':[job,dict(job)] if case=='duplicate' else [job]}
    monkeypatch.setattr('github_watchdog.api',fake_api)
    assert active_job_started_at(meta,run) is None


@pytest.mark.parametrize('case',['startup','expired','healthy','unavailable_api'])
def test_private_snapshot_inspection_uses_verified_job_start_without_broker_access(tmp_path,monkeypatch,case):
    import json
    from pathlib import Path
    import sqlite3
    import github_watchdog as watchdog

    meta,run,job=synthetic_start_evidence()
    meta['log_timezone']='Asia/Seoul'
    if case=='expired':
        job['started_at']=(NOW-timedelta(minutes=8)).isoformat()
    calls=[]
    def fake_api(path):
        calls.append(path)
        if path=='actions/runs/123456':
            return dict(run)
        assert path=='actions/runs/123456/attempts/2/jobs?per_page=100'
        if case=='unavailable_api':
            raise OSError('Synthetic metadata unavailable')
        return {'total_count':1,'jobs':[dict(job)]}

    def fake_git(folder,*args):
        if args[0]=='clone':
            target=Path(args[-1]);target.mkdir(parents=True)
            (target/'control.json').write_text(json.dumps(meta))
            (target/'ledger.enc').write_bytes(b'synthetic checkpoint')
            return b''
        assert args==('show','-s','--format=%cI','HEAD')
        return NOW.isoformat().encode()

    def fake_unpack(payload,data,key):
        data.mkdir(parents=True)
        with sqlite3.connect(data/'trades.db') as db:
            db.execute('CREATE TABLE errors(ts TEXT)')
            db.execute('CREATE TABLE orders(status TEXT)')
        if case=='healthy':
            logs=data/'logs';logs.mkdir()
            beat=NOW-timedelta(seconds=20)
            (logs/f'bot_{NOW:%Y%m%d}.log').write_text(
                f'{beat:%Y-%m-%d %H:%M:%S} 자동매매 봇 시작\n'
                f'{beat:%Y-%m-%d %H:%M:%S} [상태 정상]\n',encoding='utf-8')

    for key,value in {'RUNNER_TEMP':str(tmp_path),'STATE_DEPLOY_KEY':'synthetic-key',
                      'STATE_KNOWN_HOSTS':'synthetic-host','STATE_ENCRYPTION_KEY':'synthetic-encryption'}.items():
        monkeypatch.setenv(key,value)
    monkeypatch.setattr(watchdog,'api',fake_api)
    monkeypatch.setattr(watchdog,'git',fake_git)
    monkeypatch.setattr(watchdog,'unpack_state',fake_unpack)
    monkeypatch.setattr(watchdog,'queue_snapshot_fills',lambda *args,**kwargs:[])
    expected=[] if case in ('startup','healthy') else ['trading_heartbeat_stale']
    assert watchdog.inspect_private(NOW)==expected
    assert calls==(['actions/runs/123456'] if case=='healthy' else [
        'actions/runs/123456','actions/runs/123456/attempts/2/jobs?per_page=100'])
