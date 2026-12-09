"""Final-news provenance at the real KIS guard boundary, with mocked transport."""
from copy import deepcopy
from datetime import datetime, timedelta
import hashlib
import json
import socket
import sqlite3
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import requests

import main as main_mod
from market_news import MarketNews, SOURCES, entry_pause
from news_selection import select_candidates
from test_bot import FakeClient, FakeResp, make_bot, make_client, uptrend_bars


@pytest.fixture(autouse=True)
def no_external_network(monkeypatch):
    def blocked(*args, **kwargs):
        raise AssertionError('External requests are forbidden in synthetic evidence tests')
    monkeypatch.setattr(socket.socket, 'connect', blocked)
    monkeypatch.setattr(socket.socket, 'connect_ex', blocked)


def snapshot(clock, label, *, cooldown=False):
    return {'schema': 1, 'snapshot_id': label, 'policy_version': 'synthetic-v1',
            'fetched_at': clock().isoformat(), 'sources': {source: 'ok' for source in SOURCES},
            'items': [
                {'source': 'fed', 'title': 'Federal Reserve issues FOMC statement',
                 'published_at': (clock()-timedelta(minutes=10 if cooldown else 120)).isoformat(),
                 'policy_decision': True, 'url': 'https://www.federalreserve.gov/synthetic'},
                {'source': 'fed', 'title': 'Unrelated synthetic release',
                 'published_at': clock().isoformat(), 'policy_decision': False,
                 'url': 'https://www.federalreserve.gov/synthetic-neutral'}]}


@pytest.fixture
def news_bot(tmp_path):
    bot, db, clock = make_bot(tmp_path, FakeClient(uptrend_bars()))
    session = MagicMock()
    session.get.side_effect = AssertionError('Unexpected read request')
    client = make_client(tmp_path, session=session, clock=clock)
    client._token = 'SYNTHETIC_TOKEN'
    client._token_expires = clock()+timedelta(hours=24)
    bot.client = client
    bot.notifier = MagicMock()
    bot.log = MagicMock()
    bot.cfg.raw['news_selection'] = {'enabled': True}
    bot.cfg.raw['watchlist'] = ['005930', '000660']
    db.save_disclosures([
        {'rcept_no': '20250602000001', 'rcept_dt': '20250602', 'stock_code': '005930',
         'corp_name': 'Synthetic A', 'report_nm': 'Synthetic positive disclosure', 'severity': 'positive'},
        {'rcept_no': '20250602000002', 'rcept_dt': '20250602', 'stock_code': '000660',
         'corp_name': 'Synthetic B', 'report_nm': 'Synthetic adverse disclosure', 'severity': 'negative'}])
    bot.dart = SimpleNamespace(last_ok=clock())
    service = MarketNews(tmp_path/'news', clock=clock, require_fresh=True)
    service.snapshot = snapshot(clock, 'synthetic-A')
    bot.market_news = service
    session.post.return_value = accepted_response()
    h = SimpleNamespace(bot=bot, db=db, clock=clock, session=session, client=client, news=service)
    try:
        yield h
    finally:
        db.close()


def accepted_response():
    return FakeResp(200, {'rt_cd': '0', 'msg_cd': 'SYNTHETIC_OK', 'msg1': 'synthetic response',
                          'output': {'ODNO': 'synthetic-order', 'KRX_FWDG_ORD_ORGNO': 'synthetic-origin'}})


def observations(h):
    return [json.loads(row['value']) for row in h.db._query(
        'SELECT value FROM meta WHERE key GLOB ? ORDER BY key', (h.db.ORDER_NEWS_GUARD_PREFIX+'*',))]


def buy(h):
    return h.bot._place('20250602', '005930', 'BUY', 1, 10000, 'ENTRY / 뉴스 검증: synthetic-A')


