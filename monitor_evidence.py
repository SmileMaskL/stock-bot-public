"""Read-only checks for the monitor. Never submit orders or change the ledger."""
from datetime import datetime, timedelta
import math
import re
import sqlite3

from github_paper_runner import KST, PUBLIC_REPO

PAPER_PATH = '.github/workflows/paper.yml'


def _stamp(value):
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        raise ValueError('missing timezone')
    return dt.astimezone(KST)


def _same_source(row, event):
    return (row.get('repository', {}).get('full_name') == PUBLIC_REPO
            and row.get('head_repository', {}).get('full_name') == PUBLIC_REPO
            and row.get('head_branch') == 'main' and row.get('path') == PAPER_PATH
            and type(row.get('workflow_id')) is int and row['workflow_id'] == event['workflow_id']
            and row['head_sha'] == event['head_sha']
            and type(row.get('id')) is int and row['id'] > 0
            and type(row.get('run_attempt')) is int and row['run_attempt'] == 1)


def replaced_schedule(event, now, api):
    """Require proof of a never-started automatic retry and its replacement.

    A run_started_at is assigned even to pending runs. Bind the exact attempt
    and require zero jobs. A second check inside inspect_private must also
    bind the live owner and verify the checkpoint. Missing evidence alerts.
    """
    try:
        if not (event.get('conclusion') == 'cancelled' and event.get('status') == 'completed'
                and event.get('event') == 'schedule' and _same_source(event, event)
                and re.fullmatch('[0-9a-f]{40}', event['head_sha'])):
            return None
        ident = event['id']
        created = _stamp(event['created_at'])
        ended = _stamp(event['updated_at'])
        if not (created.date() == ended.date() == now.astimezone(KST).date()
                and created < ended <= now and now-ended <= timedelta(minutes=15)):
            return None
        jobs = api(f'actions/runs/{ident}/attempts/1/jobs?per_page=100')
        if type(jobs.get('total_count')) is not int or jobs['total_count'] != 0 or jobs.get('jobs') != []:
            return None
        page = api('actions/workflows/paper.yml/runs?branch=main&per_page=100')
        rows = page['workflow_runs']
        if (not isinstance(rows, list) or type(page['total_count']) is not int
                or len(rows) != min(page['total_count'], 100)
                or len(set(r['id'] for r in rows)) != len(rows)):
            return None
        cancelled = [r for r in rows if r['id'] == ident]
        if len(cancelled) != 1 or not _same_source(cancelled[0], event):
            return None
        if any(cancelled[0][k] != event[k] for k in ('status','event','conclusion','created_at','updated_at')):
            return None
        # Only the scripted schedule of the same revision can replace a retry.
        successors = [r for r in rows if r['id'] > ident and r['event'] == 'schedule'
                      and r['status'] in ('pending', 'queued', 'requested', 'waiting')
                      and r.get('conclusion') is None and _same_source(r, event)
                      and created < _stamp(r['created_at']) <= ended
                      and ended - _stamp(r['created_at']) <= timedelta(seconds=15)]
        owners = [r for r in rows if r['status'] == 'in_progress']
        if len(successors) != 1 or len(owners) != 1:
            return None
        owner = owners[0]
        if (not _same_source(owner, event) or owner['id'] >= ident or owner.get('conclusion') is not None
                or owner['event'] not in ('schedule','workflow_dispatch')
                or not _stamp(owner['created_at']) <= created
                or _stamp(owner['created_at']).date() != created.date()):
            return None
        return f"{owner['id']}:1", event['head_sha'], ended
    except Exception:
        return None


def matching_owner(meta, expected, run, started, now, checkpoint):
    lease, source, ended = expected
    return (meta.get('owner') == 'github' and meta.get('dirty') is True
            and meta.get('active_run') == lease and meta.get('session_source_commit') == source
            and meta.get('retention_ok') is True and meta.get('fill_alert_queue_ok') is True
            and run is not None and run.get('path') == PAPER_PATH
            and run.get('head_branch') == 'main' and run.get('head_sha') == source
            and run.get('repository', {}).get('full_name') == PUBLIC_REPO
            and run.get('status') == 'in_progress' and run.get('conclusion') is None
            and f"{run.get('id')}:{run.get('run_attempt')}" == lease
            and started is not None and started <= ended and started <= checkpoint
            and -timedelta(seconds=60) <= now-checkpoint <= timedelta(minutes=12))


def _positive(price):
    return type(price) in (int, float) and math.isfinite(price) and price > 0


MISSING = {'morning_session_not_started', 'afternoon_session_not_started', 'daily_session_not_completed'}


