"""Read-only monitoring. Public output is limited to fixed incident codes."""
import json
import math
import os
import re
from pathlib import Path
import sqlite3
import sys
from datetime import datetime, timedelta, time, timezone
from zoneinfo import ZoneInfo
from urllib.request import Request, urlopen
from contextlib import closing
from github_paper_runner import git, unpack_state, PUBLIC_REPO, STATE_REPO
from monitor_evidence import MISSING, confirmed_pause, ledger_alerts, matching_owner, replaced_schedule
from monitor_notice import BRANCH, alarm, ssh_identity

KST=ZoneInfo('Asia/Seoul')
BAD={'failure','cancelled','timed_out','action_required','startup_failure','stale'}
STARTUP_HEARTBEAT_GRACE_SECONDS=420  # first five-minute snapshot plus bounded setup allowance
PROTECTED_IDLE_CHECKPOINT='protected_idle_checkpoint_verified'
PROTECTED_IDLE_STARTUP_PENDING='protected_idle_startup_pending'
LEGACY_PROTECTED_STARTUP_SECONDS=720
# Compatibility only for the already-running child with the known early
# capital-halt return. A newer source must never hide a heartbeat regression.
LEGACY_PROTECTED_IDLE_SOURCES=frozenset({'d70ba2273fa6fab3d79da7e5dff3a132cb47b169'})


def queue_snapshot_fills(db_path,key,base,*,active,now=None,diagnostics=None):
    from fill_alerts import queue_fills,NotificationLedgerAheadError,NotificationLedgerIntegrityError
    try:
        queue_fills(db_path,key,base)
    except NotificationLedgerIntegrityError:
        return ['notification_ledger_integrity_requires_review']
    except NotificationLedgerAheadError as exc:
        if diagnostics is not None:
            diagnostics['cursor_ahead']=True
        # The live runner can deliver a fill before its next five-minute DB
        # checkpoint. Never rewind the cursor or mistake a fresh snapshot for
        # the authoritative live DB. assess still checks age/interruption.
        if not active:
            return ['notification_cursor_ahead_of_closed_ledger']
        try:
            advanced=datetime.fromisoformat(exc.cursor_advanced_at)
            if advanced.tzinfo is None:
                raise ValueError('Unzoned cursor timestamp')
            age=((now or datetime.now(KST))-advanced).total_seconds()
            if 0<=age<=720:
                return []
        except (AttributeError,TypeError,ValueError):
            pass
        return ['notification_cursor_checkpoint_gap_requires_review']
    except Exception:
        return ['private_fill_alert_queue_failed']
    return []

def api(path):
    request=Request('https://api.github.com/repos/'+PUBLIC_REPO+'/'+path,
                    headers={'Authorization':'Bearer '+os.environ['GH_TOKEN'],
                             'Accept':'application/vnd.github+json','User-Agent':'paper-health-monitor'})
    with urlopen(request,timeout=30) as response:
        return json.load(response)

def active_job_started_at(meta, run):
    """Read immutable start evidence for this exact run attempt and segment."""
    reference=meta.get('active_run')
    if not isinstance(reference,str) or not re.fullmatch(r'[1-9]\d*:[1-9]\d*',reference):
        return None
    run_id,attempt=map(int,reference.split(':'))
    name={'am':'morning','pm':'afternoon'}.get(meta.get('active_segment'))
    if (not name or not isinstance(run,dict) or type(run.get('id')) is not int
            or run['id']!=run_id or type(run.get('run_attempt')) is not int
            or run['run_attempt']!=attempt or run.get('status')!='in_progress'
            or not isinstance(meta.get('session_source_commit'),str)
            or not meta['session_source_commit']
            or run.get('head_sha')!=meta['session_source_commit']):
        return None
    try:
        result=api(f'actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100')
        jobs=result.get('jobs')
        if not isinstance(jobs,list) or type(result.get('total_count')) is not int or result['total_count']!=len(jobs):
            return None
        matches=[job for job in jobs if isinstance(job,dict) and job.get('name')==name]
        if len(matches)!=1:
            return None
        job=matches[0]
        if (job.get('run_id')!=run_id or job.get('status')!='in_progress'
                or job.get('head_sha')!=run['head_sha']):
            return None
        start=datetime.fromisoformat(job['started_at'])
        return start if start.tzinfo is not None else None
    except Exception:
        # Missing or unverifiable metadata never grants a heartbeat exemption.
        return None


