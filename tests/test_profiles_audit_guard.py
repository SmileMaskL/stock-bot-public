import sqlite3
from types import SimpleNamespace
import pytest
from us_profile import prepare_profile
from entry_guard import guard_entry
from strategy import EntrySignal
from contest_audit import audit


def profile(tmp_path, account='12345678', mode='virtual'):
    p = tmp_path / 'overseas.env'
    p.write_text(f'MODE={mode}\nKIS_APP_KEY=paper-key\nKIS_APP_SECRET=paper-secret\nKIS_ACCOUNT_NO={account}\nKIS_ACCOUNT_PRDT_CD=01\n')
    return p


def test_profile_isolates_accounts_and_does_not_mutate_domestic(tmp_path):
    cfg = SimpleNamespace(mode='virtual', base_dir=tmp_path, raw={'api': {'token_cache_file': 'domestic.json'}})
    first, secrets = prepare_profile(cfg, profile(tmp_path))
    second, _ = prepare_profile(cfg, profile(tmp_path, '87654321'))
    assert first.base_dir != second.base_dir != cfg.base_dir
    assert first.raw['api']['token_cache_file'] == 'token_cache.json'
    assert cfg.raw['api']['token_cache_file'] == 'domestic.json'
    assert secrets.account_no == '12345678'


def test_profile_missing_values_never_inherit_domestic(tmp_path, monkeypatch):
    monkeypatch.setenv('KIS_APP_KEY', 'domestic-secret')
    p = tmp_path / 'empty.env'
    p.write_text('MODE=virtual\n')
    with pytest.raises(ValueError, match='no domestic fallback'):
        prepare_profile(None, p)


def test_profile_refuses_real(tmp_path):
    with pytest.raises(ValueError, match='MODE=virtual'):
        prepare_profile(None, profile(tmp_path, mode='real'))


def test_profile_refuses_domestic_account_reuse(tmp_path):
    (tmp_path / '.env').write_text('KIS_ACCOUNT_NO=12345678\nKIS_ACCOUNT_PRDT_CD=01\n')
    cfg = SimpleNamespace(mode='virtual', base_dir=tmp_path)
    with pytest.raises(ValueError, match='domestic contest account is protected'):
        prepare_profile(cfg, profile(tmp_path))


@pytest.mark.parametrize('price,expected', [(100, True), (101, True), (102, False), (float('nan'), False)])
def test_guard_threshold_and_invalid_price(price, expected):
    assert guard_entry(EntrySignal(True, 'entry', 100), price, 1).buy is expected


def test_guard_does_not_create_a_buy():
    original = EntrySignal(False, 'trend failed', 100)
    assert guard_entry(original, 100) is original


def test_audit_excludes_test_and_reflects_costs(tmp_path):
    p = tmp_path / 'trades.db'
    with sqlite3.connect(p) as db:
        db.execute('CREATE TABLE executions (id INTEGER,ts TEXT,trade_date TEXT,code TEXT,side TEXT,qty INTEGER,price REAL,reason TEXT,pnl REAL)')
        db.execute('CREATE TABLE daily_reports (trade_date TEXT)')
        db.executemany('INSERT INTO executions VALUES (?,?,?,?,?,?,?,?,?)', [
            (1,'1','20261207','A','BUY',10,100,'ENTRY',None),
            (2,'2','20261207','A','SELL',10,100.1,'EOD_CLOSE',1),
            (3,'3','20261207','B','BUY',1,100,'TEST_ORDER',None),
            (4,'4','20261207','B','SELL',1,101,'TEST_ORDER',1)])
    before = p.read_bytes()
    report = audit(p)
    assert report['completed_strategy_trades_excludes_test_and_external'] == 1
    assert report['gross_pnl'] == 1
    assert report['estimated_net_pnl'] < 0
    assert p.read_bytes() == before
