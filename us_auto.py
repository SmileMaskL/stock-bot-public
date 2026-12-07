"""Separate USD paper bot. Run --check first, --run-paper to trade.
State must be retained. Never run on two hosts or trade its symbols manually.
"""
from __future__ import annotations
import argparse
import hashlib
import json
import logging
import math
import signal
import sqlite3
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo
import yaml
from config import load_config, load_secrets
from kis_api import build_client, _validate_symbol, _validate_us_exchange, KISAPIError, OrderUncertainError
from us_auto_api import USPaperAPI, number

ET = ZoneInfo('America/New_York')
LOG = logging.getLogger('us_auto')


def settings(path):
    s = yaml.safe_load(Path(path).read_text(encoding='utf-8'))
    if not isinstance(s, dict) or s.get('enabled') is not True:
        raise ValueError('US auto enabled must be true')
    limits = {'budget_usd': (1, 100000), 'max_order_usd': (1, 10000),
              'max_positions': (1, 10), 'stop_loss_pct': (0.1, 10),
              'take_profit_pct': (0.1, 30), 'daily_loss_pct': (0.1, 10),
              'poll_seconds': (60, 300), 'order_timeout_seconds': (60, 600)}
    for key, (lo, hi) in limits.items():
        v = s.get(key)
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or not lo <= v <= hi:
            raise ValueError('Invalid setting: ' + key)
    if int(s['max_positions']) != s['max_positions'] or s['max_order_usd'] > s['budget_usd']:
        raise ValueError('Invalid position/order limits')
    watch = s.get('watchlist')
    if not isinstance(watch, list) or not 1 <= len(watch) <= 10:
        raise ValueError('watchlist must have 1..10 symbols')
    seen = set()
    for item in watch:
        if not isinstance(item, dict):
            raise ValueError('Invalid watchlist row')
        item['symbol'] = _validate_symbol(item.get('symbol'))
        item['exchange'] = _validate_us_exchange(item.get('exchange'))
        if item['symbol'] in seen:
            raise ValueError('Duplicate symbol')
        seen.add(item['symbol'])
    if not isinstance(s.get('extra_holidays', []), list):
        raise ValueError('extra_holidays must be a list')
    for day in s.get('extra_holidays', []):
        datetime.strptime(day, '%Y-%m-%d')
    return s


class SessionCalendar:
    def __init__(self, extra_holidays=()):
        import exchange_calendars as xcals
        self.xcals, self.extra, self.cache = xcals, set(extra_holidays), {}

    def bounds(self, now):
        day = now.astimezone(ET).date().isoformat()
        if day in self.extra:
            return None
        year = now.astimezone(ET).year
        if year not in self.cache:
            self.cache[year] = self.xcals.get_calendar('XNYS', start=f'{year}-01-01', end=f'{year}-12-31')
        cal = self.cache[year]
        if not cal.is_session(day):
            return None
        return cal.session_open(day).to_pydatetime(), cal.session_close(day).to_pydatetime()


class State:
    def __init__(self, path, fingerprint):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.execute('PRAGMA synchronous=FULL')
        self.db.execute('CREATE TABLE IF NOT EXISTS state (id INTEGER PRIMARY KEY CHECK(id=1), body TEXT NOT NULL)')
        row = self.db.execute('SELECT body FROM state WHERE id=1').fetchone()
        self.data = json.loads(row[0]) if row else {'account': fingerprint, 'positions': {}, 'orders': [],
                  'realized': 0.0, 'day': '', 'baseline': 0.0, 'entries': [], 'kill': False}
        if self.data['account'] != fingerprint:
            self.db.close()
            raise ValueError('US DB account mismatch')
        self.save()

    def save(self):
        with self.db:
            self.db.execute('INSERT OR REPLACE INTO state VALUES (1, ?)', (json.dumps(self.data, allow_nan=False),))

    def close(self):
        self.db.close()


