"""Synthetic read-only protected-idle evidence; never broker calls or orders."""
from datetime import datetime, timedelta
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace

import pytest

import github_watchdog as watchdog


@pytest.fixture
def idle_evidence(monkeypatch):
    now=datetime(2026,12,9,10,tzinfo=watchdog.KST)
    start=now-timedelta(minutes=20)
    meta={'owner':'github','dirty':True,'active_run':'123456:2','active_segment':'am',
          'session_source_commit':'synthetic-legacy-source','log_timezone':'Asia/Seoul'}
    runtime={'schema':1,'mode':'virtual','capital_protection_configured':True,
             'source_commit':'synthetic-legacy-source','observed_at':(start+timedelta(minutes=1)).isoformat()}
    policy={'enabled':True,'peak_scope':'historical','daily_target_pct':0.5,'drawdown_target_pct':0.5,
            'reserve_pct':0.15,'buy_fee_pct':0.5,'sell_fee_pct':0.5,'sell_tax_pct':0.3,
            'slippage_each_side_pct':0.1,'stop_loss_pct':2,'min_net_target_pct':0.3,'max_entries_per_day':2}
    db=sqlite3.connect(':memory:')
    db.executescript('''
        CREATE TABLE meta(key TEXT PRIMARY KEY,value TEXT);
        CREATE TABLE balances(id INTEGER PRIMARY KEY,ts TEXT,trade_date TEXT,cash REAL,total_equity REAL,holdings_json TEXT);
        CREATE TABLE positions(code TEXT,qty INTEGER);
        CREATE TABLE orders(status TEXT);
        CREATE TABLE errors(ts TEXT);
        CREATE TABLE daily_state(trade_date TEXT PRIMARY KEY,kill_switch INTEGER,kill_reason TEXT);
    ''')
    db.executemany('INSERT INTO meta VALUES (?,?)',[
        ('runtime_features_v1',json.dumps(runtime)),('capital_policy_v1',json.dumps(policy)),
        ('capital_drawdown_halt_v1','synthetic persistent protection')])
    db.execute('INSERT INTO daily_state VALUES (?,?,?)',('20261209',1,'synthetic persistent protection'))
    for number,minutes in ((1,6),(2,1)):
        db.execute('INSERT INTO balances VALUES (?,?,?,?,?,?)',
                   (number,(now-timedelta(minutes=minutes)).isoformat(),'20261209',1000,1000,'[]'))
    db.execute("INSERT INTO orders VALUES ('FILLED')")
    db.commit()
    monkeypatch.setattr(watchdog,'LEGACY_PROTECTED_IDLE_SOURCES',frozenset({'synthetic-legacy-source'}))
    h=SimpleNamespace(db=db,now=now,checkpoint=now,started=start,meta=meta,runtime=runtime,policy=policy)
    h.check=lambda:watchdog.protected_idle_checkpoint(db,h.meta,h.now,h.checkpoint,h.started)
    try:
        yield h
    finally:
        db.close()


def save_runtime(h):
    h.db.execute("UPDATE meta SET value=? WHERE key='runtime_features_v1'",(json.dumps(h.runtime),))


def pending_handoff(h):
    h.now=datetime(2026,12,9,12,10,36,tzinfo=watchdog.KST)
    h.started=h.now.replace(minute=0,second=26)
    h.checkpoint=h.now.replace(minute=5,second=53)
    h.meta['active_segment']='pm'
    h.runtime['observed_at']=h.now.replace(minute=0,second=52).isoformat()
    save_runtime(h)
    h.db.execute('UPDATE balances SET ts=? WHERE id=1',
                 (h.now.replace(hour=11,minute=57,second=59).isoformat(),))
    h.db.execute('UPDATE balances SET ts=? WHERE id=2',
                 (h.now.replace(minute=0,second=58).isoformat(),))


