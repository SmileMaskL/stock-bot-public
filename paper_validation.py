"""Approval-scoped, disabled-by-default domestic PAPER validation window.

This module never submits orders, changes legacy protection, or approves live
trading. Its append-only journal must commit before any caller sends an order.
Loss thresholds are protective triggers, not a guarantee against gaps or fees.
"""
from contextlib import contextmanager
from copy import deepcopy
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
import hashlib
import json
import re

from config import KST
from kis_api import krx_tick

SCHEMA = 1
MAX_INTENTS = 3
MAX_DAILY_INTENTS = 1
EXPOSURE_FRACTION = Decimal('0.005')
MAX_EXPOSURE_KRW = Decimal('50000')
LOSS_TARGET_FRACTION = Decimal('0.001')
STOP_FRACTION = Decimal('0.0007')
BUY_BUFFER_FRACTION = Decimal('0.006')
UNVERIFIED_COST_FRACTION = Decimal('0.015')
PRICE_STOP_FRACTION = Decimal('0.02')
MAX_SPREAD_FRACTION = Decimal('0.002')
BALANCE_MAX_AGE_SECONDS = 60
QUOTE_MAX_AGE_SECONDS = 5
OPEN = frozenset(('PENDING_SUBMIT', 'SUBMITTED', 'PARTIAL', 'UNCERTAIN'))
TERMINAL = frozenset(('FILLED', 'CANCELLED', 'REJECTED', 'EXPIRED'))
APPROVAL_FIELDS = frozenset(('schema', 'approved', 'approval_id', 'mode', 'account_scope',
    'source_commit', 'config_digest', 'approved_at', 'trade_dates', 'initial_equity',
    'original_peak', 'original_halt'))


class PaperValidationError(RuntimeError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


class PaperValidationStorageError(PaperValidationError):
    """Fatal safety-state uncertainty: callers must retain dirty ownership."""


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False)


def _unique(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError('Duplicate JSON key')
        value[key] = item
    return value


def _decode(raw):
    if not isinstance(raw, str) or len(raw) > 128*1024:
        raise ValueError('Invalid journal size')
    return json.loads(raw, object_pairs_hook=_unique,
                      parse_constant=lambda _: (_ for _ in ()).throw(ValueError('Invalid number')))


def _number(value, *, positive=False, signed=False):
    if isinstance(value, bool) or not isinstance(value, (int, float, str, Decimal)) or len(str(value)) > 64:
        raise PaperValidationError('invalid_numeric_evidence')
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise PaperValidationError('invalid_numeric_evidence') from None
    if (not result.is_finite() or abs(result) > Decimal('1e15')
            or (result and result.adjusted() < -10)
            or (not signed and result < 0) or (positive and result <= 0)):
        raise PaperValidationError('invalid_numeric_evidence')
    return result


def _stamp(value):
    try:
        stamp = datetime.fromisoformat(value) if isinstance(value, str) else value
        if not isinstance(stamp, datetime) or stamp.tzinfo is None or stamp.utcoffset() is None:
            raise ValueError('Unknown timezone')
        return stamp.astimezone(KST)
    except (TypeError, ValueError, OverflowError):
        raise PaperValidationError('invalid_observation_time') from None


def _day(value):
    if not isinstance(value, str) or not re.fullmatch(r'[0-9]{8}', value):
        raise PaperValidationError('invalid_trade_date')
    try:
        return date.fromisoformat(value[:4]+'-'+value[4:6]+'-'+value[6:])
    except ValueError:
        raise PaperValidationError('invalid_trade_date') from None


def _code(value):
    return isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9._-]{1,20}', value) is not None


def _holdings(rows):
    if not isinstance(rows, list):
        raise PaperValidationError('holdings_unverified')
    result, seen = [], set()
    for row in rows:
        if (not isinstance(row, dict) or not _code(row.get('code')) or row['code'] in seen
                or type(row.get('qty')) is not int or row['qty'] < 0):
            raise PaperValidationError('holdings_unverified')
        seen.add(row['code'])
        if row['qty']:
            result.append({'code': row['code'], 'qty': row['qty'],
                'current_price': str(_number(row.get('current_price'), positive=True)),
                'avg_price': str(_number(row.get('avg_price'), positive=True))})
    return result


