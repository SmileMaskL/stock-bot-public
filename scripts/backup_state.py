"""Consistent SQLite/WAL backup. Never upload backups to GitHub."""
from datetime import datetime, timezone
from pathlib import Path
import argparse
import sqlite3
import time

def backup(source: Path, destination: Path) -> Path:
    if not source.is_file():
        raise FileNotFoundError(source)
    destination.mkdir(parents=True, exist_ok=True)
    target = destination / ('trades-' + datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ') + '.db')
    try:
        with sqlite3.connect(source.resolve().as_uri() + '?mode=ro', uri=True, timeout=30) as src:
            with sqlite3.connect(target) as dst:
                src.backup(dst)
                if dst.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
                    raise RuntimeError('Backup integrity check failed')
    except Exception:
        target.unlink(missing_ok=True)
        raise
    target.chmod(0o600)
    for old in sorted(destination.glob('trades-????????T????????????Z.db'), reverse=True)[14:]:
        old.unlink()
    return target

if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--source', type=Path, default=Path('/data/trades.db'))
    parser.add_argument('--destination', type=Path, default=Path('/data/backups'))
    parser.add_argument('--loop', type=int, default=0)
    args = parser.parse_args()
    if args.loop and args.loop < 60:
        parser.error('--loop must be at least 60 seconds')
    while True:
        try:
            print(backup(args.source, args.destination), flush=True)
        except Exception as exc:
            print(f'Backup failed: {type(exc).__name__}', flush=True)
            if not args.loop:
                raise SystemExit(1)
        if not args.loop:
            break
        time.sleep(args.loop)
