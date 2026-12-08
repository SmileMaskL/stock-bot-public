"""Read-only monitoring. Public output is limited to fixed incident codes."""
import json
import os
from pathlib import Path
import sqlite3
import sys
from datetime import datetime, timedelta, time, timezone
from zoneinfo import ZoneInfo
from urllib.request import Request, urlopen
from contextlib import closing
from github_paper_runner import git, unpack_state, PUBLIC_REPO, STATE_REPO

KST=ZoneInfo('Asia/Seoul')
BAD={'failure','cancelled','timed_out','action_required','startup_failure','stale'}


def queue_snapshot_fills(db_path,key,base,*,active,now=None):
    from fill_alerts import queue_fills,NotificationLedgerAheadError,NotificationLedgerIntegrityError
    try:
        queue_fills(db_path,key,base)
    except NotificationLedgerIntegrityError:
        return ['notification_ledger_integrity_requires_review']
    except NotificationLedgerAheadError as exc:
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

def assess(meta, now, checkpoint_at, heartbeat_at, active_status, recent_errors=0, uncertain_orders=0,
           heartbeat_close=time(15,20), unsettled_orders=0):
    """Pure monitoring rules. No lease release, order, restart or account change."""
    if meta.get('owner')!='github': return ['host_ownership_review']
    if meta.get('fill_alert_queue_ok') is False: return ['private_fill_alert_queue_failed']
    today=now.strftime('%Y-%m-%d')
    done=set(meta.get('completed',[]))
    if meta.get('dirty'):
        if active_status not in ('in_progress','queued','waiting','pending','requested'):
            return ['interrupted_session_requires_reconciliation']
        issues=[]
        if (now-checkpoint_at).total_seconds()>720: issues.append('private_checkpoint_stale')
        # The child intentionally stops trading heartbeats after its configured
        # market close; checkpoints still prove the wrapper remains alive.
        if time(9,10)<=now.time().replace(tzinfo=None)<heartbeat_close:
            if heartbeat_at is None or (now-heartbeat_at).total_seconds()>900:
                issues.append('trading_heartbeat_stale')
        if recent_errors: issues.append('private_runtime_errors_detected')
        if uncertain_orders: issues.append('uncertain_orders_require_review')
        return issues
    if uncertain_orders:
        return ['uncertain_orders_require_review']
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

def inspect_private(now, heartbeat_close=time(15,20)):
    base=Path(os.environ['RUNNER_TEMP'])/'stockbot-watchdog-private'
    base.mkdir(mode=0o700,parents=True,exist_ok=True)
    identity=base/'identity'
    identity.write_text(os.environ['STATE_DEPLOY_KEY'].strip()+'\n',encoding='utf-8')
    identity.chmod(0o600)
    known=base/'known_hosts'; known.write_text(os.environ['STATE_KNOWN_HOSTS'],encoding='utf-8')
    os.environ['GIT_SSH_COMMAND']=f'ssh -i "{identity}" -o IdentitiesOnly=yes -o StrictHostKeyChecking=yes -o UserKnownHostsFile="{known}"'
    state=base/'state'
    git(base,'clone','--depth','1','--single-branch','--branch','runtime-state',f'git@github.com:{STATE_REPO}.git',str(state))
    meta=json.loads((state/'control.json').read_text())
    checkpoint_at=datetime.fromisoformat(git(state,'show','-s','--format=%cI','HEAD').decode().strip())
    status=None
    if meta.get('active_run'):
        run_id=str(meta['active_run']).split(':')[0]
        if not run_id.isdigit(): raise RuntimeError('Invalid session reference')
        status=api('actions/runs/'+run_id)['status']
    data=base/'data'
    unpack_state((state/'ledger.enc').read_bytes(),data,os.environ['STATE_ENCRYPTION_KEY'])
    # Backup delivery for the currently running older runner and missed final notifications.
    queue_issues=queue_snapshot_fills(data/'trades.db',os.environ['STATE_ENCRYPTION_KEY'],base,
        active=bool(meta.get('dirty')) and status=='in_progress',now=now)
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
    with closing(sqlite3.connect((data/'trades.db').as_uri()+'?mode=ro',uri=True)) as db:
        if db.execute('PRAGMA quick_check').fetchone()[0]!='ok':
            return ['private_ledger_integrity_failed']
        errors=0
        for (ts,) in db.execute('SELECT ts FROM errors'):
            dt=datetime.fromisoformat(ts)
            if dt.tzinfo is None: dt=dt.replace(tzinfo=KST)
            if now-timedelta(minutes=20)<=dt<=now: errors+=1
        uncertain=db.execute("SELECT count(*) FROM orders WHERE status='UNCERTAIN'").fetchone()[0]
        unsettled=db.execute("SELECT count(*) FROM orders WHERE status IN ('PENDING_SUBMIT','UNCERTAIN','SUBMITTED','PARTIAL')").fetchone()[0]
    return assess(meta,now,checkpoint_at,heartbeat,status,errors,uncertain,heartbeat_close,unsettled)

def main():
    try:
        event=json.loads(Path(os.environ['GITHUB_EVENT_PATH']).read_text())
        if event.get('inputs',{}).get('test_alert') in (True,'true'):
            print('NOTIFICATION TEST: no broker calls, no orders, no state changes.')
            return 1
        completed=event.get('workflow_run',{})
        if completed.get('conclusion') in BAD:
            print('HEALTH_ALERT: paper_workflow_failed_or_interrupted')
            return 1
        if os.getenv('PAPER_ENABLED')!='true':
            print('Monitoring: paper trading intentionally disabled.')
            return 0
        now=datetime.now(KST)
        from config import load_config, parse_hhmm
        from risk_manager import RiskManager
        cfg=load_config(Path(__file__).with_name('config.yaml'))
        calendar=RiskManager(cfg.risk,cfg.market,None)
        if not calendar.is_trading_day(now.date()) or not time(8,55)<=now.time().replace(tzinfo=None)<=time(16,20):
            # A completed failure above is still alerted outside market hours.
            print('Monitoring: outside expected trading window.')
            return 0
        issues=inspect_private(now,parse_hhmm(cfg.market['close_time']))
        if issues:
            print('HEALTH_ALERT: '+','.join(issues))
            return 1
        print('Monitoring: expected session and private state checks passed.')
        return 0
    except Exception:
        print('HEALTH_ALERT: monitoring_could_not_verify_private_state')
        return 1

if __name__=='__main__':
    raise SystemExit(main())
