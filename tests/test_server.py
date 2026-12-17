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


@pytest.mark.parametrize("change",[
    {"risk":{"daily_loss_limit_pct":3.0}}, {"risk":{"max_positions":5}},
    {"risk":{"max_position_pct":20}}, {"risk":{"manage_external_holdings":True}},
    {"risk":{"capital_protection":{"enabled":False}}},
    {"risk":{"capital_protection":{"broker_rates_verified":True}}},
    {"risk":{"capital_protection":{"drawdown_target_pct":1.0}}},
    {"risk":{"capital_protection":{"peak_scope":"policy_start"}}},
    {"risk":{"capital_protection":{"buy_fee_pct":0.0}}},
    {"strategy":{"stop_loss_pct":3.0}}, {"strategy":{"bounded_entry_orders":False}},
    {"ai":{"enabled":True}}, {"ai":{"active_buy":True}}, {"dart":{"enabled":False}},
    {"news_selection":{"enabled":False}}, {"free_news":{"require_fresh":False}},
    {"insights":{"market_block_drop_pct":10}}, {"insights":{"flow_enabled":False}}, {"market":{"open_time":"08:00"}},
])
def test_unreviewed_profile_rejected_on_both_entrypoints(tmp_path,monkeypatch,change):
    import main as bot
    source = tmp_path/"drift.yaml"
    source.write_text(yaml.safe_dump(dict(change,watchlist=["005930"])),encoding="utf-8")
    monkeypatch.setattr(bot,"load_secrets",lambda:pytest.fail("credential access"))
    with pytest.raises(ConfigError):
        prepare_config(source,tmp_path/"state")
    assert not (tmp_path/"state").exists()
    with pytest.raises(ConfigError):
        bot.build_bot(source,skip_confirm=True)


def test_profile_parity(tmp_path,monkeypatch):
    from config import load_domestic_runtime
    from portfolio_replay import Limits
    monkeypatch.delenv("PAPER_VALIDATION_ENABLED",raising=False)
    local = load_domestic_runtime()
    cloud = load_domestic_runtime(prepare_config(ROOT/"config.yaml",tmp_path/"state"))
    from runtime_evidence import config_digest
    assert config_digest(local) == config_digest(cloud)
    assert cloud.strategy == local.strategy
    for k,v in local.risk.items():
        assert cloud.risk[k] == v
    for k in ["ai","free_news","news_selection","dart","insights","market","realtime"]:
        assert cloud.raw[k] == local.raw[k]
    p = local.risk["capital_protection"]
    assert p["enabled"] and not p["broker_rates_verified"]
    risk = Limits()
    assert risk.max_positions == local.risk["max_positions"] == 2
    assert risk.max_entries == p["max_entries_per_day"] == 2
    assert risk.position_pct == local.risk["max_position_pct"] == 5
    assert risk.reserve_pct == local.risk["fee_buffer_pct"] == .6
    assert risk.halt_pct == p["daily_target_pct"]-p["reserve_pct"] == .35
    assert risk.halt_pct == p["drawdown_target_pct"]-p["reserve_pct"]


def test_changing_one_config_cannot_relax_subsequent_loads():
    cfg = load_config()
    cfg.risk["capital_protection"]["enabled"] = False
    cfg.raw["insights"]["market_indexes"].clear()
    fresh = load_config()
    assert fresh.risk["capital_protection"]["enabled"]
    assert fresh.raw["insights"]["market_indexes"] == ["0001","1001"]