class PaperValidationWindow:
    PREFIX = 'paper_validation:v1:'

    def __init__(self, approval, recorder, *, mode, account_scope, source_commit,
                 config_digest, clock, is_trading_day, enabled=False):
        self.db, self.clock, self.is_trading_day = recorder, clock, is_trading_day
        self.enabled = enabled is True
        self._fatal = False
        self.approval = None
        if enabled is not True and enabled is not False:
            raise PaperValidationError('invalid_enable_switch')
        if not self.enabled:
            return
        if (mode != 'virtual' or not isinstance(approval, dict) or set(approval) != APPROVAL_FIELDS
                or type(approval.get('schema')) is not int or approval['schema'] != SCHEMA
                or approval.get('approved') is not True or approval.get('mode') != 'virtual'
                or not isinstance(approval.get('approval_id'), str)
                or re.fullmatch(r'[A-Za-z0-9_-]{1,64}', approval['approval_id']) is None
                or not isinstance(account_scope, str) or not account_scope or len(account_scope) > 128
                or approval.get('account_scope') != account_scope
                or not isinstance(source_commit, str) or re.fullmatch(r'[0-9a-f]{40}', source_commit) is None
                or approval.get('source_commit') != source_commit
                or not isinstance(config_digest, str) or re.fullmatch(r'[0-9a-f]{64}', config_digest) is None
                or approval.get('config_digest') != config_digest):
            raise PaperValidationError('approval_identity_invalid')
        current, approved = _stamp(clock()), _stamp(approval['approved_at'])
        dates = approval['trade_dates']
        try:
            if not isinstance(dates, list) or len(dates) != 3:
                raise ValueError('Three dates required')
            parsed = [date.fromisoformat(item) for item in dates]
        except (TypeError, ValueError):
            raise PaperValidationError('approval_dates_invalid') from None
        if (not isinstance(dates, list) or len(dates) != 3 or len(set(dates)) != 3
                or any(d.isoformat() != value for d, value in zip(parsed, dates))
                or parsed != sorted(parsed) or approved > current or parsed[0] < approved.date()
                or any(d.weekday() >= 5 or is_trading_day(d) is not True for d in parsed)):
            raise PaperValidationError('approval_dates_invalid')
        consecutive = [parsed[0]+timedelta(days=offset) for offset in range(31)
                       if (parsed[0]+timedelta(days=offset)).weekday() < 5
                       and is_trading_day(parsed[0]+timedelta(days=offset)) is True][:3]
        if consecutive != parsed:
            raise PaperValidationError('approval_dates_not_consecutive')
        _number(approval['initial_equity'], positive=True)
        if not isinstance(approval['original_peak'], str):
            raise PaperValidationError('original_protection_unverified')
        _number(approval['original_peak'], positive=True)
        if not isinstance(approval['original_halt'], str) or not approval['original_halt'].strip():
            raise PaperValidationError('original_protection_unverified')
        self.approval = deepcopy(approval)
        self.prefix = self.PREFIX+approval['approval_id']+':'
        self.manifest = _json(self.approval)
        with self._transaction():
            self._identity()
            existing = self.db.get_meta(self.prefix+'manifest')
            if existing is None:
                if self.db._query('SELECT key FROM meta WHERE key GLOB ?', (self.prefix+'*',)):
                    raise PaperValidationStorageError('window_manifest_missing')
                self.db._exec('INSERT INTO meta(key,value) VALUES (?,?)', (self.prefix+'manifest', self.manifest))
                self.db._exec('INSERT INTO meta(key,value) VALUES (?,?)',
                              (self.prefix+'head', _json({'seq':0, 'sha256':''})))
            elif existing != self.manifest:
                raise PaperValidationError('approval_manifest_changed')
            self._check_revoked(self._load())

    @contextmanager
    def _transaction(self):
        if self._fatal:
            raise PaperValidationStorageError('window_storage_unavailable')
        try:
            with self.db.transaction():
                yield
        except PaperValidationStorageError:
            self._fatal = True
            raise
        except PaperValidationError:
            raise
        except Exception:
            self._fatal = True
            raise PaperValidationStorageError('window_storage_unavailable') from None

    def _identity(self):
        a = self.approval
        if _json(a) != self.manifest:
            raise PaperValidationStorageError('approval_in_memory_changed')
        if (self.db.get_meta('account') != a['account_scope']
                or self.db.get_meta('capital_peak_v1') != a['original_peak']
                or self.db.get_meta('capital_drawdown_halt_v1') != a['original_halt']):
            raise PaperValidationError('original_protection_changed')

    def _load(self):
        if _json(self.approval) != self.manifest:
            raise PaperValidationStorageError('approval_in_memory_changed')
        if self.db.get_meta(self.prefix+'manifest') != self.manifest:
            raise PaperValidationStorageError('window_manifest_changed')
        state = {'active': False, 'halted': False, 'halt_reason': None, 'peak': str(self.approval['initial_equity']),
                 'daily_starts': {}, 'observation': None, 'reservations': {},
                 'baseline_order_id': None, 'baseline_execution_id': None, 'seq': 0, 'hash': ''}
        rows = self.db._query('SELECT key,value FROM meta WHERE key GLOB ? ORDER BY key', (self.prefix+'event:*',))
        try:
            keys = {row['key'] for row in self.db._query('SELECT key FROM meta WHERE key GLOB ?', (self.prefix+'*',))}
            if keys != {self.prefix+'manifest', self.prefix+'head'} | {row['key'] for row in rows}:
                raise ValueError('Unknown window journal key')
            for index, row in enumerate(rows, 1):
                event = _decode(row['value'])
                digest = event.pop('sha256')
                if (set(event) != {'seq', 'previous', 'kind', 'data'} or type(event['seq']) is not int
                        or row['key'] != self.prefix+f'event:{index:08d}' or event['seq'] != index
                        or event['previous'] != state['hash']
                        or hashlib.sha256(_json(event).encode()).hexdigest() != digest):
                    raise ValueError('Invalid event sequence')
                kind, data = event['kind'], event['data']
                if kind == 'activate':
                    if (state['active'] or state['halted'] or set(data) != {'order_id', 'execution_id'}
                            or any(type(data[k]) is not int or data[k] < 0 for k in data)):
                        raise ValueError('Repeated activation')
                    state.update(active=True, baseline_order_id=data['order_id'], baseline_execution_id=data['execution_id'])
                elif kind == 'observe':
                    if (not state['active'] or set(data) != {'day', 'equity', 'holdings', 'observed_at'}
                            or _day(data['day']).isoformat() not in self.approval['trade_dates']
                            or _stamp(data['observed_at']).strftime('%Y%m%d') != data['day']):
                        raise ValueError('Observation before activation')
                    _number(data['equity'], positive=True)
                    _holdings(data['holdings'])
                    state['observation'] = data
                    state['daily_starts'].setdefault(data['day'], data['equity'])
                    state['peak'] = str(max(_number(state['peak']), _number(data['equity'])))
                elif kind == 'reserve':
                    identifier = str(data['order_id'])
                    if (identifier in state['reservations'] or not state['active'] or state['halted']
                            or type(data['order_id']) is not int or data['order_id'] <= state['baseline_order_id']
                            or type(data['qty']) is not int or data['qty'] <= 0 or not _code(data['code'])
                            or data['side'] != 'BUY' or data['order_type'] != 'LIMIT'
                            or _day(data['trade_date']).isoformat() not in self.approval['trade_dates']
                            or _stamp(data['reserved_at']).strftime('%Y%m%d') != data['trade_date']
                            or len(state['reservations']) >= MAX_INTENTS
                            or any(r['trade_date'] == data['trade_date'] for r in state['reservations'].values())):
                        raise ValueError('Repeated reservation')
                    _number(data['limit_price'], positive=True)
                    state['reservations'][identifier] = data
                elif kind == 'halt':
                    if state['halted']:
                        raise ValueError('Repeated halt')
                    state.update(halted=True, halt_reason=data['reason'])
                else:
                    raise ValueError('Unknown journal event')
                state.update(seq=index, hash=digest)
            if self.db.get_meta(self.prefix+'head') != _json({'seq':state['seq'], 'sha256':state['hash']}):
                raise ValueError('Window head does not match its journal')
        except Exception:
            raise PaperValidationStorageError('window_journal_integrity') from None
        return state

    def _append(self, state, kind, data):
        event = {'seq': state['seq']+1, 'previous': state['hash'], 'kind': kind, 'data': data}
        event['sha256'] = hashlib.sha256(_json(event).encode()).hexdigest()
        self.db._exec('INSERT INTO meta(key,value) VALUES (?,?)',
                      (self.prefix+f"event:{event['seq']:08d}", _json(event)))
        result = self.db._exec('UPDATE meta SET value=? WHERE key=? AND value=?',
            (_json({'seq':event['seq'], 'sha256':event['sha256']}), self.prefix+'head',
             _json({'seq':state['seq'], 'sha256':state['hash']})))
        if result.rowcount != 1:
            raise PaperValidationStorageError('window_head_changed')
        return self._load()

    def _halt(self, state, reason):
        return state if state['halted'] else self._append(state, 'halt', {'reason': reason})

    def _check_revoked(self, state):
        # Presence is intentional: empty strings, NULL, or a false-looking value
        # never reverse a revocation. Removing the marker cannot undo this event.
        if self.db._query('SELECT key FROM meta WHERE key=?',
                ('paper_validation_revoked:'+self.approval['approval_id'],)):
            return self._halt(state, 'approval_revoked')
        return state

    def _orders(self, state):
        rows = [dict(row) for row in self.db._query('SELECT * FROM orders ORDER BY id')]
        if any(row['status'] not in OPEN | TERMINAL for row in rows):
            raise PaperValidationError('order_state_unverified')
        for key, reservation in state['reservations'].items():
            matching = [row for row in rows if str(row['id']) == key]
            if len(matching) != 1 or any(matching[0].get(field) != reservation[field]
                    for field in ('code', 'qty', 'trade_date', 'side', 'order_type')):
                raise PaperValidationStorageError('reserved_order_identity_changed')
            if _number(matching[0]['price']) != _number(reservation['limit_price']):
                raise PaperValidationStorageError('reserved_order_identity_changed')
        for row in rows:
            if row['status'] in OPEN:
                if (type(row['qty']) is not int or type(row['filled_qty']) is not int
                        or not 0 <= row['filled_qty'] <= row['qty'] or row['qty'] <= 0
                        or row['side'] not in ('BUY', 'SELL') or not _code(row['code'])):
                    raise PaperValidationError('order_state_unverified')
                if row['order_type'] not in ('MARKET', 'LIMIT'):
                    raise PaperValidationError('order_state_unverified')
                _number(row['price'], positive=row['order_type'] == 'LIMIT')
        return rows

    def _execution_account(self, state, orders, held):
        """Bound equity increases to our reserved entries and reconciled exits.

        Gross realized P/L is an upper bound, never an assertion that estimated
        fees are the actual charged costs. Outside deposits cannot refill limits.
        """
        executions = self.db._query('SELECT * FROM executions WHERE id>? ORDER BY id',
                                    (state['baseline_execution_id'],))
        by_id = {row['id']: row for row in orders}
        inventory, totals, realized = {}, {}, Decimal(0)
        for execution in executions:
            row = dict(execution)
            order = by_id.get(row['order_id'])
            if (not order or order['id'] <= state['baseline_order_id']
                    or row['side'] not in ('BUY', 'SELL')
                    or any(row[field] != order[field] for field in ('code', 'side', 'trade_date'))
                    or type(row['qty']) is not int or row['qty'] <= 0
                    or _day(row['trade_date']).isoformat() not in self.approval['trade_dates']):
                raise PaperValidationError('external_execution_requires_review')
            price = _number(row['price'], positive=True)
            totals[order['id']] = totals.get(order['id'], 0)+row['qty']
            if totals[order['id']] > order['qty'] or totals[order['id']] > order['filled_qty']:
                raise PaperValidationError('execution_quantity_unverified')
            quantity, cost = inventory.get(row['code'], (0, Decimal(0)))
            if row['side'] == 'BUY':
                if str(order['id']) not in state['reservations']:
                    raise PaperValidationError('external_execution_requires_review')
                inventory[row['code']] = (quantity+row['qty'], cost+price*row['qty'])
            else:
                if quantity < row['qty']:
                    raise PaperValidationError('external_execution_requires_review')
                gross = (price-cost/quantity)*row['qty']
                if abs(_number(row['pnl'], signed=True)-gross) > Decimal('0.01'):
                    raise PaperValidationError('execution_pnl_unverified')
                realized += gross
                inventory[row['code']] = (quantity-row['qty'], cost*(quantity-row['qty'])/quantity)
        if any(row['id'] > state['baseline_order_id'] and
               (type(row['filled_qty']) is not int or row['filled_qty'] < 0
                or row['filled_qty'] != totals.get(row['id'], 0)) for row in orders):
            raise PaperValidationError('execution_quantity_unverified')
        expected = {code: values for code, values in inventory.items() if values[0]}
        if {row['code']:row['qty'] for row in held} != {code:values[0] for code,values in expected.items()}:
            raise PaperValidationError('holding_execution_mismatch')
        unrealized = sum((_number(row['current_price'])*row['qty']-expected[row['code']][1]
                          for row in held), Decimal(0))
        return realized, unrealized

    def _protection_blockers(self, state, day, now):
        self._identity()
        current = _stamp(now)
        requested = _day(day)
        reasons = []
        clock_now = _stamp(self.clock())
        if (not 0 <= (clock_now-current).total_seconds() <= QUOTE_MAX_AGE_SECONDS
                or current.date() != clock_now.date() or current < _stamp(self.approval['approved_at'])):
            reasons.append('evaluation_time_unverified')
        if (requested != current.date() or requested.isoformat() not in self.approval['trade_dates']
                or self.is_trading_day(requested) is not True):
            reasons.append('outside_approved_date')
        if not state['active']:
            reasons.append('flat_activation_required')
        if state['halted']:
            reasons.append(state['halt_reason'])
        observed = state['observation']
        if (not observed or observed['day'] != day
                or not 0 <= (current-_stamp(observed['observed_at'])).total_seconds() <= BALANCE_MAX_AGE_SECONDS):
            reasons.append('fresh_reconciled_balance_required')
        daily = self.db._query('SELECT kill_switch,kill_reason FROM daily_state WHERE trade_date=?', (day,))
        if daily and daily[0]['kill_switch'] and daily[0]['kill_reason'] != self.approval['original_halt']:
            reasons.append('unrelated_daily_halt')
        rows = self._orders(state)
        if any(row['status'] == 'UNCERTAIN' for row in rows):
            reasons.append('uncertain_order')
        return reasons

    def _blockers(self, state, day, now, *, exclude_order_id=None):
        reasons = self._protection_blockers(state, day, now)
        rows = self._orders(state)
        observed = state['observation']
        if state['active']:
            intents = [row for row in rows if row['id'] > state['baseline_order_id'] and row['side'] == 'BUY'
                       and row['id'] != exclude_order_id]
            if any(_day(row['trade_date']).isoformat() not in self.approval['trade_dates'] for row in intents):
                reasons.append('unapproved_order_activity')
            if len(intents) >= MAX_INTENTS:
                reasons.append('window_intent_limit')
            if sum(row['trade_date'] == day for row in intents) >= MAX_DAILY_INTENTS:
                reasons.append('daily_intent_limit')
        if any(row['status'] in OPEN and row['id'] != exclude_order_id for row in rows):
            reasons.append('pending_order_requires_review')
        if observed and observed['holdings']:
            reasons.append('existing_exposure')
        return reasons

    def _budget(self, state, equity=None):
        observation = state['observation']
        if not state['active'] or state['halted'] or observation is None:
            return Decimal(0)
        observed = _number(observation['equity'], positive=True)
        current = min(observed, _number(equity, positive=True)) if equity is not None else observed
        initial = _number(self.approval['initial_equity'], positive=True)
        floor = max(initial, _number(state['peak']), _number(state['daily_starts'][observation['day']]))*(1-STOP_FRACTION)
        risk_budget = max(Decimal(0), current-floor)/(PRICE_STOP_FRACTION+UNVERIFIED_COST_FRACTION)
        return max(Decimal(0), min(initial*EXPOSURE_FRACTION, current*EXPOSURE_FRACTION,
                                   MAX_EXPOSURE_KRW, risk_budget))

    def observe(self, day, equity, holdings, *, reconciled, now):
        if not self.enabled:
            return self.snapshot()
        with self._transaction():
            self._identity()
            state = self._check_revoked(self._load())
            if state['halted']:
                return self._result(state, [state['halt_reason']])
            try:
                current, observed = _stamp(self.clock()), _stamp(now)
                requested, amount, held = _day(day), _number(equity, positive=True), _holdings(holdings)
                if requested.isoformat() not in self.approval['trade_dates'] or requested != current.date():
                    if requested > date.fromisoformat(self.approval['trade_dates'][-1]):
                        state = self._halt(state, 'window_expired')
                    return self._result(state, ['outside_approved_date'])
                if (reconciled is not True or observed.date() != requested
                        or not 0 <= (current-observed).total_seconds() <= BALANCE_MAX_AGE_SECONDS):
                    raise PaperValidationError('reconciliation_or_balance_stale')
                if self.is_trading_day(requested) is not True:
                    raise PaperValidationError('trading_day_unverified')
                orders = self._orders(state)
                if any(row['status'] == 'UNCERTAIN' for row in orders):
                    raise PaperValidationError('uncertain_order')
                if not state['active']:
                    if held or any(row['status'] in OPEN for row in orders):
                        raise PaperValidationError('flat_activation_required')
                    if amount != _number(self.approval['initial_equity']):
                        raise PaperValidationError('activation_equity_mismatch')
                    execution_id = self.db._query('SELECT COALESCE(MAX(id),0) AS n FROM executions')[0]['n']
                    state = self._append(state, 'activate', {'order_id': max([row['id'] for row in orders], default=0),
                                                           'execution_id': execution_id})
                if len(held) > 1:
                    raise PaperValidationError('multiple_symbol_exposure')
                prior = state['observation']
                if prior and observed < _stamp(prior['observed_at']):
                    raise PaperValidationError('balance_time_regressed')
                if prior and prior['day'] != day and (prior['holdings'] or held):
                    raise PaperValidationError('overnight_exposure')
                realized, unrealized = self._execution_account(state, orders, held)
                if amount > _number(self.approval['initial_equity'])+realized+unrealized+Decimal('0.01'):
                    raise PaperValidationError('unexplained_equity_increase')
                state = self._append(state, 'observe', {'day': day, 'equity': str(amount),
                    'holdings': held, 'observed_at': observed.isoformat()})
                floor = max(_number(self.approval['initial_equity']), _number(state['peak']),
                            _number(state['daily_starts'][day]))*(1-STOP_FRACTION)
                if amount <= floor:
                    state = self._halt(state, 'window_loss_trigger')
                if held and sum(_number(row['current_price'])*row['qty']*(1+BUY_BUFFER_FRACTION) for row in held) > self._budget(state):
                    state = self._halt(state, 'exposure_budget_exceeded')
                reasons = self._blockers(state, day, current)
            except PaperValidationStorageError:
                raise
            except PaperValidationError as exc:
                state = self._halt(state, exc.code)
                reasons = [exc.code]
            return self._result(state, reasons)

    def _result(self, state, blockers):
        return {'enabled': True, 'active': state['active'], 'halted': state['halted'],
                'halt_reason': state['halt_reason'], 'eligible': not blockers, 'blockers': list(blockers),
                'budget': float(self._budget(state)), 'live_authorized': False}

    def snapshot(self):
        if not self.enabled:
            return {'enabled': False, 'active': False, 'halted': False, 'eligible': False,
                    'blockers': ['window_disabled'], 'budget': 0.0, 'live_authorized': False}
        with self._transaction():
            self._identity()
            state = self._check_revoked(self._load())
            current = _stamp(self.clock())
            result = self._result(state, self._blockers(state, current.strftime('%Y%m%d'), current))
            result.update(approval_id=self.approval['approval_id'], reservations=len(state['reservations']),
                          observation=deepcopy(state['observation']), window_peak=float(_number(state['peak'])))
            return result

    def entry_allowed(self, day, exclude_order_id=None, now=None):
        if not self.enabled:
            return False, 'window_disabled'
        with self._transaction():
            reasons = self._blockers(self._check_revoked(self._load()), day, self.clock() if now is None else now,
                                     exclude_order_id=exclude_order_id)
            return (not reasons, reasons[0] if reasons else 'paper_window_checks_passed')

    def is_eligible(self, day, now=None):
        return self.entry_allowed(day, now=now)[0]

    def protection_allows(self, day, now=None):
        """A healthy approved window may manage an existing position or intent.

        Entry quotas and existing exposure restrict BUY, not ordinary protection
        or exits. Unknown/uncertain evidence and every halt still fail closed.
        """
        if not self.enabled:
            return False
        with self._transaction():
            return not self._protection_blockers(self._check_revoked(self._load()), day,
                                                self.clock() if now is None else now)

    def overrides_original_halt(self, day, reason=None, now=None):
        if not self.enabled or (reason is not None and reason != self.approval['original_halt']):
            return False
        return self.protection_allows(day, now=now)

    def budget(self, equity=None):
        if not self.enabled:
            return 0.0
        with self._transaction():
            self._identity()
            return float(self._budget(self._check_revoked(self._load()), equity))

    def reserve(self, order_id, code, qty, limit_price, day, quote, now):
        if not self.enabled:
            raise PaperValidationError('window_disabled')
        with self._transaction():
            state = self._load()
            if self.db._query('SELECT key FROM meta WHERE key=?',
                    ('paper_validation_revoked:'+self.approval['approval_id'],)):
                # A caller-owned transaction may roll back a halt journal. Do
                # not force an independent commit: preserve dirty ownership via
                # a sticky fatal error instead. Ordinary eligibility probes
                # record the permanent halt in their own committed transaction.
                self._fatal = True
                raise PaperValidationStorageError('late_revocation_requires_reconciliation')
            current = _stamp(self.clock())
            if _stamp(now) != current:
                if not 0 <= (current-_stamp(now)).total_seconds() <= QUOTE_MAX_AGE_SECONDS:
                    raise PaperValidationError('reservation_time_stale')
            reasons = self._blockers(state, day, current, exclude_order_id=order_id)
            if reasons:
                raise PaperValidationError(reasons[0])
            if type(order_id) is not int or order_id <= 0 or not _code(code) or type(qty) is not int or qty <= 0:
                raise PaperValidationError('order_identity_invalid')
            price = _number(limit_price, positive=True)
            rows = self.db._query('SELECT * FROM orders WHERE id=?', (order_id,))
            if (len(rows) != 1 or rows[0]['status'] != 'PENDING_SUBMIT' or rows[0]['side'] != 'BUY'
                    or rows[0]['order_type'] != 'LIMIT' or rows[0]['code'] != code or rows[0]['qty'] != qty
                    or rows[0]['trade_date'] != day or _number(rows[0]['price']) != price
                    or order_id <= state['baseline_order_id']):
                raise PaperValidationError('order_identity_invalid')
            if not isinstance(quote, dict) or quote.get('code') != code:
                raise PaperValidationError('quote_unverified')
            bid, ask = _number(quote.get('bid'), positive=True), _number(quote.get('ask'), positive=True)
            stamp = _stamp(quote.get('observed_at'))
            if (stamp.date() != current.date() or not 0 <= (current-stamp).total_seconds() <= QUOTE_MAX_AGE_SECONDS
                    or bid > ask or (ask-bid)/((ask+bid)/2) > MAX_SPREAD_FRACTION
                    or price < bid or price > ask
                    or any(value != int(value) or int(value) % krx_tick(float(value)) for value in (bid, ask, price))):
                raise PaperValidationError('quote_or_limit_invalid')
            exposure = price*qty*(1+BUY_BUFFER_FRACTION)
            if exposure > self._budget(state):
                raise PaperValidationError('exposure_budget_exceeded')
            payload = {'order_id': order_id, 'code': code, 'qty': qty, 'trade_date': day, 'side': 'BUY',
                       'order_type': 'LIMIT', 'limit_price': str(price), 'reserved_at': current.isoformat()}
            prior = state['reservations'].get(str(order_id))
            if prior:
                if any(prior[key] != payload[key] for key in payload if key != 'reserved_at'):
                    raise PaperValidationStorageError('reservation_identity_changed')
                return True
            self._append(state, 'reserve', payload)
            return True
