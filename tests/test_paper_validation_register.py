"""Synthetic approval-registration tests; no broker, no private state, no real approval."""
from datetime import datetime
import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
import yaml

from logger import TradeRecorder
from paper_validation_register import (APPROVAL_NAME, CONFIRM_PHRASE, RegistrationError,
                                       parse_request, register)
from server_runner import prepare_config

KST = __import__('zoneinfo').ZoneInfo('Asia/Seoul')
ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 9, 16, 10, tzinfo=KST)
SHA = 'a' * 40
DATES = '2026-12-10,2026-12-11,2026-12-14'
META = {'schema': 1, 'owner': 'github', 'dirty': False, 'active_run': None, 'enabled_until': '2026-12-20'}


@pytest.fixture
def data(tmp_path, monkeypatch):
    monkeypatch.setenv('GITHUB_REPOSITORY', 'SmileMaskL/stock-bot-public')
    monkeypatch.setenv('GITHUB_SHA', SHA)
    monkeypatch.delenv('PAPER_VALIDATION_ENABLED', raising=False)
    monkeypatch.delenv('PAPER_VALIDATION_APPROVAL_ID', raising=False)
    folder = tmp_path / 'data'
    config = prepare_config(ROOT / 'config.yaml', folder)
    recorder = TradeRecorder(folder / 'trades.db', folder / 'reports')
    recorder.bind_account('synthetic-virtual-account')
    recorder.set_meta('capital_peak_v1', '10100000')
    recorder.set_meta('capital_drawdown_halt_v1', 'synthetic historical drawdown halt')
    recorder.close()
    balance(folder, '2026-12-09T15:51:00+09:00', '20261209', 10003600.0, [])
    return folder, config


def balance(folder, ts, trade_date, equity, holdings):
    with closing(sqlite3.connect(folder / 'trades.db')) as db, db:
        db.execute('INSERT INTO balances(ts, trade_date, cash, total_equity, holdings_json) VALUES(?,?,?,?,?)',
                   (ts, trade_date, equity, equity, json.dumps(holdings)))


def run(folder, config, *, meta=META, dates=DATES, confirm=CONFIRM_PHRASE, approval_id='paper-window-20261210'):
    return register(folder, dict(meta), (approval_id, dates, confirm), source_commit=SHA,
                    config_path=config, clock=lambda: NOW)


def paper_keys(folder):
    with closing(sqlite3.connect(folder / 'trades.db')) as db:
        return db.execute("SELECT COUNT(*) FROM meta WHERE key GLOB 'paper_validation*'").fetchone()[0]


def test_registration_copies_protection_verbatim_and_never_touches_real_ledger(data):
    folder, config = data
    approval = run(folder, config)
    assert approval['trade_dates'] == ['2026-12-10', '2026-12-11', '2026-12-14']
    assert approval['account_scope'] == 'synthetic-virtual-account'
    assert approval['original_peak'] == '10100000'
    assert approval['original_halt'] == 'synthetic historical drawdown halt'
    assert approval['initial_equity'] == '10003600'
    assert approval['mode'] == 'virtual' and approval['approved'] is True
    assert approval['source_commit'] == SHA and len(approval['config_digest']) == 64
    # The loader check uses a disposable copy: the real ledger and reports are unchanged.
    assert paper_keys(folder) == 0
    assert not (folder / 'reports' / APPROVAL_NAME).exists()
    with closing(sqlite3.connect(folder / 'trades.db')) as db:
        assert db.execute("SELECT value FROM meta WHERE key='capital_peak_v1'").fetchone()[0] == '10100000'


@pytest.mark.parametrize('request_args, code', [
    (('ok-id', DATES, 'yes'), 'confirmation_phrase_missing'),
    (('bad id!', DATES, CONFIRM_PHRASE), 'approval_id_invalid'),
    (('ok-id', '2026-12-10,2026-12-11', CONFIRM_PHRASE), 'trade_dates_invalid'),
    (('ok-id', '2026/12/10,2026-12-11,2026-12-14', CONFIRM_PHRASE), 'trade_dates_invalid'),
])
def test_request_must_be_explicit(request_args, code):
    with pytest.raises(RegistrationError) as error:
        parse_request(*request_args)
    assert error.value.code == code


