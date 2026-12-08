from pathlib import Path
import sqlite3
import pytest
import yaml
from config import ConfigError, load_config
from server_runner import prepare_config, main
from scripts.backup_state import backup

ROOT = Path(__file__).resolve().parents[1]

def test_free_server_config(tmp_path):
    prepared = prepare_config(ROOT / 'config.yaml', tmp_path / 'state')
    cfg = load_config(prepared)
    assert cfg.mode == 'virtual'
    assert cfg.risk['daily_loss_limit_pct']==0.5
    assert cfg.risk['max_positions']==2
    assert cfg.risk['max_position_pct']==5.0
    policy=cfg.risk['capital_protection']
    assert policy['enabled'] and policy['peak_scope']=='historical'
    assert policy['drawdown_target_pct']==0.5 and policy['reserve_pct']==0.15
    assert policy['broker_rates_verified'] is False
    assert cfg.ai['enabled'] is False
    assert cfg.ai['provider'] == 'api'
    assert cfg.path('db_file') == tmp_path / 'state' / 'trades.db'
    assert cfg.document_dir == tmp_path / 'state' / 'journal'

def test_real_server_rejected(tmp_path):
    raw = yaml.safe_load((ROOT / 'config.yaml').read_text(encoding='utf-8'))
    raw['MODE'] = 'real'
    source = tmp_path / 'config.yaml'
    source.write_text(yaml.safe_dump(raw), encoding='utf-8')
    with pytest.raises(ConfigError):
        prepare_config(source, tmp_path / 'state')

def test_requires_single_host_ack(monkeypatch):
    monkeypatch.delenv('STOCKBOT_SINGLE_HOST_CONFIRMED', raising=False)
    assert main() == 2

def test_sqlite_backup_reads_wal(tmp_path):
    source = tmp_path / 'trades.db'
    conn = sqlite3.connect(source)
    try:
        conn.execute('PRAGMA journal_mode=WAL')
        conn.execute('CREATE TABLE orders(id INTEGER)')
        conn.execute('INSERT INTO orders VALUES(7)')
        conn.commit()
        target = backup(source, tmp_path / 'backups')
        with sqlite3.connect(target) as restored:
            assert restored.execute('SELECT id FROM orders').fetchall() == [(7,)]
    finally:
        conn.close()

def test_missing_db_not_created(tmp_path):
    with pytest.raises(FileNotFoundError):
        backup(tmp_path / 'missing.db', tmp_path / 'backups')
    assert not (tmp_path / 'missing.db').exists()