def startup_heartbeat_grace(now, checkpoint_at, heartbeat_at, active_status, started_at):
    if active_status!='in_progress' or not isinstance(started_at,datetime) or started_at.tzinfo is None:
        return False
    return (0<=(now-started_at).total_seconds()<=STARTUP_HEARTBEAT_GRACE_SECONDS
            and started_at<=checkpoint_at<=now
            and (heartbeat_at is None or heartbeat_at<started_at))


def protected_idle_checkpoint(db, meta, now, checkpoint_at, started_at):
    """Narrow degraded liveness evidence, never a normal trading heartbeat.

    Older children return before heartbeat logging when capital protection
    halts entry. Their fresh flat-account snapshots can prove protected idle
    activity, but only within the same 15-minute freshness bound.
    """
    return _protected_idle_evidence(db,meta,now,checkpoint_at,started_at,minimum_current=2)


def protected_idle_startup_pending(db, meta, now, checkpoint_at, started_at):
    """Bounded legacy handoff only; one snapshot is not proof of progress."""
    try:
        if (not isinstance(started_at,datetime) or started_at.tzinfo is None
                or not 0<=(now-started_at).total_seconds()<=LEGACY_PROTECTED_STARTUP_SECONDS):
            return False
    except (TypeError,ValueError,OverflowError):
        return False
    return _protected_idle_evidence(db,meta,now,checkpoint_at,started_at,minimum_current=1)


def _protected_idle_evidence(db, meta, now, checkpoint_at, started_at, *, minimum_current):
    try:
        if (meta.get('owner')!='github' or meta.get('dirty') is not True
                or meta.get('session_source_commit') not in LEGACY_PROTECTED_IDLE_SOURCES
                or not isinstance(started_at,datetime) or started_at.tzinfo is None
                or not started_at<=checkpoint_at<=now
                or started_at.astimezone(KST).date()!=now.astimezone(KST).date()):
            return False
        stored=dict(db.execute("SELECT key,value FROM meta WHERE key IN "
            "('runtime_features_v1','capital_policy_v1','capital_drawdown_halt_v1','capital_policy_start_halt_v1')"))
        runtime=json.loads(stored.get('runtime_features_v1','null'))
        policy=json.loads(stored.get('capital_policy_v1','null'))
        if (not isinstance(runtime,dict) or type(runtime.get('schema')) is not int or runtime['schema']!=1
                or runtime.get('mode')!='virtual' or runtime.get('capital_protection_configured') is not True
                or not isinstance(meta.get('session_source_commit'),str) or not meta['session_source_commit']
                or runtime.get('source_commit')!=meta['session_source_commit']
                or not isinstance(policy,dict) or policy.get('enabled') is not True):
            return False
        from capital_guard import validate
        validate(policy)
        halt_key={'historical':'capital_drawdown_halt_v1','policy_start':'capital_policy_start_halt_v1'}.get(
            policy.get('peak_scope','historical'))
        halt=stored.get(halt_key)
        if not isinstance(halt,str) or not halt.strip():
            return False
        day=now.astimezone(KST).strftime('%Y%m%d')
        daily=db.execute('SELECT kill_switch,kill_reason FROM daily_state WHERE trade_date=?',(day,)).fetchone()
        if not daily or daily[0]!=1 or daily[1]!=halt:
            return False
        initialized=datetime.fromisoformat(runtime['observed_at'])
        balances=db.execute('SELECT ts,trade_date,cash,total_equity,holdings_json FROM balances ORDER BY id DESC LIMIT 2').fetchall()
        if (len(balances)!=2 or initialized.tzinfo is None
                or not started_at<=initialized<=checkpoint_at<=now):
            return False
        observed_times=[]
        for balance in balances:
            observed=datetime.fromisoformat(balance[0])
            if (observed.tzinfo is None or not observed<=checkpoint_at<=now
                    or observed.astimezone(KST).strftime('%Y%m%d')!=day or balance[1]!=day
                    or (now-observed).total_seconds()>900
                    or any(isinstance(value,bool) or not isinstance(value,(int,float)) or not math.isfinite(value)
                           for value in (balance[2],balance[3]))
                    or balance[2]<0 or balance[3]<=0 or json.loads(balance[4])!=[]):
                return False
            observed_times.append(observed)
        if observed_times[1]>=observed_times[0]:
            return False
        if sum(observed>=initialized for observed in observed_times)<minimum_current:
            return False
        # Missing, malformed or ambiguous ledger state must not be interpreted
        # as flat. Historical terminal orders remain untouched.
        if any(type(row[0]) is not int or row[0]!=0 for row in db.execute('SELECT qty FROM positions')):
            return False
        terminal={'FILLED','CANCELLED','EXPIRED','REJECTED'}
        if any(row[0] not in terminal for row in db.execute('SELECT status FROM orders')):
            return False
        return True
    except Exception:
        return False


