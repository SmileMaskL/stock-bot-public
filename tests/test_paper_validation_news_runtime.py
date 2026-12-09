"""Offline news-enabled paper approval at the real KIS transport guard."""
from contextlib import contextmanager
from datetime import datetime, timedelta
import json
import socket
import sqlite3
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import requests
import test_bot as bot_fixtures

from capital_guard import CapitalGuard
from config import KST
from main import SUBMITTED, ReconciliationStatePersistenceError
from logger import TradeRecorder
from market_news import MarketNews, SOURCES
from paper_validation import PaperValidationStorageError
from paper_validation_runtime import configure, config_digest
from test_bot import FakeClient, FakeResp, make_bot, make_client, uptrend_bars


@pytest.fixture(autouse=True)
def no_external_network(monkeypatch):
    def blocked(*args, **kwargs):
        raise AssertionError('External network forbidden in synthetic paper/news tests')
    monkeypatch.setattr(socket.socket, 'connect', blocked)
    monkeypatch.setattr(socket.socket, 'connect_ex', blocked)


def news_snapshot(clock, label):
    return {'schema': 1, 'snapshot_id': label, 'policy_version': 'synthetic-v1',
        'fetched_at': clock().isoformat(), 'sources': {source: 'ok' for source in SOURCES},
        'items': [{'source': 'fed', 'title': 'Synthetic FOMC statement',
                   'published_at': (clock()-timedelta(hours=2)).isoformat(),
                   'policy_decision': True, 'url': 'https://www.federalreserve.gov/synthetic'}]}


def accepted():
    return FakeResp(200, {'rt_cd': '0', 'msg_cd': 'SYNTHETIC_OK', 'msg1': 'synthetic response',
        'output': {'ODNO': 'synthetic-order', 'KRX_FWDG_ORD_ORGNO': 'synthetic-origin'}})


