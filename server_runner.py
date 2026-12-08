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
    raw['free_news'] = {'enabled': True, 'require_fresh': True}
    raw['strategy']['bounded_entry_orders'] = True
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