def confirmed_pause(db, meta, workflow, receipt, state_sha, now):
    """A manually paused, closed ledger must match an explicit private receipt."""
    try:
        last = meta['last_completed_session']
        day = last['trade_date']
        end = _stamp(last['finished_at'])
        disabled = _stamp(workflow['updated_at'])
        if not (workflow['state']=='disabled_manually' and workflow['path']==PAPER_PATH
                and workflow['name']=='Domestic paper validation'
                and type(workflow['id']) is int and workflow['id']>0
                and type(receipt.get('workflow_id')) is int
                and re.fullmatch('[a-f0-9]{40}', state_sha)
                and receipt=={'workflow_id':workflow['id'],'disabled_at':workflow['updated_at'],
                              'checkpoint':state_sha,'purpose':'closed-paper-monitoring'}
                and meta['owner']=='github' and meta['dirty'] is False
                and meta['active_run'] is None and meta['active_segment'] is None
                and meta['last_audit_ok'] is True and meta['last_audit_date']==day
                and meta['retention_ok'] is True and meta['fill_alert_queue_ok'] is True
                and last['segment']=='pm' and meta['completed'].count(day+':pm')==1
                and end.date().isoformat()==day and end.hour*60+end.minute>=15*60+45
                and end<=disabled<=now and end.date()<now.astimezone(KST).date()):
            return False
        if db.execute("SELECT 1 FROM orders WHERE status NOT IN ('FILLED','CANCELLED','EXPIRED','REJECTED') LIMIT 1").fetchone():
            return False
        if db.execute("SELECT 1 FROM positions WHERE qty IS NULL OR qty!=0 LIMIT 1").fetchone():
            return False
        balance = db.execute('SELECT trade_date,holdings_json FROM balances ORDER BY id DESC LIMIT 1').fetchone()
        import json
        return bool(balance and balance[0]==day.replace('-','') and json.loads(balance[1])==[])
    except (AttributeError, KeyError, TypeError, ValueError, sqlite3.Error):
        return False


def ledger_alerts(db, now):
    """Detect journal/receipt discrepancies without trusting any free-form text."""
    try:
        if (db.execute('PRAGMA integrity_check').fetchall() != [('ok',)]
                or db.execute('PRAGMA foreign_key_check').fetchone() is not None):
            return ['private_ledger_integrity_failed']
        issues = set()
        day = now.astimezone(KST).strftime('%Y%m%d')
        orders = {}
        identities = set()
        for row in db.execute('SELECT id,trade_date,code,side,odno,status,qty,filled_qty,avg_fill_price,ts,updated_ts FROM orders'):
            oid, date, code, side, number, status, qty, filled, avg, ts, updated = row
            if (type(oid) is not int or oid <= 0 or oid in orders or not code or not date
                    or side not in ('BUY','SELL') or type(qty) is not int or qty <= 0
                    or type(filled) is not int or not 0 <= filled <= qty
                    or status not in ('PENDING_SUBMIT','UNCERTAIN','SUBMITTED','PARTIAL','FILLED',
                                      'REJECTED','CANCELLED','EXPIRED')
                    or (filled and (not _positive(avg) or not number))
                    or (status == 'FILLED' and filled != qty)
                    or (status == 'REJECTED' and filled != 0)
                    or (status == 'PARTIAL' and filled == 0)):
                return ['private_order_integrity_failed']
            if number:
                if (date,number) in identities:
                    return ['private_order_integrity_failed']
                identities.add((date,number))
            if status == 'REJECTED' and date == day:
                issues.add('private_order_rejection')
            if status == 'PENDING_SUBMIT' and now - _stamp(ts) > timedelta(seconds=120):
                issues.add('private_submission_unconfirmed')
            if status in ('SUBMITTED','PARTIAL','PENDING_SUBMIT') and date < day:
                issues.add('private_unresolved_prior_order')
            # An execution and its aggregate commit together. The subsequent
            # terminal-status update may appear in the next snapshot.
            if status in ('SUBMITTED', 'PARTIAL') and filled == qty and now - _stamp(updated or ts) > timedelta(minutes=2):
                issues.add('private_execution_status_stale')
            orders[oid] = [(date, code, side, number), filled, avg, 0, 0.0]
        for oid,date,code,side,number,qty,price in db.execute(
                'SELECT order_id,trade_date,code,side,odno,qty,price FROM executions'):
            if (type(oid) is not int or oid not in orders
                    or (date,code,side,number) != orders[oid][0] or not number
                    or type(qty) is not int or qty <= 0 or not _positive(price)):
                return ['private_execution_identity_failed']
            orders[oid][3] += qty
            orders[oid][4] += qty*price
        for _,filled,avg,total,amount in orders.values():
            if total != filled or (filled and (not math.isfinite(amount)
                    or not math.isclose(amount, filled*avg, rel_tol=1e-12, abs_tol=1e-5))):
                issues.add('private_execution_totals_failed')
        return sorted(issues)
    except (sqlite3.Error, TypeError, ValueError, OverflowError):
        return ['private_ledger_integrity_failed']