def assess(meta, now, checkpoint_at, heartbeat_at, active_status, recent_errors=0, uncertain_orders=0,
           heartbeat_close=time(15,20), unsettled_orders=0, active_started_at=None):
    """Pure monitoring rules. No lease release, order, restart or account change."""
    if meta.get('owner')!='github': return ['host_ownership_review']
    if meta.get('fill_alert_queue_ok') is False: return ['private_fill_alert_queue_failed']
    if meta.get('retention_ok') is False: return ['private_retention_failed']
    today=now.strftime('%Y-%m-%d')
    done=set(meta.get('completed',[]))
    if meta.get('dirty'):
        if active_status not in ('in_progress','queued','waiting','pending','requested'):
            return ['interrupted_session_requires_reconciliation']
        issues=[]
        if not -60 <= (now-checkpoint_at).total_seconds() <= 720: issues.append('private_checkpoint_stale')
        # The child intentionally stops trading heartbeats after its configured
        # market close; checkpoints still prove the wrapper remains alive.
        if time(9,10)<=now.time().replace(tzinfo=None)<heartbeat_close:
            if heartbeat_at is None or (now-heartbeat_at).total_seconds()>900:
                # The ownership-only checkpoint precedes the child's first
                # five-minute snapshot. Bound this grace to the verified job
                # start, never to a checkpoint that keeps refreshing forever.
                if not startup_heartbeat_grace(now,checkpoint_at,heartbeat_at,active_status,active_started_at):
                    issues.append('trading_heartbeat_stale')
        if recent_errors: issues.append('private_runtime_errors_detected')
        if uncertain_orders: issues.append('uncertain_orders_require_review')
        return issues
    if uncertain_orders or recent_errors:
        return (['uncertain_orders_require_review'] if uncertain_orders else []) + (
            ['private_runtime_errors_detected'] if recent_errors else [])
    if unsettled_orders and f'{today}:pm' in done:
        return ['unsettled_orders_after_session']
    if meta.get('last_audit_date')==today and meta.get('last_audit_ok') is False:
        return ['private_daily_audit_failed']
    clock=now.time().replace(tzinfo=None)
    if time(9,10)<=clock<time(12) and f'{today}:am' not in done:
        return ['morning_session_not_started']
    if time(12,15)<=clock<time(15,50) and f'{today}:pm' not in done:
        return ['afternoon_session_not_started']
    if clock>=time(16,10) and f'{today}:pm' not in done:
        return ['daily_session_not_completed']
    return []

