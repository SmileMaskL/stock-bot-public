"""Bounded paper-validation sessions; private encrypted state, fail-closed handoff.

No account data, broker responses or exception text may reach Actions stdout.
An interrupted/failed session leaves a durable dirty marker and blocks new orders.
"""
from __future__ import annotations
import argparse
import io
import json
import os
from pathlib import Path
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import zipfile
from contextlib import closing
from copy import deepcopy
from datetime import datetime
from zoneinfo import ZoneInfo
from cryptography.fernet import Fernet

KST = ZoneInfo('Asia/Seoul')
ROOT = Path(__file__).resolve().parent
PUBLIC_REPO = 'SmileMaskL/stock-bot-public'
STATE_REPO = 'SmileMaskL/stock-bot'
MAX_BYTES = 100 * 1024 * 1024

def git(folder, *args):
    p = subprocess.run(['git', '-C', str(folder), *args], capture_output=True)
    if p.returncode:
        raise RuntimeError('Private state operation failed')
    return p.stdout

def pack_state(data: Path, key: str) -> bytes:
    """Use SQLite backup API, never copy an active WAL database file directly."""
    with tempfile.TemporaryDirectory() as tmp:
        snapshot = Path(tmp) / 'trades.db'
        with closing(sqlite3.connect((data / 'trades.db').resolve().as_uri()+'?mode=ro', uri=True)) as src:
            with closing(sqlite3.connect(snapshot)) as dst:
                src.backup(dst)
                if dst.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
                    raise RuntimeError('Ledger integrity failure')
        out = io.BytesIO()
        with zipfile.ZipFile(out, 'w', zipfile.ZIP_DEFLATED) as z:
            z.write(snapshot, 'trades.db')
            for sub in ('logs', 'reports', 'journal'):
                for p in (data / sub).rglob('*') if (data/sub).exists() else []:
                    if p.is_file() and not p.is_symlink():
                        z.write(p, p.relative_to(data).as_posix())
            cache = data / 'token_cache.json'
            if cache.is_file():
                z.write(cache, cache.name)
        if out.tell() > MAX_BYTES:
            raise RuntimeError('Private state size limit')
        return Fernet(key.encode()).encrypt(out.getvalue())

def unpack_state(payload: bytes, data: Path, key: str):
    """Validate an isolated restore before promoting it into an empty directory.

    Existing data is never merged or overwritten; a missing ledger cannot be
    satisfied by a leftover file from another checkpoint.
    """
    data = Path(data)
    def require_empty_destination():
        if data.is_symlink() or data.is_junction():
            raise RuntimeError('Invalid private restore destination')
        if data.exists() and (not data.is_dir() or any(data.iterdir())):
            raise RuntimeError('Private restore destination must be empty')

    require_empty_destination()
    raw = Fernet(key.encode()).decrypt(payload)
    if len(raw) > MAX_BYTES:
        raise RuntimeError('Private state size limit')
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        items = z.infolist()
        if sum(i.file_size for i in items) > MAX_BYTES:
            raise RuntimeError('Expanded state size limit')
        names = set()
        for item in items:
            parts = item.filename.split('/')
            # ZipFile.extract applies platform-specific filename rewriting.
            # Refuse names that can alias another file on Windows as well as
            # on Linux; recovery evidence must have one portable identity.
            reserved = {'CON', 'PRN', 'AUX', 'NUL', 'CONIN$', 'CONOUT$'}
            reserved.update(prefix+digit for prefix in ('COM', 'LPT') for digit in '123456789¹²³')
            if (any(part in ('', '.', '..') or part.endswith(('.', ' '))
                    or any(char in '<>:"|?*' or ord(char)<32 for char in part)
                    or part.split('.')[0].upper() in reserved for part in parts)
                    or item.filename != item.orig_filename or chr(92) in item.filename or item.is_dir()
                    or stat.S_IFMT(item.external_attr >> 16) not in (0, stat.S_IFREG)):
                raise RuntimeError('Invalid private state path')
            if (item.filename not in ('trades.db', 'token_cache.json')
                    and not (len(parts) > 1 and parts[0] in ('logs', 'reports', 'journal'))):
                raise RuntimeError('Unexpected private state file')
            canonical = item.filename.casefold()
            if canonical in names:
                raise RuntimeError('Duplicate private state path')
            names.add(canonical)
        if 'trades.db' not in names:
            raise RuntimeError('Missing private ledger')
        if any('/'.join(name.split('/')[:i]) in names
               for name in names for i in range(1, len(name.split('/')))):
            raise RuntimeError('Conflicting private state paths')
        data.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix='verified-restore-', dir=data.parent) as tmp:
            staged = Path(tmp)/'data'
            staged.mkdir()
            for item in items:
                z.extract(item, staged)
            with (staged/'trades.db').open('rb') as ledger:
                if ledger.read(16) != b'SQLite format 3\x00':
                    raise RuntimeError('Invalid private ledger header')
            with closing(sqlite3.connect((staged/'trades.db').resolve().as_uri()+'?mode=ro', uri=True)) as db:
                if db.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
                    raise RuntimeError('Ledger integrity failure')
            require_empty_destination()
            if data.exists():
                data.rmdir()  # Only the already verified empty directory.
            staged.replace(data)