@pytest.mark.parametrize('retry_kind', ['connect_timeout', 'rate_limit', 'token_refresh'])
def test_each_actual_transport_attempt_commits_its_own_news_context(news_bot, retry_kind):
    h = news_bot
    source_snapshots = []
    posts = []

    def token(force=False):
        if not force:
            h.clock.t += timedelta(seconds=1)
            label = 'synthetic-B' if not source_snapshots else 'synthetic-C'
            h.news.snapshot = snapshot(h.clock, label)
            source_snapshots.append(deepcopy(h.news.snapshot))
        return 'SYNTHETIC_TOKEN'

    def post(*args, **kwargs):
        records = observations(h)
        assert len(records) == len(posts)+1
        assert not h.db._conn.in_transaction
        assert records[-1]['send_intended_at'] == h.clock().isoformat()
        assert h.db._query('SELECT ts FROM orders')[0]['ts'] == h.clock().isoformat(timespec='seconds')
        posts.append(records[-1])
        if len(posts) == 1:
            if retry_kind == 'connect_timeout':
                raise requests.ConnectTimeout('Synthetic connection failure')
            if retry_kind == 'rate_limit':
                return FakeResp(429, {'rt_cd': '1', 'msg_cd': 'EGW00201', 'msg1': 'synthetic limit'})
            return FakeResp(401, {'rt_cd': '1', 'msg_cd': 'SYNTHETIC_AUTH', 'msg1': 'synthetic token expiry'})
        return accepted_response()

    h.client.get_token = token
    h.session.post.side_effect = post
    assert buy(h) == 'SUBMITTED'
    records = observations(h)
    assert [record['attempt'] for record in records] == [1, 2]
    assert [record['observation']['macro']['snapshot_id'] for record in records] == ['synthetic-B', 'synthetic-C']
    for record, original in zip(records, source_snapshots):
        observation = record['observation']
        macro = observation['macro']
        assert record['phase'] == 'pre_dispatch_intent'
        assert record['broker_acceptance'] == 'unknown' and record['execution_verified'] is False
        assert record['code'] == observation['code'] == '005930'
        assert observation['selection']['candidates'][0]['code'] == '005930'
        selection_inputs = observation['selection_inputs']
        replay = select_candidates(selection_inputs['codes'], selection_inputs['disclosures'],
            datetime.fromisoformat(selection_inputs['as_of']),
            last_ok=datetime.fromisoformat(selection_inputs['last_ok']),
            macro_pause=selection_inputs['macro_pause'])
        assert replay == observation['selection']
        assert replay['candidates'][0]['evidence'] == ['20250602000001']
        assert replay['excluded'][0]['code'] == '000660'
        assert macro['snapshot_sha256'] == hashlib.sha256(json.dumps(original, sort_keys=True,
            ensure_ascii=False, allow_nan=False).encode()).hexdigest()
        assert len(macro['inputs']['items']) == 1  # irrelevant articles do not grow the ledger
        assert entry_pause(macro['inputs'], datetime.fromisoformat(observation['checked_at']),
                           require_fresh=macro['require_fresh']) == macro['pause_reason'] == ''
    row = h.db._query('SELECT reason FROM orders')[0]
    assert 'synthetic-A' in row['reason'] and 'synthetic-B' not in row['reason'] and 'synthetic-C' not in row['reason']
    assert h.session.post.call_count == 2


def test_guard_keeps_local_selection_when_latest_report_changes(news_bot):
    h = news_bot
    original = h.bot._ai_allows
    def ai_allows(*args):
        h.db.set_meta('news_selection:20250602', json.dumps({'status': 'unavailable', 'candidates': []}))
        return original(*args)
    h.bot._ai_allows = ai_allows
    assert buy(h) == 'SUBMITTED'
    evidence = observations(h)[0]['observation']
    assert evidence['selection']['status'] == 'ready'
    assert evidence['selection']['candidates'][0]['code'] == '005930'
    assert json.loads(h.db.get_meta('news_selection:20250602'))['status'] == 'unavailable'


def test_recorded_selection_replays_after_disclosure_database_changes(news_bot):
    h = news_bot
    assert buy(h) == 'SUBMITTED'
    recorded = observations(h)[0]
    h.db._exec("UPDATE disclosures SET severity='severe' WHERE stock_code='005930'")
    evidence = observations(h)[0]['observation']
    inputs = evidence['selection_inputs']
    replay = select_candidates(inputs['codes'], inputs['disclosures'],
        datetime.fromisoformat(inputs['as_of']), last_ok=datetime.fromisoformat(inputs['last_ok']),
        macro_pause=inputs['macro_pause'])
    assert replay == evidence['selection']
    assert observations(h)[0] == recorded
    current = select_candidates(inputs['codes'], h.db.disclosures_since('20250601'),
        h.clock(), last_ok=h.bot.dart.last_ok)
    assert current['candidates'] == []


def test_new_macro_release_during_selection_blocks_superseded_context(news_bot):
    h = news_bot
    original = h.db.disclosures_since
    calls = []
    def disclosures(*args):
        calls.append(True)
        if len(calls) == 2:  # the first call belongs to initial scan context
            h.news.snapshot = snapshot(h.clock, 'synthetic-new-policy', cooldown=True)
        return original(*args)
    h.db.disclosures_since = disclosures
    assert buy(h) == 'REJECTED'
    h.session.post.assert_not_called()
    assert observations(h) == []


