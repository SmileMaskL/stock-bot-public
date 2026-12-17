"""Synthetic receipts only. No service, secrets or trading client required."""
from datetime import datetime, timedelta
import json
from pathlib import Path
import sqlite3
import pytest

import github_watchdog as w
import github_watchdog_loop as loop
import monitor_evidence as ev
import monitor_notice as notice
from logger import SCHEMA

NOW = datetime(2026, 2, 10, 14, 22, tzinfo=w.KST)
SHA = 'b'*40


def stamp(seconds):
    return (NOW+timedelta(seconds=seconds)).isoformat()


def runs():
    owner=dict(id=10, workflow_id=23, repository={'full_name':w.PUBLIC_REPO},
               head_repository={'full_name':w.PUBLIC_REPO}, head_sha=SHA, head_branch='main',
               path=ev.PAPER_PATH, run_attempt=1, status='in_progress', conclusion=None,
               created_at=stamp(-20000), event='workflow_dispatch')
    event=dict(owner, id=11, created_at=stamp(-500), updated_at=stamp(-20),
               event='schedule', status='completed', conclusion='cancelled')
    pending=dict(owner, id=12, created_at=stamp(-21), event='schedule', status='pending')
    return [pending, event, owner]


def lookup(rows, jobs=None):
    def api(path):
        if path == 'actions/runs/11/attempts/1/jobs?per_page=100':
            return {'jobs':[], 'total_count':0} if jobs is None else jobs
        assert path == 'actions/workflows/paper.yml/runs?branch=main&per_page=100'
        return {'workflow_runs':rows, 'total_count':len(rows)}
    return api


@pytest.mark.parametrize('jobs',[
    {}, {'jobs':[],'total_count':False}, {'jobs':[],'total_count':1},
    {'jobs':[{'status':'cancelled'}],'total_count':1},
    {'jobs':[{'status':'completed'}],'total_count':0}])
def test_never_hide_real_or_unproven_attempt(jobs):
    rows=runs()
    assert ev.replaced_schedule(rows[1], NOW, lookup(rows, jobs)) is None


@pytest.mark.parametrize('index,change',[
    (1, {'head_branch':'other'}),(1,{'head_repository':{'full_name':'other'}}),
    (1, {'created_at':stamp(-95000)}),(1, {'event':'workflow_dispatch'}),(1, {'run_attempt':2}),
    (1, {'status':'in_progress'}),(1, {'conclusion':'failure'}),(1, {'path':'other'}),
    (1, {'workflow_id':True}),(1, {'id':True}),(1, {'updated_at':stamp(5)}),
    (0, {'head_sha':'a'*40}),(0,{'created_at':stamp(-95)}),(0,{'created_at':stamp(-19)}),
    (0, {'event':'workflow_dispatch'}),(0,{'status':'completed'}),(0,{'workflow_id':102}),
    (2, {'head_sha':'a'*40}),(2, {'id':11}), (2,{'status':'completed'}),(2,{'run_attempt':2})])
def test_only_verified_schedule_replacement(index,change):
    rows=runs()
    rows[index].update(change)
    assert ev.replaced_schedule(rows[1],NOW,lookup(rows)) is None


def proof():
    rows=runs()
    expected=ev.replaced_schedule(rows[1], NOW, lookup(rows))
    assert expected==('10:1',SHA,NOW-timedelta(seconds=20))
    meta={'owner':'github','dirty':True,'active_run':'10:1','active_segment':'pm',
          'session_source_commit':SHA,'retention_ok':True,'fill_alert_queue_ok':True}
    return meta,expected,rows[2],NOW-timedelta(hours=1),NOW,NOW-timedelta(seconds=75)


@pytest.mark.parametrize('change',[{'owner':'local'},{'dirty':False},{'active_run':'11:1'},
    {'active_run':'10:2'},{'session_source_commit':'a'*40},{'retention_ok':False},{'fill_alert_queue_ok':False}])
def test_checkpoint_binding(change):
    meta,*other=proof()
    assert ev.matching_owner(meta,*other)
    meta.update(change)
    assert not ev.matching_owner(meta,*other)


@pytest.mark.parametrize('index,value',[(3,None),(3,NOW),(5,NOW-timedelta(minutes=13)),(5,NOW+timedelta(minutes=3))])
def test_bad_active_job_or_checkpoint(index,value):
    args=list(proof())
    args[index]=value
    assert not ev.matching_owner(*args)