def eligible(meta, run_id, segment, now, *, continue_after_contest=False):
    if meta.get('schema') != 1 or meta.get('owner') != 'github':
        raise RuntimeError('Host handoff is not authorized')
    if meta.get('dirty') is not False:
        raise RuntimeError('Previous session requires private reconciliation')
    if not continue_after_contest and now.strftime('%Y-%m-%d') > meta.get('enabled_until', ''):
        raise RuntimeError('Paper validation authorization expired')
    return f'{now:%Y-%m-%d}:{segment}' not in meta.get('completed', [])

def private_audit(data, output):
    reports = data / 'reports'
    reports.mkdir(exist_ok=True)
    try:
        command=[sys.executable, str(ROOT/'contest_audit.py'), '--db', str(data/'trades.db'),
                 '--output', str(reports/'latest-audit.json')]
        evidence=reports/'order-cost-evidence.json'
        if evidence.is_file():
            command += ['--cost-evidence',str(evidence)]
        result = subprocess.run(command,
                                stdout=output, stderr=subprocess.STDOUT, timeout=60)
        if result.returncode != 0:
            return False
        report = json.loads((reports/'latest-audit.json').read_text(encoding='utf-8'))
        progress = report['live_readiness_observation']
        progress['source_commit'] = os.getenv('GITHUB_SHA', 'unknown')
        (reports/f"readiness-{datetime.now(KST):%Y%m%d}.json").write_text(
            json.dumps(progress, ensure_ascii=False, indent=2), encoding='utf-8')
        if 'strategy_comparison' in report:
            report['strategy_comparison']['source_commit'] = os.getenv('GITHUB_SHA', 'unknown')
            (reports/f"strategy-review-{datetime.now(KST):%Y%m%d}.json").write_text(
                json.dumps(report['strategy_comparison'], ensure_ascii=False, indent=2), encoding='utf-8')
        # Preserve the useful report, but surface a broken cost attachment via
        # the existing private-audit health alert instead of silently passing.
        return progress.get('order_cost_reconciliation',{}).get('evidence_input_status')!='invalid'
    except (OSError, ValueError, KeyError, subprocess.TimeoutExpired):
        return False

class State:
    def __init__(self, folder):
        self.folder = Path(folder)
        self.meta = json.loads((self.folder/'control.json').read_text())

    def publish(self, data=None, key=None, *, guard=None):
        if guard is not None:
            guard()
        if data is not None:
            payload = pack_state(data, key)
            (self.folder/'ledger.enc').write_bytes(payload)
        if guard is not None:
            guard()
        (self.folder/'control.json').write_text(json.dumps(self.meta, sort_keys=True), encoding='utf-8')
        git(self.folder, 'add', 'ledger.enc', 'control.json')
        git(self.folder, '-c', 'user.name=Paper state service', '-c', 'user.email=paper-state@users.noreply.github.com',
            'commit', '--allow-empty', '-m', 'Private paper session checkpoint')
        if guard is not None:
            guard()
        # Fast-forward push is a compare-and-swap lock. Never force push/reset/retry a conflicting lock.
        git(self.folder, 'push', 'origin', 'HEAD:runtime-state')

