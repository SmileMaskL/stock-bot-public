"""Encrypted checkpoint corruption must never replace an existing ledger."""
import io
import sqlite3
import warnings
import zipfile
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from github_paper_runner import unpack_state


def ledger_bytes(path, value='synthetic-preserved'):
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE sample(value TEXT)')
        db.execute('INSERT INTO sample VALUES (?)', (value,))
    return path.read_bytes()


def archive(entries):
    raw = io.BytesIO()
    with warnings.catch_warnings():
        warnings.simplefilter('ignore', UserWarning)
        with zipfile.ZipFile(raw, 'w', zipfile.ZIP_DEFLATED) as z:
            for name, value in entries:
                # ZipInfo normalizes the Windows separator at construction;
                # preserve the raw entry name to exercise malformed archives.
                entry = zipfile.ZipInfo()
                entry.filename = entry.orig_filename = name
                z.writestr(entry, value)
    key = Fernet.generate_key()
    return Fernet(key).encrypt(raw.getvalue()), key.decode()


def test_missing_ledger_cannot_reuse_previous_destination_ledger(tmp_path):
    target = tmp_path/'restored'; target.mkdir()
    original = ledger_bytes(target/'trades.db')
    payload, key = archive([('reports/new.json', '{}')])
    with pytest.raises(RuntimeError):
        unpack_state(payload, target, key)
    assert (target/'trades.db').read_bytes() == original
    assert not (target/'reports/new.json').exists()


def test_duplicate_ledger_in_checkpoint_is_not_silently_last_wins(tmp_path):
    first = ledger_bytes(tmp_path/'first.db', 'first')
    last = ledger_bytes(tmp_path/'last.db', 'last')
    payload, key = archive([('trades.db', first), ('trades.db', last)])
    target = tmp_path/'restored'
    with pytest.raises(RuntimeError):
        unpack_state(payload, target, key)
    assert not target.exists()


def test_corrupt_ledger_cannot_overwrite_existing_reports(tmp_path):
    target = tmp_path/'restored'; (target/'reports').mkdir(parents=True)
    report = target/'reports/prior.json'; report.write_text('preserved')
    payload, key = archive([('reports/prior.json', 'replacement'), ('trades.db', b'not sqlite')])
    with pytest.raises((RuntimeError, sqlite3.DatabaseError)):
        unpack_state(payload, target, key)
    assert report.read_text() == 'preserved'
    assert not (target/'trades.db').exists()


@pytest.mark.parametrize('name', ['../escape', '/escape', 'logs/../escape', 'logs//item',
    'logs/./item', 'logs\\item', 'logs/C:/item', 'logs', 'reports/', 'TRADES.DB',
    'reports/synthetic?.json', 'reports/synthetic*.json', 'reports/synthetic|.json',
    'reports/synthetic>.json', 'reports/item.', 'reports/item ', 'reports/CON.json',
    'reports/LPT1/file.txt', 'reports/COM¹.json', 'reports/a\x01.json', 'reports/a\x00.json'])
def test_invalid_member_is_rejected_before_any_extraction(tmp_path, name):
    data = ledger_bytes(tmp_path/'source.db')
    payload, key = archive([('trades.db', data), ('reports/first.json', '{}'), (name, 'bad')])
    target = tmp_path/'restored'
    with pytest.raises(RuntimeError):
        unpack_state(payload, target, key)
    assert not target.exists()


@pytest.mark.parametrize('names', [('logs/A.txt','logs/a.txt'),
    ('reports/x', 'reports/x/child'), ('reports/x/child','reports/x')])
def test_alias_and_file_directory_collisions_are_rejected(tmp_path, names):
    data = ledger_bytes(tmp_path/'source.db')
    payload, key = archive([('trades.db', data), *[(n, 'synthetic') for n in names]])
    target = tmp_path/'restored'
    with pytest.raises(RuntimeError):
        unpack_state(payload, target, key)
    assert not target.exists()


@pytest.mark.parametrize('exists', [False, True])
@pytest.mark.parametrize('bad_ledger', [b'not sqlite', b''])
def test_corrupt_ledger_is_checked_in_isolation_before_destination_change(tmp_path, exists, bad_ledger):
    target = tmp_path/'restored'
    if exists: target.mkdir()
    payload, key = archive([('reports/test.json', '{}'), ('trades.db', bad_ledger)])
    with pytest.raises((RuntimeError, sqlite3.DatabaseError)):
        unpack_state(payload, target, key)
    assert target.exists() is exists
    assert not target.exists() or not list(target.iterdir())


@pytest.mark.parametrize('exists', [False, True])
def test_valid_checkpoint_restores_only_after_ledger_validation(tmp_path, exists):
    target = tmp_path/'restored'
    if exists: target.mkdir()
    data = ledger_bytes(tmp_path/'source.db')
    payload, key = archive([('trades.db', data), ('reports/test.json', '{}'),
                            ('logs/nested/test.log', 'synthetic'), ('token_cache.json', '{}')])
    unpack_state(payload, target, key)
    assert (target/'trades.db').read_bytes() == data
    assert (target/'logs/nested/test.log').read_text() == 'synthetic'
    with sqlite3.connect((target/'trades.db').as_uri()+'?mode=ro', uri=True) as db:
        assert db.execute('PRAGMA quick_check').fetchone()[0] == 'ok'


def test_valid_checkpoint_does_not_replace_existing_ledger(tmp_path):
    target=tmp_path/'restored'; target.mkdir()
    old=ledger_bytes(target/'trades.db', 'existing')
    new=ledger_bytes(tmp_path/'new.db', 'new')
    payload,key=archive([('trades.db',new)])
    with pytest.raises(RuntimeError):
        unpack_state(payload,target,key)
    assert (target/'trades.db').read_bytes()==old