@pytest.mark.parametrize('blocked_by', ['policy', 'stale_dart', 'kill_switch', 'market_close'])
def test_blocked_final_guard_records_no_send_evidence(news_bot, blocked_by):
    h = news_bot
    def token(force=False):
        if blocked_by == 'policy':
            h.news.snapshot = snapshot(h.clock, 'synthetic-policy', cooldown=True)
        elif blocked_by == 'stale_dart':
            h.bot.dart.last_ok = h.clock()-timedelta(minutes=16)
        elif blocked_by == 'kill_switch':
            h.db.set_kill_switch('20250602', 'Synthetic protection')
        else:
            h.clock.t = h.clock().replace(hour=16)
        return 'SYNTHETIC_TOKEN'
    h.client.get_token = token
    assert buy(h) == 'REJECTED'
    h.session.post.assert_not_called()
    assert observations(h) == []


@pytest.mark.parametrize('failure', ['capture', 'insert', 'mark_sent', 'commit', 'oversized'])
def test_capture_or_journal_failure_blocks_http_and_rolls_back_send_evidence(news_bot, monkeypatch, failure):
    h = news_bot
    if failure == 'capture':
        monkeypatch.setattr(main_mod, 'deepcopy', MagicMock(side_effect=ValueError('Synthetic capture failure')))
    elif failure == 'insert':
        original = h.db._exec
        def execute(sql, params=()):
            if sql.startswith('INSERT INTO meta') and str(params[0]).startswith(h.db.ORDER_NEWS_GUARD_PREFIX):
                raise OSError('Synthetic journal insert failure')
            return original(sql, params)
        monkeypatch.setattr(h.db, '_exec', execute)
    elif failure == 'mark_sent':
        monkeypatch.setattr(h.db, 'mark_order_sent', MagicMock(side_effect=OSError('Synthetic timestamp failure')))
    elif failure == 'commit':
        real = h.db._conn
        class FailCommit:
            failed = False
            def __getattr__(self, name):
                return getattr(real, name)
            def execute(self, sql, *args):
                if sql == 'COMMIT' and not self.failed:
                    self.failed = True
                    raise sqlite3.OperationalError('Synthetic commit failure')
                return real.execute(sql, *args)
        monkeypatch.setattr(h.db, '_conn', FailCommit())
    else:
        h.news.snapshot['items'][0]['url'] += 'x' * h.db.MAX_ORDER_NEWS_GUARD_BYTES
    assert buy(h) == 'REJECTED'
    h.session.post.assert_not_called()
    assert observations(h) == []
    row = h.db._query('SELECT ts,status FROM orders')[0]
    assert row['status'] == 'REJECTED'
    assert row['ts'] != h.clock().isoformat(timespec='seconds')
    assert not h.db._conn.in_transaction


def test_outer_uncommitted_transaction_never_reaches_http(news_bot):
    h = news_bot
    with h.db.transaction():
        assert buy(h) == 'REJECTED'
        assert h.db._conn.in_transaction
        assert observations(h) == []
        h.session.post.assert_not_called()
    assert not h.db._conn.in_transaction
    h.session.post.assert_not_called()


@pytest.mark.parametrize('failure', ['read_timeout', 'server_error'])
def test_uncertain_transport_retains_one_intent_without_replay(news_bot, failure):
    h = news_bot
    if failure == 'read_timeout':
        h.session.post.side_effect = requests.ReadTimeout('Synthetic response loss')
    else:
        h.session.post.return_value = FakeResp(500, {'rt_cd': '1', 'msg_cd': 'SYNTHETIC_SERVER'})
    assert buy(h) == 'UNCERTAIN'
    assert h.session.post.call_count == 1
    assert len(observations(h)) == 1
    assert h.db.open_orders()[0]['status'] == 'UNCERTAIN'
    assert h.bot.risk.lock.is_locked('005930')


@pytest.mark.parametrize('side,enabled', [('BUY', False), ('SELL', True)])
def test_legacy_disabled_news_and_protective_sells_do_not_require_news_evidence(news_bot, side, enabled):
    h = news_bot
    h.bot.cfg.raw['news_selection']['enabled'] = enabled
    h.bot.market_news = None
    h.bot.dart = None
    assert h.bot._place('20250602', '005930', side, 1, 10000, 'ENTRY' if side == 'BUY' else 'STOP_LOSS') == 'SUBMITTED'
    assert h.session.post.call_count == 1
    assert observations(h) == []


def test_live_test_order_block_remains_in_force(news_bot):
    h = news_bot
    h.bot.cfg.mode = 'real'
    assert h.bot._place('20250602', '005930', 'BUY', 1, 10000, main_mod.TEST_ORDER) == 'SKIPPED'
    h.session.post.assert_not_called()
    assert observations(h) == [] and h.db._query('SELECT id FROM orders') == []