def execute(segment):
    if os.getenv('GITHUB_REPOSITORY') != PUBLIC_REPO or os.getenv('GITHUB_REF') != 'refs/heads/main':
        raise RuntimeError('Unsupported execution context')
    if os.getenv('ACTIONS_STEP_DEBUG', '').lower() == 'true' or os.getenv('ACTIONS_RUNNER_DEBUG', '').lower() == 'true':
        raise RuntimeError('Debug logging is not allowed')
    from server_runner import prepare_config
    key = os.environ['STATE_ENCRYPTION_KEY']
    run_id = os.environ['GITHUB_RUN_ID'] + ':' + os.environ.get('GITHUB_RUN_ATTEMPT', '1')
    base = Path(os.environ['RUNNER_TEMP']) / 'stockbot-private'
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    identity = base/'identity'
    identity.write_text(os.environ['STATE_DEPLOY_KEY'].strip()+'\n', encoding='utf-8')
    identity.chmod(0o600)
    known = base/'known_hosts'
    known.write_text(os.environ['STATE_KNOWN_HOSTS'], encoding='utf-8')
    os.environ['GIT_SSH_COMMAND'] = f'ssh -i "{identity}" -o IdentitiesOnly=yes -o StrictHostKeyChecking=yes -o UserKnownHostsFile="{known}"'
    state_dir = base/'state'
    git(base, 'clone', '--depth', '1', '--single-branch', '--branch', 'runtime-state', f'git@github.com:{STATE_REPO}.git', str(state_dir))
    state = State(state_dir)
    data = base/'data'
    unpack_state((state_dir/'ledger.enc').read_bytes(), data, key)
    config = prepare_config(ROOT/'config.yaml', data)
    now = datetime.now(KST)
    if segment == 'check':
        args = ['--check']
    else:
        from github_session_window import session_window_open
        deadline = {'am':'12:00', 'pm':'15:50'}[segment]
        # A delayed AM job may hand off within the SAME KST day. A queued PM
        # dependency must not claim the next morning's ownership or trade date.
        if not session_window_open(segment, now, session_date=os.getenv('PAPER_SESSION_DATE')):
            print('Session outside its eligible window; no orders submitted.')
            return 0
        if not eligible(state.meta, run_id, segment, now,
                        continue_after_contest=os.getenv('PAPER_CONTINUE_AFTER_CONTEST') == 'true'):
            print('Session already completed; no orders submitted.')
            return 0
        state.meta.update(dirty=True, active_run=run_id, active_segment=segment,
                          log_timezone=os.getenv('TZ','UTC'),session_source_commit=os.getenv('GITHUB_SHA','unknown'))
        state.publish()  # Must durably acquire ownership BEFORE starting any broker operation.
        args = ['--exit-at', deadline]
    stopped = False
    def stop(*_):
        nonlocal stopped
        stopped = True
    def require_not_stopped():
        if stopped:
            raise RuntimeError('Session interrupted; reconciliation required')
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    with (data/'private-console.log').open('wb') as private_log:
        from fill_alerts import queue_fills, execution_max
        last_notified = -1
        alert_retry_at = 0.0
        child = subprocess.Popen([sys.executable, '-u', str(ROOT/'main.py'), '--config', str(config), *args],
                                 stdout=private_log, stderr=subprocess.STDOUT,
                                 env={**os.environ,'PAPER_ACTIVE_SEGMENT':segment})
        checkpoint = time.monotonic()
        release_meta = None
        try:
            while child.poll() is None:
                if segment != 'check' and time.monotonic() >= alert_retry_at:
                    try:
                        current_max = execution_max(data/'trades.db')
                        if current_max != last_notified:
                            last_notified = queue_fills(data/'trades.db', key, base)
                            state.meta['fill_alert_queue_ok'] = True
                    except Exception:
                        state.meta['fill_alert_queue_ok'] = False
                        print('WARNING: private fill alert queue needs review.', flush=True)
                        alert_retry_at = time.monotonic()+60
                if stopped:
                    child.terminate()
                    child.wait(timeout=100)
                    raise RuntimeError('Session interrupted; reconciliation required')
                if segment != 'check' and time.monotonic()-checkpoint >= 300:
                    state.publish(data, key)  # dirty stays true throughout execution
                    checkpoint = time.monotonic()
                    print('Paper session active; private checkpoint saved.', flush=True)
                time.sleep(2)
            # poll() can observe a clean exit in the same instant that a stop
            # signal arrives, skipping the while-body interruption check.
            require_not_stopped()
            if child.returncode != 0:
                raise RuntimeError('Paper session failed; inspect private diagnostics')
            if segment == 'check':
                private_log.flush()
                (data/'logs').mkdir(exist_ok=True)
                import shutil
                shutil.copy2(data/'private-console.log', data/'logs'/'console-check.log')
                state.publish(data, key)
            if segment != 'check':
                try:
                    queue_fills(data/'trades.db', key, base)
                    state.meta['fill_alert_queue_ok'] = True
                except Exception:
                    state.meta['fill_alert_queue_ok'] = False
                    print('WARNING: private fill alert queue needs review.')
                if segment == 'pm':
                    from runtime_retention import prune_generated_files
                    try:
                        state.meta['retention_removed_files'] = prune_generated_files(data, now.date())
                        state.meta['retention_ok'] = True
                    except OSError:
                        state.meta['retention_ok'] = False
                        print('WARNING: generated-file retention needs review.')
                    state.meta['last_audit_ok'] = private_audit(data, private_log)
                    state.meta['last_audit_date'] = now.strftime('%Y-%m-%d')
                    if not state.meta['last_audit_ok']:
                        print('WARNING: private performance analysis needs review.')
                # Save private stdout alongside the private logs, never upload public artifacts.
                private_log.flush()
                (data/'logs').mkdir(exist_ok=True)
                import shutil
                shutil.copy2(data/'private-console.log', data/'logs'/f'console-{segment}.log')
                require_not_stopped()
                # Completion fields are tentative until release succeeds. A
                # stopped/failed release must retain the prior completion
                # history and the active owner needed for private recovery.
                release_meta = deepcopy(state.meta)
                # Keep an explicit provenance reference after releasing the
                # active marker. A report must verify this run/attempt via
                # GitHub, never guess it from the most recent successful run.
                state.meta['last_completed_session']={
                    'run_id':run_id,'source_commit':os.getenv('GITHUB_SHA','unknown'),
                    'segment':segment,'trade_date':now.strftime('%Y-%m-%d'),
                    'finished_at':datetime.now(KST).isoformat(),
                }
                state.meta.update(dirty=False, active_run=None, active_segment=None)
                state.meta.setdefault('completed', []).append(f'{now:%Y-%m-%d}:{segment}')
                state.meta['completed'] = state.meta['completed'][-40:]
                # Backup/compression and Git preparation may take time. Check
                # for an observed stop through the last pre-push boundary;
                # this does not claim atomicity with OS signals/network I/O.
                state.publish(data, key, guard=require_not_stopped)
                require_not_stopped()
            print('Read-only broker check passed.' if segment == 'check' else 'Paper session completed; encrypted private state saved.')
            return 0
        except BaseException:
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=100)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()
            if segment != 'check':
                # Retain dirty state even if the process exited cleanly after an external stop.
                if release_meta is not None:
                    state.meta = release_meta
                state.meta['dirty'] = True
                try:
                    private_log.flush()
                    (data/'logs').mkdir(exist_ok=True)
                    import shutil
                    shutil.copy2(data/'private-console.log', data/'logs'/f'console-{segment}.log')
                    state.publish(data, key)
                except Exception:
                    pass
            else:
                try:
                    private_log.flush()
                    (data/'logs').mkdir(exist_ok=True)
                    import shutil
                    shutil.copy2(data/'private-console.log', data/'logs'/'console-check.log')
                    state.publish(data, key)
                except Exception:
                    pass
            raise

def main():
    p = argparse.ArgumentParser()
    p.add_argument('--segment', choices=['check','am','pm'], required=True)
    a = p.parse_args()
    try:
        return execute(a.segment)
    except BaseException:
        # Never echo exception bodies/tracebacks; these can include private broker data.
        print('BLOCKED: private-state or broker validation failed. No automatic retry; review privately.')
        return 2

if __name__ == '__main__':
    raise SystemExit(main())