def inspect_private(now, heartbeat_close=time(15,20), *, duplicate=None):
    base=Path(os.environ['RUNNER_TEMP'])/'stockbot-watchdog-private'
    ssh_identity(base)
    state=base/'state'
    git(base,'clone','--depth','1','--single-branch','--branch','runtime-state',f'git@github.com:{STATE_REPO}.git',str(state))
    meta=json.loads((state/'control.json').read_text())
    checkpoint_at=datetime.fromisoformat(git(state,'show','-s','--format=%cI','HEAD').decode().strip())
    status=None
    run=None
    if meta.get('active_run'):
        run_id=str(meta['active_run']).split(':')[0]
        if not run_id.isdigit(): raise RuntimeError('Invalid session reference')
        run=api('actions/runs/'+run_id)
        status=run['status']
    data=base/'data'
    if duplicate is not None:
        started=active_job_started_at(meta,run)
        if not matching_owner(meta,duplicate,run,started,now,checkpoint_at):
            return ['paper_workflow_failed_or_interrupted']
    try:
        unpack_state((state/'ledger.enc').read_bytes(),data,os.environ['STATE_ENCRYPTION_KEY'])
    except Exception:
        return ['private_checkpoint_unavailable']
    with closing(sqlite3.connect((data/'trades.db').as_uri()+'?mode=ro',uri=True)) as db:
        db.execute('PRAGMA trusted_schema=OFF')
        db.execute('PRAGMA query_only=ON')
        discrepancies=ledger_alerts(db,now)
        if discrepancies:
            return discrepancies
    # Backup delivery for the currently running older runner and missed final notifications.
    queue_diagnostics={}
    queue_issues=queue_snapshot_fills(data/'trades.db',os.environ['STATE_ENCRYPTION_KEY'],base,
        active=bool(meta.get('dirty')) and status=='in_progress',now=now,diagnostics=queue_diagnostics)
    if queue_issues:
        return queue_issues
    heartbeat=None
    log=data/'logs'/f'bot_{now:%Y%m%d}.log'
    if log.exists():
        lines=log.read_text(encoding='utf-8',errors='replace').splitlines()
        starts=[i for i,l in enumerate(lines) if '자동매매 봇 시작' in l]
        latest=lines[starts[-1]:] if starts else []
        beats=[l for l in latest if '[상태 정상]' in l]
        if beats:
            heartbeat=datetime.strptime(beats[-1][:19],'%Y-%m-%d %H:%M:%S').replace(tzinfo=ZoneInfo(meta.get('log_timezone','UTC')))
    started_at=None
    if (meta.get('dirty') and status=='in_progress'
            and time(9,10)<=now.time().replace(tzinfo=None)<heartbeat_close
            and (heartbeat is None or (now-heartbeat).total_seconds()>900)):
        started_at=active_job_started_at(meta,run)
    with closing(sqlite3.connect((data/'trades.db').as_uri()+'?mode=ro',uri=True)) as db:
        errors=0
        reconciliation_error=False
        for ts,source in db.execute('SELECT ts,source FROM errors'):
            dt=datetime.fromisoformat(ts)
            if dt.tzinfo is None: dt=dt.replace(tzinfo=KST)
            if now-timedelta(minutes=20)<=dt<=now+timedelta(seconds=60):
                errors+=1
                reconciliation_error |= source in ('reconcile_integrity','reconcile','order_totals')
        uncertain=db.execute("SELECT count(*) FROM orders WHERE status='UNCERTAIN'").fetchone()[0]
        unsettled=db.execute("SELECT count(*) FROM orders WHERE status IN ('PENDING_SUBMIT','UNCERTAIN','SUBMITTED','PARTIAL')").fetchone()[0]
        issues=assess(meta,now,checkpoint_at,heartbeat,status,errors,uncertain,heartbeat_close,unsettled,
                      active_started_at=started_at)
        if reconciliation_error:
            issues.append('private_reconciliation_error')
        # Never waive an interrupted, dirty, stale, failed or ambiguous session.
        # Manual disablement alone is not an approval. Any state change breaks
        # the receipt, as does reactivation or a later disable operation.
        if len(issues)==1 and issues[0] in MISSING and not unsettled:
            workflow=api('actions/workflows/paper.yml')
            if workflow.get('state')=='disabled_manually':
                folder=base/'monitor-proof'
                git(base,'clone','--depth','1','--single-branch','--branch',BRANCH,
                    f'git@github.com:{STATE_REPO}.git',str(folder))
                proof=folder/'pause.json'
                if proof.is_file() and not proof.is_symlink() and proof.stat().st_size<=512:
                    revision=git(state,'rev-parse','HEAD').decode('ascii').strip()
                    if confirmed_pause(db,meta,workflow,json.loads(proof.read_text('utf-8')),revision,now):
                        print('Monitoring: authorized pause and closed checkpoint verified.')
                        return []
        if issues==['trading_heartbeat_stale'] and not queue_diagnostics.get('cursor_ahead'):
            if protected_idle_checkpoint(db,meta,now,checkpoint_at,started_at):
                return [PROTECTED_IDLE_CHECKPOINT]
            if protected_idle_startup_pending(db,meta,now,checkpoint_at,started_at):
                return [PROTECTED_IDLE_STARTUP_PENDING]
        return issues