def test_legacy_handoff_waits_only_until_fixed_deadline_for_second_snapshot(idle_evidence):
    h=idle_evidence
    pending_handoff(h)
    before=h.db.total_changes
    assert h.check() is False
    assert watchdog.protected_idle_startup_pending(h.db,h.meta,h.now,h.checkpoint,h.started)
    assert h.db.total_changes==before
    h.now=h.started+timedelta(seconds=720)
    h.checkpoint=h.now  # Wrapper commits do not move the immutable start.
    assert watchdog.protected_idle_startup_pending(h.db,h.meta,h.now,h.checkpoint,h.started)
    h.now+=timedelta(seconds=1)
    h.checkpoint=h.now
    assert not watchdog.protected_idle_startup_pending(h.db,h.meta,h.now,h.checkpoint,h.started)
    assert h.check() is False


def test_second_post_initialization_snapshot_resolves_legacy_pending_without_regular_heartbeat(idle_evidence):
    h=idle_evidence
    pending_handoff(h)
    h.db.execute('INSERT INTO balances VALUES (?,?,?,?,?,?)',
                 (3,h.now.replace(minute=6,second=19).isoformat(),'20261209',1000,1000,'[]'))
    h.checkpoint=h.now.replace(minute=10,second=55)
    h.now=h.now.replace(minute=15)
    assert h.check() is True
    assert not watchdog.protected_idle_startup_pending(h.db,h.meta,h.now,h.checkpoint,h.started)


@pytest.mark.parametrize('sql',[
    'DELETE FROM balances WHERE id=1',
    "UPDATE balances SET ts='2026-12-09T11:57:59+09:00' WHERE id=2",
    "UPDATE balances SET holdings_json='{}' WHERE id=1",
    "UPDATE balances SET holdings_json='[{\"qty\":1}]' WHERE id=2",
    "UPDATE balances SET ts='2026-12-09T11:50:00+09:00' WHERE id=1",
    "INSERT INTO orders VALUES ('PARTIAL')",
    "INSERT INTO positions VALUES ('synthetic',1)",
    "UPDATE daily_state SET kill_switch=0",
    "UPDATE daily_state SET kill_reason='different protection'",
    "DELETE FROM meta WHERE key='capital_drawdown_halt_v1'",
])
def test_pending_handoff_cannot_hide_nonflat_missing_or_unprotected_evidence(idle_evidence,sql):
    h=idle_evidence
    pending_handoff(h)
    h.db.execute(sql)
    assert not watchdog.protected_idle_startup_pending(h.db,h.meta,h.now,h.checkpoint,h.started)


def test_two_fresh_flat_snapshots_prove_only_degraded_protected_idle_without_writes(idle_evidence):
    h=idle_evidence
    before=h.db.total_changes
    assert h.check() is True
    assert h.db.total_changes==before
    h.now+=timedelta(minutes=15)
    h.checkpoint=h.now  # Repeated wrapper saves cannot keep a frozen child alive.
    assert h.check() is False


@pytest.mark.parametrize('change',[
    {'mode':'real'},{'mode':None},{'capital_protection_configured':False},
    {'source_commit':'synthetic-new-source'},{'schema':True},
    {'observed_at':None},{'observed_at':'2026-12-09T09:41:00'},
    {'observed_at':'2026-12-09T09:39:00+09:00'},
    {'observed_at':'2026-12-09T09:59:30+09:00'},
])
def test_runtime_must_be_current_verified_virtual_initialization(idle_evidence,change):
    h=idle_evidence
    h.runtime.update(change)
    save_runtime(h)
    assert h.check() is False


@pytest.mark.parametrize('change',[
    {'owner':'laptop'},{'dirty':False},{'dirty':1},
    {'session_source_commit':'synthetic-new-source'},
])
def test_only_known_legacy_source_with_active_github_owner_can_use_fallback(idle_evidence,change):
    h=idle_evidence
    h.meta.update(change)
    assert h.check() is False


