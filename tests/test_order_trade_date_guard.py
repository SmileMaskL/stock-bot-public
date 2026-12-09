"""Original-date safety at the real KIS request boundary, without any network."""
from datetime import datetime, timedelta, timezone, tzinfo
import socket
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import requests

import main as main_mod
from config import KST
from kis_api import InvalidOrderError
from market_news import MarketNews, SOURCES
from test_bot import FakeClient, FakeResp, make_bot, make_client, uptrend_bars


DAY = '20250602'
NEXT_DAY = '20250604'  # June 3 is a Korean market holiday.
CASES = [('BUY', False), ('BUY', True), ('SELL', False), ('SELL', True)]


@pytest.fixture(autouse=True)
def no_external_network(monkeypatch):
    def blocked(*args, **kwargs):
        raise AssertionError('External requests are forbidden in synthetic date-guard tests')
    monkeypatch.setattr(socket.socket, 'connect', blocked)
    monkeypatch.setattr(socket.socket, 'connect_ex', blocked)


@pytest.fixture
def order_bot(tmp_path):
    bot, db, clock = make_bot(tmp_path, FakeClient(uptrend_bars()))
    session = MagicMock()
    session.get.side_effect = AssertionError('Unexpected read request')
    session.post.return_value = FakeResp(200, {'rt_cd': '0', 'msg1': 'synthetic response',
        'output': {'ODNO': 'synthetic-order', 'KRX_FWDG_ORD_ORGNO': 'synthetic-origin'}})
    client = make_client(tmp_path, session=session, clock=clock)
    client.get_token = MagicMock(return_value='SYNTHETIC_TOKEN')
    bot.client = client
    bot.notifier = MagicMock()
    bot.log = MagicMock()
    bot.cfg.raw['news_selection'] = {'enabled': False}
    db.save_disclosures([{'rcept_no': '20250602000001', 'rcept_dt': DAY, 'stock_code': '005930',
        'corp_name': 'Synthetic company', 'report_nm': 'Synthetic disclosure', 'severity': 'positive'}])
    bot.dart = SimpleNamespace(last_ok=clock())
    news = MarketNews(tmp_path/'synthetic-news', clock=clock, require_fresh=True)
    news.snapshot = {'schema': 1, 'snapshot_id': 'synthetic-current', 'fetched_at': clock().isoformat(),
                     'sources': {source: 'ok' for source in SOURCES}, 'items': []}
    bot.market_news = news
    db.set_kill_switch(NEXT_DAY, 'Synthetic next-day protection')
    h = SimpleNamespace(bot=bot, db=db, clock=clock, client=client, session=session)
    try:
        yield h
    finally:
        db.close()


def place(h, side, enabled, trade_date=DAY):
    h.bot.cfg.raw['news_selection']['enabled'] = enabled
    return h.bot._place(trade_date, '005930', side, 1, 10000, 'ENTRY' if side == 'BUY' else 'STOP_LOSS')


def next_day(h):
    h.clock.t = datetime(2025, 6, 4, 10, tzinfo=KST)


def assert_original_intent(h, side, status):
    row, = h.db._query('SELECT * FROM orders')
    assert row['trade_date'] == DAY
    assert (row['code'], row['side'], row['qty'], row['filled_qty']) == ('005930', side, 1, 0)
    assert row['status'] == status
    assert h.db._query('SELECT * FROM executions') == []
    assert h.db._query('SELECT * FROM positions') == []
    assert h.db.get_daily_state(NEXT_DAY)['kill_switch'] == 1
    return row


@pytest.mark.parametrize('side,enabled', CASES)
def test_same_kst_day_preserves_normal_order_submission(order_bot, side, enabled):
    h = order_bot
    assert place(h, side, enabled) == 'SUBMITTED'
    assert h.session.post.call_count == 1
    row = assert_original_intent(h, side, 'SUBMITTED')
    assert row['odno'] == 'synthetic-order'
    assert row['ts'] == h.clock().isoformat(timespec='seconds')