def session_diagnostic(now):
    """Classify the latest visible scheduled run. Never clear a missing-session alarm."""
    unknown = 'schedule_evidence_unavailable'
    try:
        day = now.astimezone(KST).date()
        since = datetime.combine(day, time.min, tzinfo=KST).astimezone(timezone.utc)
        path = ('actions/workflows/paper.yml/runs?branch=main&event=schedule&per_page=100'
                + '&created=%3E%3D' + since.strftime('%Y-%m-%dT%H:%M:%SZ'))
        page = api(path)
        rows = page['workflow_runs']
        total = page['total_count']
        if not isinstance(rows, list) or type(total) is not int or len(rows) != total or total > 100:
            return unknown
        states = set()
        for row in rows:
            created = datetime.fromisoformat(row['created_at'])
            if created.tzinfo is None or created > now:
                return unknown
            if created.astimezone(KST).date() != day:
                continue
            if (row.get('repository', {}).get('full_name') != PUBLIC_REPO
                    or row.get('head_branch') != 'main' or row.get('event') != 'schedule'
                    or row.get('path') != '.github/workflows/paper.yml'):
                return unknown
            states.add(row['status'])
        if 'in_progress' in states:
            return 'scheduled_run_active_without_session'
        if states.intersection({'pending', 'waiting', 'queued', 'requested'}):
            return 'scheduled_run_waiting'
        if states and states <= {'completed'}:
            return 'scheduled_run_ended_without_session'
        if not states:
            return 'no_scheduled_run_visible_today'
    except Exception:
        pass
    return unknown


def main():
    try:
        event=json.loads(Path(os.environ['GITHUB_EVENT_PATH']).read_text())
        if event.get('inputs',{}).get('test_alert') in (True,'true'):
            print('NOTIFICATION TEST: no broker calls, no orders, no state changes.')
            return 1
        completed=event.get('workflow_run',{})
        duplicate=None
        now=datetime.now(KST)
        if completed.get('conclusion') in BAD:
            duplicate=replaced_schedule(completed,now,api)
            if duplicate is None:
                return alarm(['paper_workflow_failed_or_interrupted'])
        elif 'workflow_run' in event and completed.get('conclusion') not in ('success','skipped'):
            return alarm(['paper_workflow_failed_or_interrupted'])
        if os.getenv('PAPER_ENABLED')!='true':
            if duplicate:
                return alarm(['paper_workflow_failed_or_interrupted'])
            print('Monitoring: paper trading intentionally disabled.')
            return 0
        from config import load_config, parse_hhmm
        from risk_manager import RiskManager
        cfg=load_config(Path(__file__).with_name('config.yaml'))
        calendar=RiskManager(cfg.risk,cfg.market,None)
        if not calendar.is_trading_day(now.date()) or not time(8,55)<=now.time().replace(tzinfo=None)<=time(16,20):
            if duplicate:
                return alarm(['paper_workflow_failed_or_interrupted'])
            # A completed failure above is still alerted outside market hours.
            print('Monitoring: outside expected trading window.')
            return 0
        opts={'duplicate':duplicate} if duplicate else {}
        issues=inspect_private(now,parse_hhmm(cfg.market['close_time']),**opts)
        if any(issue in MISSING for issue in issues):
            print('SESSION_DIAGNOSTIC: ' + session_diagnostic(now))
        if duplicate:
            if issues:
                return alarm(issues)
            print('Monitoring: verified superseded pending schedule; active session and checkpoint healthy.')
            return 0
        if issues==[PROTECTED_IDLE_CHECKPOINT]:
            print('MONITORING_DEGRADED: protected_idle_checkpoint_verified; regular trading heartbeat unavailable.')
            return 0
        if issues==[PROTECTED_IDLE_STARTUP_PENDING]:
            print('MONITORING_DEGRADED: protected_idle_startup_pending; awaiting second current-session snapshot, regular trading heartbeat unavailable.')
            return 0
        if issues:
            return alarm(issues)
        print('Monitoring: expected session and private state checks passed.')
        return 0
    except Exception:
        return alarm(['monitoring_could_not_verify_private_state'])

if __name__=='__main__':
    raise SystemExit(main())