@pytest.mark.parametrize('sql',[
    'DELETE FROM balances WHERE id=1',
    "UPDATE balances SET ts='2026-12-09T09:59:00+09:00' WHERE id=1",
    "UPDATE balances SET ts='2026-12-09T09:44:00+09:00' WHERE id=1",
    "UPDATE balances SET ts='2026-12-09T10:00:01+09:00' WHERE id=2",
    "UPDATE balances SET ts='2026-12-09T09:59:00' WHERE id=2",
    "UPDATE balances SET trade_date='20261208' WHERE id=2",
    "UPDATE balances SET holdings_json='[{\"code\":\"synthetic\",\"qty\":1}]' WHERE id=2",
    "UPDATE balances SET holdings_json='{}' WHERE id=2",
    'UPDATE balances SET total_equity=0 WHERE id=2',
    'UPDATE balances SET cash=-1 WHERE id=2',
    "UPDATE balances SET cash='invalid' WHERE id=2",
    "INSERT INTO positions VALUES ('synthetic',1)",
    "INSERT INTO positions VALUES ('synthetic',-1)",
    "INSERT INTO positions VALUES ('synthetic',NULL)",
    "INSERT INTO orders VALUES ('UNCERTAIN')",
    "INSERT INTO orders VALUES ('SUBMITTED')",
    "INSERT INTO orders VALUES ('PARTIAL')",
    "INSERT INTO orders VALUES ('UNKNOWN')",
    "DELETE FROM meta WHERE key='capital_drawdown_halt_v1'",
    "UPDATE meta SET value='' WHERE key='capital_drawdown_halt_v1'",
    "UPDATE daily_state SET kill_switch=0",
    "UPDATE daily_state SET kill_reason='different protection'",
    "UPDATE daily_state SET trade_date='20261208'",
    "UPDATE meta SET value='invalid' WHERE key='capital_policy_v1'",
])
def test_missing_stale_nonflat_or_unprotected_evidence_never_qualifies(idle_evidence,sql):
    h=idle_evidence
    h.db.execute(sql)
    assert h.check() is False


def test_query_failure_and_wrong_policy_scope_remain_unverified(idle_evidence):
    h=idle_evidence
    h.policy['peak_scope']='policy_start'
    h.db.execute("UPDATE meta SET value=? WHERE key='capital_policy_v1'",(json.dumps(h.policy),))
    assert h.check() is False
    h.db.execute('DROP TABLE balances')
    assert h.check() is False


def test_future_checkpoint_or_unknown_job_start_is_not_progress_evidence(idle_evidence):
    h=idle_evidence
    h.checkpoint=h.now+timedelta(seconds=1)
    assert h.check() is False
    h.checkpoint=h.now
    h.started=None
    assert h.check() is False