@pytest.fixture
def paper_news_bot(tmp_path, monkeypatch):
    monkeypatch.setattr(bot_fixtures, 'TradeRecorder',
                        lambda path, reports: TradeRecorder(tmp_path/'synthetic.sqlite', reports))
    balance_client = FakeClient(uptrend_bars())
    bot, db, clock = make_bot(tmp_path, balance_client, watchlist=('005930', '000660'),
        now=datetime(2026, 12, 10, 10, tzinfo=KST), fee_buffer_pct=.6)
    policy = dict(enabled=True, peak_scope='historical', daily_target_pct=.5,
        drawdown_target_pct=.5, reserve_pct=.15, buy_fee_pct=.5, sell_fee_pct=.5,
        sell_tax_pct=.3, slippage_each_side_pct=.1, stop_loss_pct=2., min_net_target_pct=.3,
        max_entries_per_day=2, broker_rates_verified=False)
    # News is enabled BEFORE digest creation and activation, not patched into an
    # already-approved configuration. The real selection/guard code runs below.
    bot.cfg.raw['news_selection'] = {'enabled': True}
    bot.cfg.raw['paths']['report_dir'] = str(tmp_path/'reports')
    bot.cfg.raw['risk'].update(paper_validation={'enabled': True}, capital_protection=policy)
    bot.cfg.raw['strategy'].update(allow_overnight=False, bounded_entry_orders=True, stop_loss_pct=2.)
    db.bind_account('synthetic-virtual-account')
    db.set_meta('capital_peak_v1', '10100000')
    bot.risk.capital = CapitalGuard(policy, db)
    bot.risk.init_day('20261210', balance_client.cash)
    bot.risk.capital.observe('20261210', balance_client.cash)
    saved = {k: db.get_meta(k) for k in ('capital_peak_v1', 'capital_drawdown_halt_v1')}
    approval = dict(schema=1, approved=True, approval_id='synthetic-news-window', mode='virtual',
        account_scope='synthetic-virtual-account', source_commit='a'*40,
        config_digest=config_digest(bot.cfg.raw), approved_at=(clock()-timedelta(minutes=1)).isoformat(),
        trade_dates=['2026-12-10', '2026-12-11', '2026-12-14'], initial_equity=balance_client.cash,
        original_peak=saved['capital_peak_v1'], original_halt=saved['capital_drawdown_halt_v1'])
    folder = tmp_path/'reports'
    folder.mkdir(exist_ok=True)
    (folder/'paper-validation-approval.json').write_text(json.dumps(approval), encoding='utf-8')
    monkeypatch.setenv('PAPER_VALIDATION_APPROVAL_ID', approval['approval_id'])
    monkeypatch.setenv('GITHUB_REPOSITORY', 'SmileMaskL/stock-bot-public')
    monkeypatch.setenv('GITHUB_SHA', 'a'*40)
    configure(bot.cfg, bot.risk, db, 'synthetic-virtual-account', clock)
    db.save_disclosures([
        {'rcept_no':'20261210000001', 'rcept_dt':'20261210', 'stock_code':'005930',
         'corp_name':'Synthetic A', 'report_nm':'Synthetic positive disclosure', 'severity':'positive'},
        {'rcept_no':'20261210000002', 'rcept_dt':'20261210', 'stock_code':'000660',
         'corp_name':'Synthetic B', 'report_nm':'Synthetic negative disclosure', 'severity':'negative'}])
    bot.dart = SimpleNamespace(last_ok=clock())
    news = MarketNews(tmp_path/'news', clock=clock, require_fresh=True)
    news.snapshot = news_snapshot(clock, 'synthetic-A')
    bot.market_news = news
    bot.feed = SimpleNamespace(connected=True)
    bot.log = MagicMock()
    bot.notifier = MagicMock()
    session = MagicMock()
    session.get.side_effect = AssertionError('Unexpected real-client read request')
    session.post.return_value = accepted()
    client = make_client(tmp_path, session=session, clock=clock)
    client._token = 'SYNTHETIC_TOKEN'
    client._token_expires = clock()+timedelta(hours=24)
    client.get_balance = balance_client.get_balance
    client.get_paper_orderbook = lambda code: {'code':code, 'bid':10000, 'ask':10010,
        'observed_at':clock().isoformat(), 'received_at':clock().isoformat(), 'market':'KRX', 'supported':True}
    bot.client = client
    balance = bot._sync_balance('20261210')
    assert bot.risk.check_daily_loss('20261210', balance['total_equity']) is False
    h = SimpleNamespace(bot=bot, db=db, clock=clock, client=client, session=session,
        news=news, saved=saved, window=bot.risk.capital.paper_window,
        db_path=db._conn.execute('PRAGMA database_list').fetchone()[2])
    try:
        yield h
    finally:
        db.close()


def buy(h):
    return h.bot._place('20261210', '005930', 'BUY', 1, 10000, 'ENTRY / initial synthetic-A', limit_price=10000)


def evidence(h, conn=None):
    query = h.db._query if conn is None else lambda sql, args: conn.execute(sql, args).fetchall()
    return [json.loads(row['value']) for row in query(
        'SELECT value FROM meta WHERE key GLOB ? ORDER BY key', (h.db.ORDER_NEWS_GUARD_PREFIX+'*',))]


def reservations(h, conn=None):
    query = h.db._query if conn is None else lambda sql, args: conn.execute(sql, args).fetchall()
    events = [json.loads(row['value']) for row in query(
        'SELECT value FROM meta WHERE key GLOB ? ORDER BY key', (h.window.prefix+'event:*',))]
    return [row for row in events if row['kind'] == 'reserve']


def assert_committed(h, expected_attempts):
    assert not h.db._conn.in_transaction
    # An independent connection proves visibility after COMMIT, rather than
    # merely seeing writes made by the writer's uncommitted transaction.
    with sqlite3.connect(h.db_path) as reader:
        reader.row_factory = sqlite3.Row
        records = evidence(h, reader)
        reserved = reservations(h, reader)
        assert len(records) == expected_attempts
        assert len(reserved) == 1
        row = reader.execute('SELECT * FROM orders').fetchone()
        assert row['status'] == 'PENDING_SUBMIT'
        assert row['id'] == reserved[0]['data']['order_id'] == records[-1]['order_id']
        assert row['ts'] == h.clock().isoformat(timespec='seconds')
    return records


