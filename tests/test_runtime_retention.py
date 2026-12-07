from datetime import date
from pathlib import Path
from runtime_retention import prune_generated_files


def test_only_expired_allowlisted_generated_files_removed(tmp_path):
    names = ['trades.db', 'token_cache.json', 'logs/bot_20261001.log',
             'logs/bot_20261207.log', 'logs/bot_20261107.log', 'logs/bot_20269999.log',
             'logs/manual.log', 'reports/news-20260101.json', 'reports/news-20261207.json',
             'reports/latest-audit.json', 'journal/old-trades.txt', 'backups/trades.db']
    for name in names:
        p = tmp_path/name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b'preserve-me')
    assert prune_generated_files(tmp_path, date(2026,12,7)) == 2
    for name in names:
        p = tmp_path/name
        if name in ('logs/bot_20261001.log', 'reports/news-20260101.json'):
            assert not p.exists()
        else:
            assert p.read_bytes() == b'preserve-me'
    assert prune_generated_files(tmp_path, date(2026,12,7)) == 0


def test_unknown_directories_and_nested_files_untouched(tmp_path):
    p = tmp_path/'logs'/'nested'/'bot_20200101.log'
    p.parent.mkdir(parents=True)
    p.write_bytes(b'keep')
    assert prune_generated_files(tmp_path, date(2026,12,7)) == 0
    assert p.read_bytes() == b'keep'