@pytest.mark.parametrize('side,enabled', CASES)
@pytest.mark.parametrize('delay', ['token', 'throttle'])
def test_day_rollover_before_first_dispatch_never_posts(order_bot, side, enabled, delay):
    h = order_bot
    if delay == 'token':
        h.client.get_token.side_effect = lambda **kwargs: (next_day(h), 'SYNTHETIC_TOKEN')[1]
    else:
        h.client.throttle.wait = lambda: next_day(h)
    assert place(h, side, enabled) == 'REJECTED'
    h.session.post.assert_not_called()
    assert_original_intent(h, side, 'REJECTED')
    assert not h.bot.risk.lock.is_locked('005930')
    assert h.db._query('SELECT key FROM meta WHERE key GLOB ?', (h.db.ORDER_NEWS_GUARD_PREFIX+'*',)) == []


@pytest.mark.parametrize('side,enabled', CASES)
@pytest.mark.parametrize('retry_kind', ['connect_timeout', 'rate_limit', 'token_refresh'])
def test_retry_rollover_retains_original_uncertainty_and_lock(order_bot, side, enabled, retry_kind):
    h = order_bot
    sent_at = h.clock().isoformat(timespec='seconds')

    def first_post(*args, **kwargs):
        next_day(h)
        if retry_kind == 'connect_timeout':
            raise requests.ConnectTimeout('Synthetic connection failure')
        if retry_kind == 'rate_limit':
            return FakeResp(429, {'rt_cd': '1', 'msg_cd': 'EGW00201', 'msg1': 'synthetic limit'})
        return FakeResp(401, {'rt_cd': '1', 'msg_cd': 'SYNTHETIC_AUTH', 'msg1': 'synthetic token expiry'})

    h.session.post.side_effect = first_post
    assert place(h, side, enabled) == 'UNCERTAIN'
    assert h.session.post.call_count == 1
    row = assert_original_intent(h, side, 'UNCERTAIN')
    assert row['ts'] == sent_at  # no rewrite to the later day or fresh intent
    assert row['odno'] in ('', None)
    assert h.bot.risk.lock.is_locked('005930')
    assert len(h.db.open_orders()) == 1
    assert place(h, side, enabled) == 'SKIPPED'
    assert h.session.post.call_count == 1 and len(h.db.open_orders()) == 1
    records = h.db._query('SELECT key FROM meta WHERE key GLOB ?', (h.db.ORDER_NEWS_GUARD_PREFIX+'*',))
    assert len(records) == int(side == 'BUY' and enabled)


@pytest.mark.parametrize('side,enabled', CASES)
def test_rollover_during_journal_write_still_blocks_first_http(order_bot, monkeypatch, side, enabled):
    h = order_bot
    original = h.db.mark_order_sent
    def mark_then_roll(*args):
        original(*args)
        next_day(h)
    monkeypatch.setattr(h.db, 'mark_order_sent', mark_then_roll)
    assert place(h, side, enabled) == 'REJECTED'
    h.session.post.assert_not_called()
    row = assert_original_intent(h, side, 'REJECTED')
    assert row['ts'].startswith('2025-06-02T')
    assert not h.bot.risk.lock.is_locked('005930')