def test_news_enabled_buy_commits_reservation_and_exact_news_before_post(paper_news_bot):
    h = paper_news_bot
    posts = []
    def post(*args, **kwargs):
        records = assert_committed(h, 1)
        assert records[0]['observation']['macro']['snapshot_id'] == 'synthetic-A'
        assert records[0]['observation']['selection']['candidates'][0]['evidence'] == ['20261210000001']
        assert records[0]['phase'] == 'pre_dispatch_intent'
        assert records[0]['broker_acceptance'] == 'unknown'
        posts.append(True)
        return accepted()
    h.session.post.side_effect = post
    assert buy(h) == SUBMITTED
    assert len(posts) == 1
    assert {k:h.db.get_meta(k) for k in h.saved} == h.saved
    assert h.db.get_daily_state('20261210')['kill_switch'] == 1


@pytest.mark.parametrize('kind', ['connect_timeout', 'rate_limit', 'token_refresh'])
def test_transport_retries_share_one_reservation_but_capture_each_news_context(paper_news_bot, kind):
    h = paper_news_bot
    posts = []
    def token(force=False):
        if not force:
            h.clock.t += timedelta(seconds=1)
            h.news.snapshot = news_snapshot(h.clock, 'synthetic-B' if not posts else 'synthetic-C')
        return 'SYNTHETIC_TOKEN'
    h.client.get_token = token
    def post(*args, **kwargs):
        records = assert_committed(h, len(posts)+1)
        posts.append(records[-1])
        if len(posts) == 1:
            if kind == 'connect_timeout':
                raise requests.ConnectTimeout('Synthetic safe connection failure')
            status = 429 if kind == 'rate_limit' else 401
            return FakeResp(status, {'rt_cd':'1', 'msg_cd':'SYNTHETIC_RETRY'})
        return accepted()
    h.session.post.side_effect = post
    assert buy(h) == SUBMITTED
    assert len(reservations(h)) == 1
    assert [row['attempt'] for row in evidence(h)] == [1, 2]
    assert [row['observation']['macro']['snapshot_id'] for row in evidence(h)] == ['synthetic-B', 'synthetic-C']
    assert len(posts) == h.session.post.call_count == 2


@pytest.mark.parametrize('failure', ['news_insert', 'mark_sent', 'commit'])
def test_news_storage_failure_rolls_back_reservation_and_evidence_and_stops(paper_news_bot, monkeypatch, failure):
    h = paper_news_bot
    original_exec, original_mark, original_tx = h.db._exec, h.db.mark_order_sent, h.db.transaction
    marked = []
    def fail_insert(sql, args=()):
        if sql.startswith('INSERT INTO meta') and str(args[0]).startswith(h.db.ORDER_NEWS_GUARD_PREFIX):
            raise sqlite3.OperationalError('Synthetic news insert failure')
        return original_exec(sql, args)
    def mark(*args):
        original_mark(*args)
        marked.append(True)
        if failure == 'mark_sent':
            raise sqlite3.OperationalError('Synthetic mark failure after update')
    @contextmanager
    def fail_commit():
        outer = not h.db._conn.in_transaction
        with original_tx():
            yield
            if outer and marked:
                raise sqlite3.OperationalError('Synthetic outer commit failure')
    if failure == 'news_insert':
        monkeypatch.setattr(h.db, '_exec', fail_insert)
    else:
        monkeypatch.setattr(h.db, 'mark_order_sent', mark)
        if failure == 'commit':
            monkeypatch.setattr(h.db, 'transaction', fail_commit)
    with pytest.raises(ReconciliationStatePersistenceError):
        buy(h)
    h.session.post.assert_not_called()
    assert reservations(h) == []
    assert evidence(h) == []
    assert h.bot._fatal_reconciliation_error is not None
    assert h.db.open_orders()[0]['status'] == 'PENDING_SUBMIT'


