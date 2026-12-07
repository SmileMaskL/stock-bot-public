import io
import json
import sqlite3
import zipfile
from datetime import datetime
from zoneinfo import ZoneInfo
import pytest
from cryptography.fernet import Fernet, InvalidToken
from github_paper_runner import pack_state, unpack_state, eligible, State

def test_wal_encrypted_backup_preserves_uncheckpointed_rows(tmp_path):
    data = tmp_path/'data'; data.mkdir()
    db = sqlite3.connect(data/'trades.db')
    db.execute('PRAGMA journal_mode=WAL')
    db.execute('CREATE TABLE private_data(value TEXT)')
    db.execute('INSERT INTO private_data VALUES (?)', ('sensitive-placeholder',))
    db.commit()
    key = Fernet.generate_key().decode()
    payload = pack_state(data, key)
    assert b'sensitive-placeholder' not in payload
    restored = tmp_path/'restored'
    unpack_state(payload, restored, key)
    with sqlite3.connect(restored/'trades.db') as check:
        assert check.execute('SELECT value FROM private_data').fetchone() == ('sensitive-placeholder',)
    db.close()

@pytest.mark.parametrize('path', ['../escape', '/escape', 'logs/../../escape', 'logs\\escape', '.env'])
def test_reject_archive_paths(tmp_path, path):
    out=io.BytesIO()
    with zipfile.ZipFile(out,'w') as z: z.writestr(path, 'data')
    key=Fernet.generate_key()
    with pytest.raises(RuntimeError):
        unpack_state(Fernet(key).encrypt(out.getvalue()), tmp_path/'out', key.decode())

def test_wrong_key_fails(tmp_path):
    with pytest.raises(InvalidToken):
        unpack_state(Fernet(Fernet.generate_key()).encrypt(b'data'), tmp_path, Fernet.generate_key().decode())

@pytest.mark.parametrize('change', [{'owner':'laptop'}, {'dirty':True}, {'schema':2}, {'enabled_until':'2026-12-06'}])
def test_fail_closed_controls(change):
    meta={'schema':1,'owner':'github','dirty':False,'enabled_until':'2026-12-20'}
    meta.update(change)
    with pytest.raises(RuntimeError): eligible(meta,'1','am',datetime(2026,12,7,tzinfo=ZoneInfo('Asia/Seoul')))

def test_completed_segment_not_repeated():
    meta={'schema':1,'owner':'github','dirty':False,'enabled_until':'2026-12-20','completed':['2026-12-07:am']}
    now=datetime(2026,12,7,tzinfo=ZoneInfo('Asia/Seoul'))
    assert eligible(meta,'1','am',now) is False
    assert eligible(meta,'1','pm',now) is True

def test_extension_after_contest_still_requires_exclusive_clean_state():
    meta={'schema':1,'owner':'github','dirty':False,'enabled_until':'2026-12-20'}
    now=datetime(2027,1,4,tzinfo=ZoneInfo('Asia/Seoul'))
    with pytest.raises(RuntimeError): eligible(meta,'1','am',now)
    assert eligible(meta,'1','am',now,continue_after_contest=True)
    for change in ({'dirty':True},{'owner':'laptop'}):
        with pytest.raises(RuntimeError): eligible({**meta,**change},'1','am',now,continue_after_contest=True)
    meta['completed']=['2027-01-04:am']
    assert not eligible(meta,'1','am',now,continue_after_contest=True)

def test_private_audit_failure_does_not_print_private_output(tmp_path,monkeypatch,capsys):
    from github_paper_runner import private_audit
    import subprocess
    def fail(*args,**kwargs):
        assert kwargs['stdout'] is sink
        assert kwargs['stderr']==subprocess.STDOUT
        raise subprocess.TimeoutExpired('private analysis',60)
    monkeypatch.setattr('github_paper_runner.subprocess.run',fail)
    with (tmp_path/'private.log').open('wb') as sink:
        assert private_audit(tmp_path,sink) is False
    assert capsys.readouterr().out==''

def test_push_failure_is_not_suppressed(tmp_path, monkeypatch):
    (tmp_path/'control.json').write_text(json.dumps({'dirty':False}))
    state=State(tmp_path)
    calls=[]
    def fake_git(folder,*args):
        calls.append(args)
        if args[0]=='push': raise RuntimeError('conflict')
    monkeypatch.setattr('github_paper_runner.git',fake_git)
    state.meta['dirty']=True
    with pytest.raises(RuntimeError): state.publish()
    assert calls[-1] == ('push','origin','HEAD:runtime-state')
    assert not any('--force' in call for call in calls)