class USBot:
    def __init__(self, api, state, opts, calendar, clock=None):
        self.api, self.state, self.s, self.calendar = api, state, opts, calendar
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.samples, self.last_sample = {}, {}

    @property
    def d(self):
        return self.state.data

    def open_now(self):
        now = self.clock()
        bounds = self.calendar.bounds(now)
        return bool(bounds and bounds[0] <= now < bounds[1] - timedelta(seconds=30))

    def pending(self):
        return [o for o in self.d['orders'] if not o.get('done')]

    def reconcile(self, now):
        pending = self.pending()
        if not pending:
            return
        start = min(o['day'] for o in pending)
        rows = self.api.history(start, now.astimezone(ET).strftime('%Y%m%d'))
        for o in pending:
            if not o.get('odno'):
                # A crash between broker acceptance and storing ODNO cannot be safely auto-matched.
                raise RuntimeError('Uncertain submission: inspect broker history; automatic resubmission blocked')
            found = [r for r in rows if str(r.get('odno', '')).strip().lstrip('0') == o['odno'].lstrip('0')
                     and str(r.get('ord_dt', '')).strip() == o['day']]
            if len(found) != 1:
                raise RuntimeError('Order history missing/ambiguous; keep pending')
            r = found[0]
            if (str(r.get('pdno', '')).strip() != o['symbol'] or
                str(r.get('sll_buy_dvsn_cd', '')).strip() != ('02' if o['side'] == 'BUY' else '01') or
                str(r.get('ovrs_excg_cd', '')).strip() != o['exchange'] or
                str(r.get('tr_crcy_cd', '')).strip() != 'USD'):
                raise RuntimeError('Order identity mismatch')
            filled, left = number(r, 'ft_ccld_qty', True), number(r, 'nccs_qty', True)
            amount = number(r, 'ft_ccld_amt3')
            if number(r, 'ft_ord_qty', True) != o['qty'] or not o['filled'] <= filled <= o['qty'] or filled + left > o['qty']:
                raise RuntimeError('Invalid cumulative fill quantities')
            delta, cost = filled - o['filled'], amount - o['amount']
            if cost < -1e-8 or (delta > 0 and cost <= 0) or (delta == 0 and abs(cost) > 1e-6):
                raise RuntimeError('Invalid cumulative fill amounts')
            if delta:
                p = self.d['positions'].setdefault(o['symbol'], {'qty': 0, 'cost': 0.0, 'exchange': o['exchange']})
                if o['side'] == 'BUY':
                    p['qty'] += delta
                    p['cost'] += cost * 1.0025  # estimated buy fee, conservative USD basis
                else:
                    if delta > p['qty']:
                        raise RuntimeError('Sell exceeds bot position')
                    basis = p['cost'] * delta / p['qty']
                    self.d['realized'] += cost - basis - cost * 0.0025
                    p['qty'] -= delta
                    p['cost'] -= basis
                if not p['qty']:
                    del self.d['positions'][o['symbol']]
                o['filled'], o['amount'] = filled, amount
                self.state.save()
            # Do not mistake an accepted cancellation for completed cancellation.
            status = str(r.get('prcs_stat_name', ''))
            if filled == o['qty'] or (left == 0 and ('취소' in status or '거부' in status)):
                o['done'] = True
                self.state.save()
                continue
            if left and now.timestamp() - o['created'] >= self.s['order_timeout_seconds'] and not o.get('cancel_sent') and self.open_now():
                o['cancel_sent'] = True  # write ahead: ambiguous cancel must not be retried blindly
                self.state.save()
                self.api.cancel(o['symbol'], o['odno'], left, o['exchange'], self.open_now)
                LOG.warning('Cancel requested, awaiting terminal broker status: %s', o['symbol'])

    def submit(self, symbol, exchange, side, qty, price, now):
        if self.pending() or qty < 1 or not self.open_now():
            return
        o = {'symbol': symbol, 'exchange': exchange, 'side': side, 'qty': qty, 'price': price,
             'day': now.astimezone(ET).strftime('%Y%m%d'), 'created': now.timestamp(),
             'filled': 0, 'amount': 0.0, 'done': False}
        self.d['orders'].append(o)
        if side == 'BUY':
            self.d['entries'].append(symbol)
        self.state.save()  # survive crash before/after transmission; never retry uncertain submit
        def guard():
            current = self.clock()
            bounds = self.calendar.bounds(current)
            return bool(self.open_now() and 0 <= (current - now).total_seconds() <= 30
                        and (side == 'SELL' or (bounds and current < bounds[1] - timedelta(minutes=30))))
        try:
            result = self.api.order(symbol, side, qty, price, exchange, guard)
        except OrderUncertainError:
            raise
        except KISAPIError as exc:
            # Common client distinguishes definitive broker rejections from uncertain POSTs.
            o.update(done=True, rejection=exc.msg_cd)
            self.state.save()
            raise
        o['odno'] = result['odno']
        self.state.save()
        LOG.info('%s %s %d @ %.4f USD accepted; not yet filled', side, symbol, qty, price)

    def tick(self):
        now = self.clock()
        self.reconcile(now)
        bounds = self.calendar.bounds(now)
        if not bounds or not bounds[0] <= now < bounds[1] - timedelta(seconds=30):
            return 'closed'
        if self.pending():
            return 'pending'
        watch = {x['symbol']: x['exchange'] for x in self.s['watchlist']}
        watch.update({s: p['exchange'] for s, p in self.d['positions'].items()})
        history = self.api.history((now.astimezone(ET) - timedelta(days=7)).strftime('%Y%m%d'), now.astimezone(ET).strftime('%Y%m%d'))
        known = {(o['day'], o.get('odno', '').lstrip('0')) for o in self.d['orders']}
        for row in history:
            if (str(row.get('pdno', '')).strip() in watch and number(row, 'nccs_qty', True) > 0
                and (str(row.get('ord_dt', '')).strip(), str(row.get('odno', '')).strip().lstrip('0')) not in known):
                raise RuntimeError('External pending order in watchlist; automatic orders blocked')
        holdings = self.api.holdings(watch.values())
        quotes = {s: self.api.quote(s, e) for s, e in watch.items()}
        # Broker lag, manual trades, corporate actions: do not silently adopt or sell external shares.
        for symbol, p in self.d['positions'].items():
            if holdings.get((p['exchange'], symbol), {}).get('qty', 0) != p['qty']:
                raise RuntimeError('Broker/ledger holding mismatch: ' + symbol)
        equity = self.d['realized'] + sum(p['qty'] * quotes[s]['price'] - p['cost'] for s, p in self.d['positions'].items())
        day = now.astimezone(ET).strftime('%Y%m%d')
        if day != self.d['day']:
            self.d.update(day=day, baseline=equity, entries=[], kill=False)
            self.samples.clear()
            self.last_sample.clear()
            self.state.save()
        if equity - self.d['baseline'] <= -self.s['budget_usd'] * self.s['daily_loss_pct'] / 100:
            self.d['kill'] = True
            self.state.save()
        for symbol, p in list(self.d['positions'].items()):
            price = quotes[symbol]['price']
            gain = (price * p['qty'] / p['cost'] - 1) * 100
            closing = now >= bounds[1] - timedelta(minutes=15)
            if self.d['kill'] or closing or gain <= -self.s['stop_loss_pct'] or gain >= self.s['take_profit_pct']:
                qty = min(p['qty'], holdings[(p['exchange'], symbol)]['sellable'])
                limit = round(price * 0.999, 2 if price >= 1 else 4)
                if limit > 0:
                    self.submit(symbol, p['exchange'], 'SELL', qty, limit, now)
                    return 'exit'
        if self.d['kill'] or not bounds[0] + timedelta(minutes=5) <= now < bounds[1] - timedelta(minutes=30):
            return 'entries closed'
        invested = sum(p['cost'] for p in self.d['positions'].values())
        for item in self.s['watchlist']:
            symbol, exchange = item['symbol'], item['exchange']
            price = quotes[symbol]['price']
            last = self.last_sample.get(symbol)
            if last is None or (now - last).total_seconds() > self.s['poll_seconds'] * 2:
                self.samples[symbol] = deque(maxlen=20)
            if last and (now - last).total_seconds() < self.s['poll_seconds']:
                continue
            self.last_sample[symbol] = now
            samples = self.samples[symbol]
            samples.append(price)
            if (len(samples) < 20 or symbol in self.d['entries'] or (exchange, symbol) in holdings or
                len(self.d['positions']) >= self.s['max_positions']):
                continue
            short, long = sum(list(samples)[-5:]) / 5, sum(samples) / 20
            # Sustained intraday trend, bounded daily move; no paid AI needed.
            gain = (price / quotes[symbol]['prev_close'] - 1) * 100
            if not (price > short > long and 0 < gain < 5):
                continue
            limit = round(price * 1.001, 2 if price >= 1 else 4)
            cash, max_qty = self.api.buying_power(symbol, exchange, limit)
            budget = min(self.s['max_order_usd'], self.s['budget_usd'] - invested, cash)
            qty = min(max_qty, int(max(0, budget) / (limit * 1.005)))
            if qty:
                self.submit(symbol, exchange, 'BUY', qty, limit, now)
                return 'entry'
        return 'watching'