@pytest.mark.parametrize('enabled', [False, True])
@pytest.mark.parametrize('prior_attempt', [False, True])
def test_date_change_during_capital_rejection_preserves_dispatch_history(order_bot, enabled, prior_attempt):
    h = order_bot
    calls = 0
    def allow_entry(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == (3 if prior_attempt else 2):
            next_day(h)
            return False, 'Synthetic capital rejection'
        return True, ''
    h.bot.risk.capital = SimpleNamespace(allow_entry=allow_entry, latest_equity=1_000_000,
        position_budget=lambda *args: 200_000)
    h.session.post.return_value = FakeResp(429, {'rt_cd': '1', 'msg_cd': 'EGW00201'})
    expected = 'UNCERTAIN' if prior_attempt else 'REJECTED'
    assert place(h, 'BUY', enabled) == expected
    assert h.session.post.call_count == int(prior_attempt)
    assert_original_intent(h, 'BUY', expected)
    assert h.bot.risk.lock.is_locked('005930') is prior_attempt


@pytest.mark.parametrize('failure,side,enabled', [('capture', 'BUY', True),
    *[('journal', side, enabled) for side, enabled in CASES],
    ('capital', 'BUY', False), ('capital', 'BUY', True)])
@pytest.mark.parametrize('prior_attempt', [False, True])
@pytest.mark.parametrize('error_type', [ValueError, InvalidOrderError])
def test_rollover_with_guard_exception_never_erases_prior_dispatch(order_bot, monkeypatch,
        failure, side, enabled, prior_attempt, error_type):
    h = order_bot
    original_sent_at = h.clock().isoformat(timespec='seconds')
    calls = 0
    fail_at = (2 if prior_attempt else 1) + int(failure == 'capital')

    def failing(original):
        def call(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == fail_at:
                next_day(h)
                raise error_type('Synthetic failure simultaneous with date rollover')
            return original(*args, **kwargs)
        return call

    if failure == 'capture':
        monkeypatch.setattr(main_mod, 'deepcopy', failing(main_mod.deepcopy))
    elif failure == 'journal':
        monkeypatch.setattr(h.db, 'mark_order_sent', failing(h.db.mark_order_sent))
    else:
        h.bot.risk.capital = SimpleNamespace(allow_entry=failing(lambda *args, **kwargs: (True, '')),
            latest_equity=1_000_000, position_budget=lambda *args: 200_000)

    h.session.post.return_value = FakeResp(429, {'rt_cd': '1', 'msg_cd': 'EGW00201'})
    expected = 'UNCERTAIN' if prior_attempt else 'REJECTED'
    assert place(h, side, enabled) == expected
    assert calls == fail_at
    assert h.session.post.call_count == int(prior_attempt)
    row = assert_original_intent(h, side, expected)
    assert h.bot.risk.lock.is_locked('005930') is prior_attempt
    assert len(h.db.open_orders()) == int(prior_attempt)
    if prior_attempt:
        assert row['ts'] == original_sent_at
        assert row['odno'] in ('', None)
    # Failed captures/transactions cannot invent a second send or news proof.
    records = h.db._query('SELECT key FROM meta WHERE key GLOB ?', (h.db.ORDER_NEWS_GUARD_PREFIX+'*',))
    assert len(records) == int(prior_attempt and side == 'BUY' and enabled)
    assert not h.db._conn.in_transaction


@pytest.mark.parametrize('side,enabled', CASES)
@pytest.mark.parametrize('raw_day', [None, 20250602, '', '2025-06-02', '2025062', '20250230',
                                   '２０２５０６０２', '20250602 ', '20250604', '20250530'])
def test_stale_or_malformed_original_date_creates_no_order(order_bot, side, enabled, raw_day):
    h = order_bot
    assert place(h, side, enabled, raw_day) == 'SKIPPED'
    h.session.post.assert_not_called()
    assert h.db._query('SELECT * FROM orders') == []
    assert not h.bot.risk.lock.is_locked('005930')
    assert h.db.get_daily_state(NEXT_DAY)['kill_switch'] == 1


@pytest.mark.parametrize('side,enabled', CASES)
def test_clock_in_previous_local_date_uses_kst_intent_and_entry_time(order_bot, side, enabled):
    h = order_bot
    h.clock.t = h.clock().astimezone(timezone(timedelta(hours=-5)))
    assert h.clock().strftime('%Y%m%d') == '20250601'
    assert place(h, side, enabled) == 'SUBMITTED'
    assert h.session.post.call_count == 1
    row = assert_original_intent(h, side, 'SUBMITTED')
    assert row['ts'] == '2025-06-02T10:00:00+09:00'


class UnknownTimezone(tzinfo):
    def utcoffset(self, dt):
        return None


@pytest.mark.parametrize('bad_clock', [None, '2025-06-02T10:00:00+09:00',
    datetime(2025, 6, 2, 10, tzinfo=UnknownTimezone())])
@pytest.mark.parametrize('stage', ['initial', 'after_token'])
@pytest.mark.parametrize('side', ['BUY', 'SELL'])
def test_unknown_clock_never_reaches_order_transport(order_bot, bad_clock, stage, side):
    h = order_bot
    if stage == 'initial':
        h.clock.t = bad_clock
    else:
        def token(**kwargs):
            h.clock.t = bad_clock
            return 'SYNTHETIC_TOKEN'
        h.client.get_token.side_effect = token
    assert place(h, side, False) == ('SKIPPED' if stage == 'initial' else 'REJECTED')
    h.session.post.assert_not_called()
    assert not h.bot.risk.lock.is_locked('005930')


@pytest.mark.parametrize('side', ['BUY', 'SELL'])
def test_naive_kst_clock_keeps_existing_compatibility(order_bot, side):
    h = order_bot
    h.bot.market_news = None
    h.clock.t = h.clock().replace(tzinfo=None)
    assert place(h, side, False) == 'SUBMITTED'
    assert h.session.post.call_count == 1
    assert_original_intent(h, side, 'SUBMITTED')