@pytest.fixture
def eventfile(tmp_path,monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls,tz=None): return NOW
    monkeypatch.setattr(w,'datetime', Clock)
    event=tmp_path/'event.json'
    monkeypatch.setenv('GITHUB_EVENT_PATH',str(event))
    monkeypatch.setenv('PAPER_ENABLED','true')
    monkeypatch.setattr(notice,'enqueue',lambda codes:False)
    rows=runs()
    monkeypatch.setattr(w,'api',lookup(rows))
    def install(**kw):
        event.write_text(json.dumps({'workflow_run':dict(rows[1],**kw)}))
    install()
    return install


@pytest.mark.parametrize('outcome',['failure','timed_out','action_required','startup_failure','stale','other'])
def test_real_failure_alerts_without_waiting_for_snapshot(eventfile,outcome,monkeypatch,capsys):
    eventfile(conclusion=outcome)
    monkeypatch.setenv('PAPER_ENABLED','false')
    monkeypatch.setattr(w,'api',lambda path:pytest.fail('no need to wait on API'))
    assert w.main()==1
    assert 'paper_workflow_failed_or_interrupted' in capsys.readouterr().out


def test_unavailable_api_does_not_clear_a_cancellation(eventfile,monkeypatch,capsys):
    def unavailable(path): raise RuntimeError('secret text')
    monkeypatch.setattr(w,'api',unavailable)
    assert w.main()==1
    assert 'secret text' not in capsys.readouterr().out


@pytest.mark.parametrize('issue',[None,'private_checkpoint_stale','uncertain_orders_require_review',
    'private_execution_totals_failed','private_ledger_integrity_failed','private_runtime_errors_detected'])
def test_duplicate_still_checks_ledger(eventfile,issue,monkeypatch,capsys):
    seen=[]
    def inspect(now,close,*,duplicate):
        seen.append(duplicate)
        return [issue] if issue else []
    monkeypatch.setattr(w,'inspect_private',inspect)
    assert w.main()==int(bool(issue))
    assert seen==[proof()[1]]
    assert (issue or 'verified superseded') in capsys.readouterr().out


@pytest.fixture
def ledger():
    db=sqlite3.connect(':memory:')
    db.executescript(SCHEMA)
    db.execute("""INSERT INTO orders(id,ts,trade_date,code,side,qty,price,order_type,
        odno,status,filled_qty,avg_fill_price) VALUES(1,?,'20260210','000001','BUY',5,
        100,'LIMIT','A','PARTIAL',3,99)""",(stamp(-60),))
    db.executemany("""INSERT INTO executions(ts,trade_date,order_id,odno,code,side,qty,price)
        VALUES(?,'20260210',1,'A','000001','BUY',?,?)""",[(stamp(-50),2,100),(stamp(-14),1,97)])
    yield db
    db.close()


@pytest.mark.parametrize('status',['PARTIAL','CANCELLED','EXPIRED'])
def test_partial_fill_and_normal_cancel(ledger,status):
    ledger.execute('UPDATE orders SET status=?',(status,))
    ledger.execute('PRAGMA query_only=ON')
    assert ev.ledger_alerts(ledger,NOW)==[]


@pytest.mark.parametrize('mutation',[
    "UPDATE orders SET filled_qty=4", "UPDATE orders SET qty=2","UPDATE orders SET status='FILLED'",
    "UPDATE orders SET status='REJECTED'","UPDATE orders SET avg_fill_price=99.5",
    "UPDATE executions SET odno='B'","UPDATE executions SET code='000002'",
    "UPDATE executions SET trade_date='20260209'","UPDATE executions SET side='SELL'",
    "UPDATE executions SET price=0","UPDATE executions SET price=101",
    "UPDATE executions SET qty=0","UPDATE executions SET order_id=NULL",
    "DELETE FROM executions","DROP TABLE executions","DROP TABLE orders"])
def test_bad_receipts_require_review(ledger,mutation):
    ledger.execute(mutation)
    assert ev.ledger_alerts(ledger,NOW)


def test_order_failure_and_delayed_submission(ledger):
    ledger.execute('DELETE FROM executions')
    ledger.execute("UPDATE orders SET filled_qty=0,avg_fill_price=0, status='REJECTED'")
    assert ev.ledger_alerts(ledger,NOW)==['private_order_rejection']
    ledger.execute("UPDATE orders SET status='PENDING_SUBMIT'")
    assert not ev.ledger_alerts(ledger,NOW)
    assert ev.ledger_alerts(ledger,NOW+timedelta(seconds=61))==['private_submission_unconfirmed']


def test_no_storage_or_error_exemptions_on_exit():
    assert w.assess(dict(owner='github',retention_ok=False),NOW,NOW,NOW,None)==['private_retention_failed']
    assert w.assess(dict(owner='github',dirty=False),NOW,NOW,NOW,None,recent_errors=1)==['private_runtime_errors_detected']