@pytest.mark.parametrize('case',['valid','errors','uncertain','checkpoint_stale','wrong_job','wrong_runtime','newer_fill_cursor'])
@pytest.mark.parametrize('pending',[False,True])
def test_inspection_keeps_other_health_failures_and_labels_fallback(tmp_path,monkeypatch,idle_evidence,case,pending):
    h=idle_evidence
    if pending:
        pending_handoff(h)
    if case=='errors':
        h.db.execute('INSERT INTO errors VALUES (?)',(h.now.isoformat(),))
    elif case=='uncertain':
        h.db.execute("INSERT INTO orders VALUES ('UNCERTAIN')")
    elif case=='checkpoint_stale':
        h.checkpoint=h.now-timedelta(minutes=13)
    elif case=='wrong_runtime':
        h.runtime['mode']='real';save_runtime(h)
    h.db.commit()
    run={'id':123456,'run_attempt':2,'status':'in_progress','head_sha':'synthetic-legacy-source'}
    job={'name':'afternoon' if pending else 'morning','run_id':123456,'status':'in_progress','head_sha':'synthetic-legacy-source',
         'started_at':h.started.isoformat()}
    if case=='wrong_job':
        job['head_sha']='synthetic-other-source'
    def fake_api(path):
        return run if path=='actions/runs/123456' else {'total_count':1,'jobs':[job]}
    def fake_git(folder,*args):
        if args[0]=='clone':
            target=Path(args[-1]);target.mkdir(parents=True)
            (target/'control.json').write_text(json.dumps(h.meta))
            (target/'ledger.enc').write_bytes(b'synthetic checkpoint')
            return b''
        return h.checkpoint.isoformat().encode()
    def fake_unpack(payload,data,key):
        data.mkdir(parents=True)
        with sqlite3.connect(data/'trades.db') as dst:
            h.db.backup(dst)
            # The unit fixtures above only need status. Integration probes also
            # reconcile a real-shaped partial/complete order journal.
            from logger import SCHEMA
            dst.execute('ALTER TABLE orders RENAME TO statuses')
            dst.execute('ALTER TABLE errors ADD COLUMN source TEXT')
            dst.executescript(SCHEMA)
            dst.execute("""INSERT INTO orders(ts, trade_date, code, side, qty, price, order_type,
                odno, status, filled_qty, avg_fill_price)
                SELECT ?, ?, '000001','BUY',1,100,'LIMIT','N'||rowid,status,
                    status='FILLED',CASE WHEN status='FILLED' THEN 100 ELSE 0 END FROM statuses""",
                (h.now.isoformat(),h.now.strftime('%Y%m%d')))
            dst.execute("""INSERT INTO executions(ts,trade_date,order_id,odno,code,side,qty,price)
                SELECT ts,trade_date,id,odno,code,side,1,100 FROM orders WHERE status='FILLED'""")
    for name,value in {'RUNNER_TEMP':str(tmp_path),'STATE_DEPLOY_KEY':'synthetic',
                       'STATE_KNOWN_HOSTS':'synthetic','STATE_ENCRYPTION_KEY':'synthetic'}.items():
        monkeypatch.setenv(name,value)
    monkeypatch.setattr(watchdog,'api',fake_api)
    monkeypatch.setattr(watchdog,'git',fake_git)
    monkeypatch.setattr(watchdog,'unpack_state',fake_unpack)
    def queue(*args,**kwargs):
        if case=='newer_fill_cursor':
            kwargs['diagnostics']['cursor_ahead']=True
        return []
    monkeypatch.setattr(watchdog,'queue_snapshot_fills',queue)
    issues=watchdog.inspect_private(h.now)
    if case=='valid':
        assert issues==[watchdog.PROTECTED_IDLE_STARTUP_PENDING if pending else watchdog.PROTECTED_IDLE_CHECKPOINT]
    else:
        assert 'trading_heartbeat_stale' in issues
        assert watchdog.PROTECTED_IDLE_CHECKPOINT not in issues
        assert watchdog.PROTECTED_IDLE_STARTUP_PENDING not in issues
        if case=='errors':assert 'private_runtime_errors_detected' in issues
        if case=='uncertain':assert 'uncertain_orders_require_review' in issues
        if case=='checkpoint_stale':assert 'private_checkpoint_stale' in issues


@pytest.mark.parametrize('pending',[False,True])
def test_degraded_result_never_prints_regular_heartbeat_success(tmp_path,monkeypatch,capsys,pending):
    class FixedDate(datetime):
        @classmethod
        def now(cls,tz=None):return cls(2026,12,9,10,tzinfo=watchdog.KST)
    event=tmp_path/'event.json';event.write_text('{}')
    monkeypatch.setenv('GITHUB_EVENT_PATH',str(event))
    monkeypatch.setenv('PAPER_ENABLED','true')
    monkeypatch.setattr(watchdog,'datetime',FixedDate)
    result=watchdog.PROTECTED_IDLE_STARTUP_PENDING if pending else watchdog.PROTECTED_IDLE_CHECKPOINT
    monkeypatch.setattr(watchdog,'inspect_private',lambda *args:[result])
    assert watchdog.main()==0
    output=capsys.readouterr().out
    if pending:
        assert output=='MONITORING_DEGRADED: protected_idle_startup_pending; awaiting second current-session snapshot, regular trading heartbeat unavailable.\n'
    else:
        assert output=='MONITORING_DEGRADED: protected_idle_checkpoint_verified; regular trading heartbeat unavailable.\n'
    assert 'expected session and private state checks passed' not in output


def test_cursor_lag_grace_remains_available_but_marks_snapshot_as_ineligible_for_idle(monkeypatch):
    from fill_alerts import NotificationLedgerAheadError
    now=datetime(2026,12,9,10,tzinfo=watchdog.KST)
    def ahead(*args):
        error=NotificationLedgerAheadError('synthetic snapshot lag')
        error.cursor_advanced_at=(now-timedelta(minutes=1)).isoformat()
        raise error
    monkeypatch.setattr('fill_alerts.queue_fills',ahead)
    diagnostics={}
    assert watchdog.queue_snapshot_fills('synthetic','synthetic','synthetic',active=True,
                                         now=now,diagnostics=diagnostics)==[]
    assert diagnostics=={'cursor_ahead':True}
