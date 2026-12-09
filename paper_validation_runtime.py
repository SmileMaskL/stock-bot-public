"""Explicitly approved, virtual-only bridge. No approval is created here."""
from copy import deepcopy
import hashlib
import json
import math
import os
import sqlite3
from pathlib import Path

from config import ConfigError
from paper_validation import PaperValidationWindow, PaperValidationError, PaperValidationStorageError


def config_digest(raw):
    """Pin trading behavior, while excluding deployment paths and enable switch."""
    selected = {key: deepcopy(raw.get(key)) for key in
                ('MODE', 'domains', 'strategy', 'risk', 'market', 'loop', 'watchlist',
                 'news_selection', 'free_news', 'dart', 'realtime', 'ai', 'insights', 'backtest')}
    selected['risk'].pop('paper_validation', None)
    return hashlib.sha256(json.dumps(selected, sort_keys=True, separators=(',', ':'),
                                     allow_nan=False).encode()).hexdigest()


def _unique(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise ConfigError('Duplicate paper approval field')
        out[key] = value
    return out


def load_approval(path):
    path = Path(path)
    if path.is_symlink():
        raise ConfigError('Paper approval symlink rejected')
    with path.open('rb') as handle:
        raw = handle.read(16385)
    if len(raw) > 16384:
        raise ConfigError('Paper approval too large')
    def reject(_):
        raise ValueError('Nonfinite approval number')
    result = json.loads(raw.decode('utf-8-sig'), object_pairs_hook=_unique, parse_constant=reject)
    if not isinstance(result, dict):
        raise ConfigError('Paper approval must be an object')
    return result


class PaperValidationCapital:
    """Preserve historical protection; grant only the separately bound exception."""
    storage_error_types = (PaperValidationStorageError, sqlite3.Error)
    validation_error_types = (PaperValidationError,)
    def __init__(self, historical, window, clock):
        self.historical = historical
        self.paper_window = window
        self.clock = clock
        self.p = historical.p
        self.db = historical.db
        self.day = None
        self.latest_equity = None
        self.peak = None
        self._balance = None

    def observe_snapshot(self, day, balance, *, reconciled, now):
        self._balance = (day, deepcopy(balance), reconciled, now)

    def observe(self, day, equity):
        self.day = day
        self.latest_equity = None
        before = self.db.get_daily_state(day)
        halt = self.db.get_meta(self.historical.HALT)
        # Historical.observe normally rewrites the day reason. Inspect first so
        # a manual/other kill can never be relabelled as the approved exception.
        foreign_kill = bool(before.get('kill_switch')) and before.get('kill_reason') != halt
        if not foreign_kill:
            self.historical.observe(day, equity)
        self.peak = self.historical.peak
        snapshot = self._balance
        if (snapshot is None or snapshot[0] != day or not isinstance(equity, (int, float))
                or isinstance(equity, bool) or not math.isfinite(equity)
                or snapshot[1].get('total_equity') != equity):
            return 'Paper validation balance unavailable'
        result = self.paper_window.observe(day, equity, snapshot[1].get('holdings'),
            reconciled=(snapshot[2] is True and not foreign_kill), now=snapshot[3])
        self.latest_equity = equity
        state = self.db.get_daily_state(day)
        if (not self.paper_window.protection_allows(day, now=self.clock()) or (state.get('kill_switch') and
                not self.paper_window.overrides_original_halt(day, state.get('kill_reason'), now=self.clock()))):
            return 'Paper validation protection or approval gate'
        return None

    @property
    def round_trip_cost_pct(self):
        return self.historical.round_trip_cost_pct

    def allow_entry(self, day, gross_target_pct, *, is_real=False, exclude_order_id=None):
        if is_real:
            return False, 'Paper validation cannot authorize live trading'
        okay, reason = self.paper_window.entry_allowed(day, exclude_order_id=exclude_order_id, now=self.clock())
        if not okay:
            return False, reason
        p = self.p
        buy = p['buy_fee_pct'] + p['slippage_each_side_pct']
        sell = p['sell_fee_pct'] + p['sell_tax_pct'] + p['slippage_each_side_pct']
        net = ((1 + gross_target_pct / 100) * (1 - sell / 100) / (1 + buy / 100) - 1) * 100
        return (math.isfinite(net) and net >= p['min_net_target_pct'],
                'Cost target checked using unverified assumptions; not a profit forecast')

    def position_budget(self, day, equity, max_positions):
        if not self.paper_window.is_eligible(day, now=self.clock()):
            return 0.0
        return self.paper_window.budget(equity)


def configure(cfg, risk, recorder, fingerprint, clock):
    request = cfg.risk.get('paper_validation', {})
    if request.get('enabled') is not True:
        return
    if cfg.mode != 'virtual' or os.getenv('GITHUB_REPOSITORY') != 'SmileMaskL/stock-bot-public':
        raise ConfigError('Paper validation is restricted to the approved virtual runner')
    if risk.capital is None or risk.capital.scope != 'historical':
        raise ConfigError('Historical protection must remain enabled')
    if cfg.strategy.get('allow_overnight') is not False or cfg.strategy.get('bounded_entry_orders') is not True:
        raise ConfigError('Paper validation requires bounded intraday orders')
    policy = risk.capital.p
    for key, reviewed in {'buy_fee_pct':0.5, 'sell_fee_pct':0.5, 'sell_tax_pct':0.3,
                       'slippage_each_side_pct':0.1, 'stop_loss_pct':2.0, 'min_net_target_pct':0.3}.items():
        if policy[key] != reviewed:
            raise ConfigError('Paper validation requires the reviewed cost/risk assumptions')
    if float(cfg.strategy['stop_loss_pct']) != 2.0 or policy.get('broker_rates_verified') is not False:
        raise ConfigError('Paper validation cost basis or stop assumption changed')
    if risk.fee_buffer_pct < 0.6:
        raise ConfigError('Paper validation purchase cost reserve missing')
    try:
        approval = load_approval(cfg.path('report_dir') / 'paper-validation-approval.json')
        identity = os.getenv('PAPER_VALIDATION_APPROVAL_ID')
        if not identity or identity != approval.get('approval_id'):
            raise ConfigError('Separate paper validation activation identity missing or mismatched')
        window = PaperValidationWindow(approval, recorder, mode=cfg.mode,
            account_scope=fingerprint, source_commit=os.getenv('GITHUB_SHA', ''),
            config_digest=config_digest(cfg.raw), clock=clock,
            is_trading_day=risk.is_trading_day, enabled=True)
    except (OSError, ValueError, TypeError) as error:
        raise ConfigError('Paper validation approval rejected; historical halt remains') from error
    risk.max_positions = 1
    risk.max_position_pct = min(risk.max_position_pct, 0.5)
    risk.capital = PaperValidationCapital(risk.capital, window, clock)