def main(argv=None):
    ap = argparse.ArgumentParser(description='US regular-session paper auto trading')
    ap.add_argument('--config', default=str(Path(__file__).with_name('config.yaml')))
    ap.add_argument('--settings', default=str(Path(__file__).with_name('us_auto.yaml')))
    ap.add_argument('--env-file', default=None, help='Local .env path; never upload it')
    ap.add_argument('--profile-env', default=None, help='Isolated overseas PAPER profile; no domestic credential fallback')
    ap.add_argument('--check', action='store_true', help='Read-only broker and calendar check')
    ap.add_argument('--run-paper', action='store_true', help='Enable virtual order submission')
    ap.add_argument('--once', action='store_true')
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    cfg, opts = load_config(args.config), settings(args.settings)
    if cfg.mode != 'virtual':
        raise ValueError('US auto refuses MODE real')
    if args.profile_env:
        if args.env_file:
            raise ValueError('Use profile-env alone')
        from us_profile import prepare_profile
        cfg, secrets = prepare_profile(cfg, args.profile_env)
    else:
        secrets = load_secrets(args.env_file)
    client = build_client(cfg, secrets)
    api = USPaperAPI(client)
    calendar = SessionCalendar(opts.get('extra_holidays', []))
    if args.check or not args.run_paper:
        now = datetime.now(timezone.utc)
        print('US session bounds:', calendar.bounds(now))
        print('Holdings read:', len(api.holdings(x['exchange'] for x in opts['watchlist'])))
        print('History read:', len(api.history(now.astimezone(ET).strftime('%Y%m%d'), now.astimezone(ET).strftime('%Y%m%d'))))
        ready_symbols = []
        for item in opts['watchlist']:
            q = api.quote(item['symbol'], item['exchange'])
            cash, qty = api.buying_power(item['symbol'], item['exchange'], round(q['price'], 2))
            print(item['symbol'], 'quote=', q['price'], 'USD funds available=', cash > 0, 'quantity available=', qty > 0)
            if cash > 0 and qty > 0:
                ready_symbols.append(item['symbol'])
        print('Read-only API connection check complete. No order submitted.')
        if not ready_symbols:
            print('NOT READY: broker reports zero US buying power for all watched symbols.')
            print('Check the linked overseas PAPER account, virtual USD allocation and broker service status.')
            print('Zero buying power alone does not prove that the USD deposit balance is zero.')
            return 2
        print('Buying power available:', ', '.join(ready_symbols))
        print('Actual execution still requires an open session, a strategy signal and broker fills.')
        return 0
    from main import InstanceLock, lock_path_for, keep_system_awake
    fp = hashlib.sha256((cfg.mode + ':' + secrets.account_no + ':' + secrets.account_prdt_cd).encode()).hexdigest()
    lock = InstanceLock()
    # Keep the lock with the persistent ledger: LocalAppData can be inaccessible
    # in a restricted Windows process. All launches must use the same config base.
    if not lock.acquire(cfg.base_dir / ('us-' + fp + '.lock')):
        raise RuntimeError('US state lock unavailable: another bot or folder permission denied')
    state = None
    stopped = False
    def stop(*_):
        nonlocal stopped
        stopped = True
    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    try:
        state = State(cfg.base_dir / 'us-auto.db', fp)
        from logging.handlers import RotatingFileHandler
        handler = RotatingFileHandler(cfg.base_dir / 'us-auto.log', maxBytes=2_000_000, backupCount=3, encoding='utf-8')
        handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(message)s'))
        LOG.addHandler(handler)
        bot = USBot(api, state, opts, calendar)
        keep_system_awake(True)
        LOG.warning('US PAPER ONLY. Keep this host on. No other host/manual orders in these symbols. REST quotes may be delayed.')
        while not stopped:
            try:
                LOG.info('US status: %s', bot.tick())
            except Exception:
                LOG.exception('US cycle failed; no blind order retry. Pending orders retain their block.')
                if args.once:
                    return 1
            if args.once:
                break
            for _ in range(int(opts['poll_seconds'])):
                if stopped:
                    break
                time.sleep(1)
    finally:
        if state:
            if state.data['positions'] or any(not o.get('done') for o in state.data['orders']):
                LOG.warning('Holdings/orders remain. Stopping does NOT cancel orders or liquidate holdings.')
            state.close()
        keep_system_awake(False)
        lock.release()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
