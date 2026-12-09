import os
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import pytest
from rehearsal_recovery import create, apply, snapshot


def fixture_db(tmp_path):
    path=tmp_path/'synthetic.db'
    create(path,{'SYNTH':3},dict(code='SYNTH',side='SELL',qty=3,filled_qty=0))
    return path


@pytest.mark.parametrize('stage', ['after_holdings_write','before_commit','after_commit'])
def test_process_crash_restart_replay_preserves_atomic_fill(tmp_path,stage):
    path=fixture_db(tmp_path)
    script='''import os,sys
from rehearsal_recovery import apply
def crash(stage):
    if stage==sys.argv[2]: os._exit(73)
apply(sys.argv[1],1,fault=crash)
'''
    env={k:v for k,v in os.environ.items() if not k.startswith(('KIS_','GH_','GITHUB_','STATE_'))}
    p=subprocess.run([sys.executable,'-c',script,str(path),stage],
                     cwd=Path(__file__).resolve().parents[1],env=env,timeout=15)
    assert p.returncode==73
    held,order=snapshot(path)
    committed=stage=='after_commit'
    assert held['SYNTH']==(2 if committed else 3)
    assert order['filled_qty']==(1 if committed else 0)
    held,order=apply(path,1)
    assert held['SYNTH']==2 and order['filled_qty']==1
    held,order=apply(path,3)
    assert held['SYNTH']==0 and order['filled_qty']==3
    assert apply(path,3)==(held,order)


def test_invalid_fill_rolls_back_without_changing_state(tmp_path):
    path=fixture_db(tmp_path)
    before=snapshot(path)
    with pytest.raises(ValueError): apply(path,4)
    assert snapshot(path)==before


@pytest.mark.parametrize('side,start_qty', [('BUY', 0), ('SELL', 3)])
def test_missing_restored_fill_checkpoint_cannot_apply_same_fill_twice(tmp_path, side, start_qty):
    path = tmp_path/'synthetic.db'
    create(path, {'SYNTH': start_qty}, dict(code='SYNTH', side=side, qty=3, filled_qty=0))
    held, order = apply(path, 1)
    assert held == {'SYNTH': 1 if side == 'BUY' else 2}
    # Simulate an incomplete imported recovery record, not a broker response.
    del order['filled_qty']
    with sqlite3.connect(path) as db:
        db.execute('UPDATE rehearsal_state SET order_json=? WHERE id=1', (json.dumps(order),))
    before = path.read_bytes()
    with pytest.raises(ValueError, match='Invalid persisted quantity'):
        apply(path, 1)
    assert path.read_bytes() == before
    assert snapshot(path) == (held, order)


@pytest.mark.parametrize('column,payload', [
    ('holdings', '{"SYNTH":3,"SYNTH":0}'),
    ('order_json', '{"code":"SYNTH","side":"SELL","qty":3,"filled_qty":1,"filled_qty":0}'),
    ('order_json', '{"code":"SYNTH","code":"OTHER","side":"SELL","qty":3,"filled_qty":1}'),
])
def test_duplicate_recovery_json_cannot_erase_exposure_or_replay_identity(tmp_path, column, payload):
    path = fixture_db(tmp_path)
    # Both columns and payloads are fixed synthetic test data.
    with sqlite3.connect(path) as db:
        db.execute(f'UPDATE rehearsal_state SET {column}=? WHERE id=1', (payload,))
    before = path.read_bytes()
    with pytest.raises(ValueError, match='Ambiguous synthetic recovery JSON'):
        snapshot(path)
    with pytest.raises(ValueError, match='Ambiguous synthetic recovery JSON'):
        apply(path, 1)
    assert path.read_bytes() == before


def test_cannot_overwrite_existing_ledger_or_create_missing_on_apply(tmp_path):
    path=fixture_db(tmp_path)
    before=path.read_bytes()
    with pytest.raises(FileExistsError): create(path,{}, {})
    assert path.read_bytes()==before
    import sqlite3
    absent=tmp_path/'absent.db'
    with pytest.raises(sqlite3.OperationalError): apply(absent,1)
    assert not absent.exists()


@pytest.mark.parametrize('held,order', [
    ({'SYNTH':True},dict(code='SYNTH',side='SELL',qty=3,filled_qty=0)),
    ({'SYNTH':3},dict(code='SYNTH',side='SELL',qty=True,filled_qty=0)),
    ({'SYNTH':3},dict(code='SYNTH',side='SELL',qty=3,filled_qty=1.0)),
    ({'SYNTH':-1},dict(code='SYNTH',side='BUY',qty=3,filled_qty=0)),
])
def test_malformed_restored_quantities_fail_closed(tmp_path,held,order):
    path=tmp_path/'synthetic.db'
    create(path,held,order)
    before=snapshot(path)
    with pytest.raises(ValueError): apply(path,1)
    assert snapshot(path)==before


def test_restart_partial_exit_blocks_new_session_until_reconciled(tmp_path):
    from datetime import datetime
    from market_sessions import KST
    from session_rehearsal import evaluate
    path=fixture_db(tmp_path)
    apply(path,1)
    held,order=snapshot(path)
    now=datetime(2026,12,8,16,1,tzinfo=KST)
    result=evaluate(now,session_name='nxt_after',venue='NXT',trading_day=True,
        verified_sessions=('nxt_after',),eligible_venues=('NXT',),quote_code='SYNTH',
        quote_at=now,bid=100,ask=101,holdings=held,
        pending=[{'order_id':'synthetic','venue':'KRX'}],reconciled=False,
        previous_session='krx_regular')
    assert result['retained_holdings']=={'SYNTH':2}
    assert result['actions']==[{'kind':'cancel_intent','order_id':'synthetic','venue':'KRX'}]
    assert 'broker_reconciliation_required' in result['blockers']
    assert not result['order_submission_enabled']
