"""Explicit overseas PAPER credentials; never inherit domestic .env values."""
import copy
import hashlib
import re
from pathlib import Path
from dotenv import dotenv_values
from config import Secrets


def prepare_profile(cfg, env_path):
    path = Path(env_path).resolve()
    if not path.is_file():
        raise ValueError('Separate overseas paper credential file is missing')
    values = dotenv_values(path, interpolate=False)
    if values.get('MODE') != 'virtual':
        raise ValueError('Separate profile must explicitly set MODE=virtual')
    names = ('KIS_APP_KEY', 'KIS_APP_SECRET', 'KIS_ACCOUNT_NO', 'KIS_ACCOUNT_PRDT_CD')
    if any(not (values.get(k) or '').strip() for k in names):
        raise ValueError('Separate profile requires all four KIS credential fields; no domestic fallback')
    key, secret, account, product = [values[k].strip() for k in names]
    account = account.replace('-', '')
    if not re.fullmatch(r'\d{8}', account) or not re.fullmatch(r'\d{2}', product):
        raise ValueError('Invalid paper account format')
    if cfg.mode != 'virtual':
        raise ValueError('Only virtual mode is supported')
    domestic_path = cfg.base_dir / '.env'
    if domestic_path.is_file():
        domestic = dotenv_values(domestic_path, interpolate=False)
        domestic_account = (domestic.get('KIS_ACCOUNT_NO') or '').strip().replace('-', '')
        domestic_product = (domestic.get('KIS_ACCOUNT_PRDT_CD') or '01').strip()
        if (account, product) == (domestic_account, domestic_product):
            raise ValueError('Use a separate overseas paper account; current domestic contest account is protected')
    result = copy.deepcopy(cfg)
    fingerprint = hashlib.sha256(('virtual:' + account + ':' + product).encode()).hexdigest()
    root = cfg.base_dir / 'us-profiles'
    root.mkdir(exist_ok=True)
    (root / '.gitignore').write_text('*\n', encoding='utf-8')
    result.base_dir = root / fingerprint
    result.base_dir.mkdir(exist_ok=True)
    result.raw['api']['token_cache_file'] = 'token_cache.json'
    return result, Secrets(key, secret, account, product)
