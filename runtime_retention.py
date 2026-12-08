"""Expire only dated diagnostic/news files, never trading ledgers or journals."""
from datetime import datetime, timedelta
from pathlib import Path
import re


def prune_generated_files(data, today):
    root = Path(data).resolve()
    removed = 0
    for sub, pattern, days in (
        ('logs', r'bot_(\d{8})\.log', 30),
        ('reports', r'news-(\d{8})\.json', 90),
        ('reports', r'news-evidence-(\d{8})\.json', 90),
    ):
        folder = root / sub
        if folder.is_symlink() or not folder.is_dir():
            continue
        for path in folder.iterdir():
            match = re.fullmatch(pattern, path.name)
            if not match or path.is_symlink() or not path.is_file():
                continue
            # Never follow links outside the selected runtime directory.
            if path.resolve().parent != folder.resolve():
                continue
            try:
                dated = datetime.strptime(match[1], '%Y%m%d').date()
            except ValueError:
                continue
            if dated < today - timedelta(days=days):
                path.unlink()
                removed += 1
    return removed