def test_faster_probes_without_repeated_downloads():
    stamps=iter([0,60,120,360,420,420])
    tips=iter(['a','a','b','b','b'])
    calls=[]
    f=loop.on_change(lambda:calls.append(1) or 0,tip=lambda:next(tips),clock=lambda:next(stamps))
    for _ in range(5): assert f()==0
    assert len(calls)==3
    assert loop.on_change(lambda:1,tip=lambda:1/0)()==1


def test_private_notice_failure_preserves_public_alarm(monkeypatch,capsys):
    def unavailable(codes): raise RuntimeError('secret text')
    monkeypatch.setattr(notice,'enqueue',unavailable)
    assert notice.alarm(['private_execution_identity_failed','secret text'])==1
    text=capsys.readouterr().out
    assert 'secret text' not in text and 'private_execution_identity_failed' in text and 'private_notice_not_confirmed' in text


def test_private_route_and_minimum_data(monkeypatch,tmp_path):
    for name,value in {'GITHUB_ACTIONS':'true','GITHUB_REPOSITORY':w.PUBLIC_REPO,'GITHUB_REF':'refs/heads/main',
        'GITHUB_WORKFLOW':'Independent paper health watch','GITHUB_RUN_ID':'42','GITHUB_RUN_ATTEMPT':'1',
        'RUNNER_TEMP':str(tmp_path),'STATE_DEPLOY_KEY':'dummy','STATE_KNOWN_HOSTS':'dummy','VERIFY_ONLY':'false'}.items():
        monkeypatch.setenv(name,value)
    pushes=[]
    def git(dest,*args):
        if args[0]=='clone': Path(args[-1]).mkdir()
        if args[0]=='push':
            assert args==('push','origin','HEAD:refs/heads/monitor-notices')
            pushes.append(json.loads((dest/'incident.json').read_text()))
    monkeypatch.setattr(notice,'git',git)
    assert notice.enqueue(['private_execution_identity_failed','arbitrary broker message'])
    assert pushes==[dict(version=1,run=42,attempt=1,categories=['execution'])]
    monkeypatch.setenv('GITHUB_REF','refs/heads/other')
    assert not notice.enqueue(['private_runtime_errors_detected'])
    assert len(pushes)==1


@pytest.mark.parametrize('change',[
    'ok','re-enabled','different-receipt','new-state','missing','changed-time','dirty',
    'failed-audit','unresolved','open-position','broker-position','same-day','no-balance',
    'wrong-workflow','midday','wrong-close'])
def test_only_receipted_clean_pause_waives_a_missing_session(ledger,change):
    day='2026-02-09'
    last=dict(segment='pm',trade_date=day,finished_at=day+'T15:51:00+09:00')
    meta=dict(owner='github',dirty=False,active_run=None,active_segment=None,last_completed_session=last,
              last_audit_date=day,last_audit_ok=True,retention_ok=True,fill_alert_queue_ok=True,completed=[day+':pm'])
    wf=dict(id=43,path=ev.PAPER_PATH,name='Domestic paper validation',state='disabled_manually',
            updated_at=day+'T17:28:00+09:00')
    proof=dict(workflow_id=43,disabled_at=wf['updated_at'],checkpoint=SHA,purpose='closed-paper-monitoring')
    checkpoint,now=SHA,NOW
    # TradeRecorder adds qty in its database migration.
    ledger.execute('ALTER TABLE positions ADD COLUMN qty INTEGER')
    if change!='unresolved':
        ledger.execute("UPDATE orders SET status='CANCELLED'")
    if change!='no-balance':
        ledger.execute("""INSERT INTO balances(ts,trade_date,cash,total_equity,holdings_json)
            VALUES(?,'20260209',100,100,?)""",(last['finished_at'],'[{}]' if change=='broker-position' else '[]'))
    if change=='open-position':
        ledger.execute("""INSERT INTO positions(code,entry_date,avg_price,highest_price,qty)
            VALUES('000001','20260209',100,100,1)""")
    if change=='new-state': checkpoint='a'*40
    if change=='wrong-workflow': wf['id']=44
    if change=='re-enabled': wf['state']='active'
    if change=='changed-time': wf['updated_at']=stamp(-500)
    if change=='different-receipt': proof['purpose']='pending'
    if change=='missing': proof={}
    if change=='failed-audit': meta['last_audit_ok']=False
    if change=='dirty': meta['dirty']=True
    if change=='midday': last['segment']='am'
    if change=='wrong-close': meta['last_audit_date']='2026-02-01'
    if change=='same-day': now=datetime(2026,2,9,19,tzinfo=w.KST)
    assert ev.confirmed_pause(ledger,meta,wf,proof,checkpoint,now) is (change=='ok')