def test_news_enabled_outer_transaction_cannot_reach_transport(paper_news_bot):
    h = paper_news_bot
    with pytest.raises(ReconciliationStatePersistenceError):
        with h.db.transaction():
            buy(h)
    h.session.post.assert_not_called()
    assert reservations(h) == []
    assert evidence(h) == []
    assert h.bot._fatal_reconciliation_error is not None


@pytest.mark.parametrize('error_type', [PaperValidationStorageError, sqlite3.OperationalError])
def test_final_news_guard_storage_failure_is_fatal_not_rejected(paper_news_bot, monkeypatch, error_type):
    h = paper_news_bot
    final_guard = []
    original = h.bot.risk.is_kill_switch
    def token(force=False):
        final_guard.append(True)
        return 'SYNTHETIC_TOKEN'
    def failing_kill(*args, **kwargs):
        if final_guard:
            assert h.db.open_orders()[0]['status'] == 'PENDING_SUBMIT'
            raise error_type('synthetic_final_guard_storage_failure')
        return original(*args, **kwargs)
    h.client.get_token = token
    monkeypatch.setattr(h.bot.risk, 'is_kill_switch', failing_kill)
    with pytest.raises(ReconciliationStatePersistenceError):
        buy(h)
    h.session.post.assert_not_called()
    assert h.bot._fatal_reconciliation_error is not None
    assert h.db.open_orders()[0]['status'] == 'PENDING_SUBMIT'
    assert reservations(h) == [] and evidence(h) == []


@pytest.mark.parametrize('at_final_guard', [False, True])
@pytest.mark.parametrize('error_type', [PaperValidationStorageError, sqlite3.OperationalError])
def test_news_selection_storage_failure_preserves_fatal_state(paper_news_bot, monkeypatch,
                                                               at_final_guard, error_type):
    h = paper_news_bot
    final_guard = []
    original = h.db.set_meta
    def token(force=False):
        final_guard.append(True)
        return 'SYNTHETIC_TOKEN'
    def fail_selection(key, value):
        if key.startswith('news_selection:') and (not at_final_guard or final_guard):
            raise error_type('synthetic_selection_storage_failure')
        return original(key, value)
    h.client.get_token = token
    monkeypatch.setattr(h.db, 'set_meta', fail_selection)
    with pytest.raises(ReconciliationStatePersistenceError):
        buy(h)
    h.session.post.assert_not_called()
    assert h.bot._fatal_reconciliation_error is not None
    assert reservations(h) == [] and evidence(h) == []
    rows = h.db._query('SELECT status FROM orders')
    assert [row['status'] for row in rows] == (['PENDING_SUBMIT'] if at_final_guard else [])


@pytest.mark.parametrize('error_type', [PaperValidationStorageError, sqlite3.OperationalError])
def test_accepted_response_storage_failure_preserves_pending_and_stops(paper_news_bot, monkeypatch, error_type):
    h = paper_news_bot
    def fail_number(*args, **kwargs):
        raise error_type('synthetic_accepted_response_storage_failure')
    monkeypatch.setattr(h.db, 'set_order_number', fail_number)
    with pytest.raises(ReconciliationStatePersistenceError):
        buy(h)
    assert h.session.post.call_count == 1  # mocked response, never broker acceptance proof
    assert h.bot._fatal_reconciliation_error is not None
    assert h.db.open_orders()[0]['status'] == 'PENDING_SUBMIT'
    assert len(reservations(h)) == len(evidence(h)) == 1
    assert {k:h.db.get_meta(k) for k in h.saved} == h.saved


@pytest.mark.parametrize('error_type', [PaperValidationStorageError, sqlite3.OperationalError])
def test_general_error_handler_cannot_swallow_paper_storage_failure(paper_news_bot, error_type):
    h = paper_news_bot
    with pytest.raises(ReconciliationStatePersistenceError):
        h.bot._handle_error('synthetic_handler', error_type('synthetic_storage_failure'))
    h.session.post.assert_not_called()
    assert h.bot._fatal_reconciliation_error is not None
