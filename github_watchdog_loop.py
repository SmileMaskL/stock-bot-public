"""Bounded independent GitHub health polling; no broker orders or lease changes."""
import argparse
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


def monitor(until, *, clock=lambda:datetime.now(KST), sleep=timer.sleep, probe=None):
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
        sleep(min(300,remaining))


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
            print('HEALTH_ALERT: independent_poll_timeout')
            return 1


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
    raise SystemExit(monitor(args.until,probe=probe))
