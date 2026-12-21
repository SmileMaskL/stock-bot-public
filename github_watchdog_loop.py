"""Bounded independent GitHub health polling; no broker orders or lease changes."""
import argparse
import re
from datetime import datetime, time
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time as timer
from zoneinfo import ZoneInfo

KST=ZoneInfo('Asia/Seoul')
ROOT=Path(__file__).resolve().parent


def monitor(until, *, clock=lambda:datetime.now(KST), sleep=timer.sleep, probe=None, interval=300):
    deadline=time.fromisoformat(until)
    first_day=clock().date()
    while True:
        now=clock()
        if now.date()!=first_day or now.weekday()>=5 or now.time().replace(tzinfo=None)>=deadline:
            return 0
        if now.time().replace(tzinfo=None)<time(8,55):
            sleep(60)
            continue
        if probe() != 0:
            print('HEALTH_ALERT: independent_poll_failed')
            return 1
        print('Independent GitHub health poll completed.',flush=True)
        # Poll inside an already running GitHub job instead of requiring a new
        # scheduled event every five minutes. No polling success implies SLA.
        remaining=(datetime.combine(first_day,deadline,tzinfo=KST)-clock()).total_seconds()
        if remaining<=0:
            return 0
        sleep(min(interval,remaining))


def checkpoint_tip():
    """Read just one private ref between full checks. Never display its value."""
    from github_paper_runner import git, STATE_REPO
    from monitor_notice import ssh_identity
    previous=os.getenv('GIT_SSH_COMMAND')
    try:
        with tempfile.TemporaryDirectory(dir=os.environ['RUNNER_TEMP']) as temp:
            base=Path(temp)
            ssh_identity(base)
            ref='refs/heads/runtime-state'
            raw=git(base,'ls-remote','--exit-code',f'git@github.com:{STATE_REPO}.git',ref)
            sha, name=raw.decode('ascii').strip().split()
            if name!=ref or not re.fullmatch('[0-9a-f]{40}',sha):
                raise ValueError('Invalid private checkpoint reference')
            return sha
    finally:
        if previous is None:
            os.environ.pop('GIT_SSH_COMMAND',None)
        else:
            os.environ['GIT_SSH_COMMAND']=previous


def on_change(full, *, tip=checkpoint_tip, clock=timer.monotonic):
    """Always verify on first poll, new snapshots, read errors and time deadlines."""
    last_tip=None
    checked=None
    def check():
        nonlocal last_tip,checked
        try:
            revision=tip()
        except Exception:
            revision=None
        if (revision and revision==last_tip and checked is not None
                and 0 <= clock()-checked < 300):
            return 0
        checked=clock()
        result=full()
        last_tip=revision if result==0 else None
        return result
    return check


def probe():
    # Each watchdog clone/decryption is isolated and removed after the probe.
    with tempfile.TemporaryDirectory(prefix='independent-health-',dir=os.environ['RUNNER_TEMP']) as tmp:
        env=dict(os.environ,RUNNER_TEMP=tmp)
        # Never replay a completed trading failure event as a poll input.
        event=Path(tmp)/'event.json';event.write_text('{}',encoding='utf-8')
        env['GITHUB_EVENT_PATH']=str(event)
        try:
            return subprocess.run([sys.executable,str(ROOT/'github_watchdog.py')],
                                  env=env,timeout=240).returncode
        except subprocess.TimeoutExpired:
            from monitor_notice import alarm
            return alarm(['monitoring_could_not_verify_private_state'])


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--until',choices=['12:05','16:20'],required=True)
    args=parser.parse_args()
    if os.getenv('GITHUB_REPOSITORY')!='SmileMaskL/stock-bot-public':
        raise SystemExit('Unsupported monitoring repository')
    if os.getenv('PAPER_ENABLED')!='true':
        raise SystemExit(0)
    if os.getenv('VERIFY_ONLY')=='true':
        raise SystemExit(probe())
    raise SystemExit(monitor(args.until,probe=on_change(probe),interval=60))