@pytest.mark.parametrize('meta, code', [
    ({**META, 'dirty': True}, 'active_or_unreconciled_session'),
    ({**META, 'active_run': '1:1'}, 'active_or_unreconciled_session'),
    ({**META, 'owner': 'laptop'}, 'trading_owner_not_github'),
    ({**META, 'enabled_until': '2026-12-11'}, 'session_authorization_ends_before_window'),
])
def test_control_state_must_be_idle_and_github_owned(data, meta, code):
    folder, config = data
    with pytest.raises(RegistrationError) as error:
        run(folder, config, meta=meta)
    assert error.value.code == code


def test_unresolved_order_blocks(data):
    folder, config = data
    recorder = TradeRecorder(folder / 'trades.db', folder / 'reports')
    try:
        recorder.record_order(code='005930', side='BUY', qty=1, price=1000, order_type='LIMIT',
                              reason='synthetic', status='UNCERTAIN', trade_date='20261209')
    finally:
        recorder.close()
    with pytest.raises(RegistrationError) as error:
        run(folder, config)
    assert error.value.code == 'unresolved_orders'


def test_open_position_or_holding_blocks(data):
    folder, config = data
    balance(folder, '2026-12-09T15:55:00+09:00', '20261209', 10003600.0,
            [{'code': '005930', 'qty': 3, 'current_price': 1000}])
    with pytest.raises(RegistrationError) as error:
        run(folder, config)
    assert error.value.code == 'open_holdings'


def test_stale_balance_blocks(data):
    folder, config = data
    balance(folder, '2026-12-08T15:51:00+09:00', '20261208', 10003600.0, [])
    with pytest.raises(RegistrationError) as error:
        run(folder, config)
    assert error.value.code == 'balance_not_from_today'


def test_missing_original_halt_blocks(data):
    folder, config = data
    with closing(sqlite3.connect(folder / 'trades.db')) as db, db:
        db.execute("DELETE FROM meta WHERE key='capital_drawdown_halt_v1'")
    with pytest.raises(RegistrationError) as error:
        run(folder, config)
    assert error.value.code == 'original_protection_missing'


def test_non_consecutive_dates_are_rejected_by_the_production_loader(data):
    folder, config = data
    with pytest.raises(RegistrationError) as error:
        run(folder, config, dates='2026-12-10,2026-12-11,2026-12-15')
    assert error.value.code == 'runtime_loader_rejected'
    assert paper_keys(folder) == 0


def test_existing_approval_is_never_overwritten(data):
    folder, config = data
    (folder / 'reports').mkdir(exist_ok=True)
    (folder / 'reports' / APPROVAL_NAME).write_text('{}', encoding='utf-8')
    with pytest.raises(RegistrationError) as error:
        run(folder, config)
    assert error.value.code == 'approval_already_present'


def test_reused_approval_id_blocks(data):
    folder, config = data
    with closing(sqlite3.connect(folder / 'trades.db')) as db, db:
        db.execute("INSERT INTO meta(key,value) VALUES('paper_validation_revoked:paper-window-20261210','x')")
    with pytest.raises(RegistrationError) as error:
        run(folder, config)
    assert error.value.code == 'approval_id_already_used'


def test_workflow_is_manual_single_owner_and_cannot_activate():
    text = (ROOT / '.github/workflows/paper-approval.yml').read_text(encoding='utf-8')
    workflow = yaml.safe_load(text)
    triggers = workflow.get('on', workflow.get(True))
    assert set(triggers) == {'workflow_dispatch'}
    assert workflow['concurrency']['group'] == 'domestic-paper-single-owner'
    assert workflow['permissions'] == {'contents': 'read'}
    assert 'PAPER_VALIDATION_APPROVAL_ID' not in text
    assert 'KIS_' not in text  # registration never needs broker credentials
    step = workflow['jobs']['register']['steps'][-1]
    assert step['run'] == 'python paper_validation_register.py'  # inputs only via env, never interpolated
