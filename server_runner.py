"""Virtual-only server entrypoint with persistent state and no paid AI calls."""
import os
from pathlib import Path
import sys
import yaml
from config import ConfigError, load_config, validate_config

def prepare_config(source: Path, data_dir: Path) -> Path:
    cfg = load_config(source)
    if cfg.mode != 'virtual':
        raise ConfigError('Server profile supports virtual accounts only')
    raw = cfg.raw
    data_dir = data_dir.resolve()
    data_dir.mkdir(parents=True, exist_ok=True)
    raw['paths'].update(log_dir=str(data_dir / 'logs'), db_file=str(data_dir / 'trades.db'),
                        report_dir=str(data_dir / 'reports'))
    raw['api']['token_cache_file'] = str(data_dir / 'token_cache.json')
    raw['document']['dir'] = str(data_dir / 'journal')
    raw['ai']['enabled'] = False
    raw['ai']['provider'] = 'api'
    raw['news_selection']={'enabled':True}
    raw['free_news'] = {'enabled': True, 'require_fresh': True}
    raw['strategy']['bounded_entry_orders'] = True
    # Absent by default. This switch alone never authorizes an exception:
    # a private approval pinned to account, source, config and dates is required.
    raw['risk']['paper_validation'] = {'enabled': os.getenv('PAPER_VALIDATION_ENABLED') == 'true'}
    # User's 0.5% goals; 0.15 percentage-point reserve is a planning margin,
    # never a guaranteed cap. Rates below are conservative assumptions, not a tariff.
    raw['risk'].update(daily_loss_limit_pct=0.5,max_positions=2,max_position_pct=5.0,fee_buffer_pct=0.6)
    raw['risk']['capital_protection']={
        'enabled':True,'peak_scope':'historical','daily_target_pct':0.5,'drawdown_target_pct':0.5,'reserve_pct':0.15,
        'buy_fee_pct':0.5,'sell_fee_pct':0.5,'sell_tax_pct':0.3,'slippage_each_side_pct':0.1,
        'stop_loss_pct':float(raw['strategy']['stop_loss_pct']), 'min_net_target_pct':0.3,
        'max_entries_per_day':2,'broker_rates_verified':False,
        'cost_basis':'conservative_unverified_assumptions_v1'}
    validate_config(raw)
    target = data_dir / 'server-runtime.yaml'
    temp = target.with_suffix('.tmp')
    temp.write_text(yaml.safe_dump(raw, allow_unicode=True, sort_keys=False), encoding='utf-8')
    temp.replace(target)
    return target

def main():
    if os.getenv('STOCKBOT_SINGLE_HOST_CONFIRMED') != 'yes':
        print('Stop the laptop bot AND its scheduled task before enabling this server.')
        return 2
    try:
        target = prepare_config(Path(__file__).with_name('config.yaml'),
                                Path(os.getenv('STOCKBOT_DATA_DIR', '/data')))
    except (ConfigError, OSError) as exc:
        print(f'Server configuration rejected: {exc}')
        return 2
    os.execv(sys.executable, [sys.executable, str(Path(__file__).with_name('main.py')),
                             '--config', str(target)])
    return 0

if __name__ == '__main__':
    raise SystemExit(main())
