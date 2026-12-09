"""Synthetic full order-boundary tests; never broker requests or approvals."""
from datetime import datetime, timedelta
import json
from types import SimpleNamespace

import pytest

from capital_guard import CapitalGuard
from config import ConfigError, validate_config
from main import SUBMITTED, SKIPPED, REJECTED, UNCERTAIN, ReconciliationStatePersistenceError
from paper_validation_runtime import configure, config_digest, load_approval, PaperValidationCapital
from test_bot import FakeClient, make_bot, uptrend_bars, KST


POLICY = dict(enabled=True, peak_scope='historical', daily_target_pct=.5,
    drawdown_target_pct=.5, reserve_pct=.15, buy_fee_pct=.5, sell_fee_pct=.5,
    sell_tax_pct=.3, slippage_each_side_pct=.1, stop_loss_pct=2., min_net_target_pct=.3,
    max_entries_per_day=2, broker_rates_verified=False)


class GuardedClient(FakeClient):
    mode = 'virtual'
    repeat_guard = False
    inside_transport = False
    def place_order(self, code, side, qty, price=0, order_type='MARKET', guard=None):
        from kis_api import InvalidOrderError
        self.inside_transport = True
        try:
            if not guard():
                raise InvalidOrderError('Guard denied')
            if self.repeat_guard and not guard():
                raise InvalidOrderError('Retry denied')
        finally:
            self.inside_transport = False
        assert not self.db._conn.in_transaction
        if side == 'BUY':
            assert self.db._query("SELECT COUNT(*) AS n FROM meta WHERE key LIKE 'paper%'")[0]['n'] > 0
        return super().place_order(code, side, qty, price, order_type, None)


@pytest.fixture
def approved_bot(tmp_path, monkeypatch):
    client = GuardedClient(uptrend_bars())
    client.quote = {'price': 10000}
    bot, db, clock = make_bot(tmp_path, client, watchlist=(),
        now=datetime(2026, 12, 10, 10, tzinfo=KST), fee_buffer_pct=.6)
    client.db = db
    bot.feed = SimpleNamespace(connected=True)
    bot.cfg.raw['paths']['report_dir'] = str(tmp_path/'reports')
    bot.cfg.raw['risk']['paper_validation'] = {'enabled': True}
    bot.cfg.raw['risk']['capital_protection'] = dict(POLICY)
    bot.cfg.raw['strategy'].update(allow_overnight=False, bounded_entry_orders=True, stop_loss_pct=2.)
    db.bind_account('synthetic-virtual-account')
    db.set_meta('capital_peak_v1', '10100000')
    bot.risk.capital = CapitalGuard(POLICY, db)
    bot.risk.init_day('20261210', client.cash)
    bot.risk.capital.observe('20261210', client.cash)
    saved = {k: db.get_meta(k) for k in ('capital_peak_v1','capital_drawdown_halt_v1')}
    approval = dict(schema=1, approved=True, approval_id='synthetic-window-1', mode='virtual',
        account_scope='synthetic-virtual-account', source_commit='a'*40,
        config_digest=config_digest(bot.cfg.raw), approved_at=(clock()-timedelta(minutes=1)).isoformat(),
        trade_dates=['2026-12-10','2026-12-11','2026-12-14'], initial_equity=client.cash,
        original_peak=saved['capital_peak_v1'], original_halt=saved['capital_drawdown_halt_v1'])
    folder=tmp_path/'reports';folder.mkdir(exist_ok=True)
    (folder/'paper-validation-approval.json').write_text(json.dumps(approval),encoding='utf-8')
    monkeypatch.setenv('PAPER_VALIDATION_APPROVAL_ID', approval['approval_id'])
    monkeypatch.setenv('GITHUB_REPOSITORY','SmileMaskL/stock-bot-public')
    monkeypatch.setenv('GITHUB_SHA','a'*40)
    configure(bot.cfg, bot.risk, db, 'synthetic-virtual-account', clock)
    client.get_paper_orderbook=lambda code: {'code':code,'bid':10000,'ask':10010,
        'observed_at':clock().isoformat(),'received_at':clock().isoformat(),'market':'KRX','supported':True}
    balance=bot._sync_balance('20261210')
    assert bot.risk.check_daily_loss('20261210',balance['total_equity']) is False
    try:
        yield bot,db,clock,client,saved
    finally:
        db.close()


def buy(bot,qty=1):
    return bot._place('20261210','005930','BUY',qty,10000,'ENTRY',limit_price=10000)


def test_disabled_configuration_does_not_load_approval_or_touch_halt(tmp_path,monkeypatch):
    bot,db,clock=make_bot(tmp_path,FakeClient(uptrend_bars()),watchlist=())
    try:
        db.set_meta('capital_drawdown_halt_v1','preserved')
        before=db._conn.total_changes
        configure(bot.cfg,bot.risk,db,'scope',clock)
        assert db._conn.total_changes==before
        assert db.get_meta('capital_drawdown_halt_v1')=='preserved'
    finally:db.close()


def test_approved_synthetic_buy_preserves_original_halt_and_counts_retry_once(approved_bot):
    bot,db,clock,client,saved=approved_bot
    client.repeat_guard=True
    assert buy(bot)==SUBMITTED
    assert client.placed==[('005930','BUY',1)]
    assert db.get_daily_state('20261210')['kill_switch']==1
    assert {k:db.get_meta(k) for k in saved}==saved
    assert buy(bot)==SKIPPED


@pytest.mark.parametrize('case',['market','budget','mode','client_mode','stale','wide','missing'])
def test_unsafe_or_unverified_orders_never_reach_broker(approved_bot,case):
    bot,db,clock,client,saved=approved_bot
    qty=1
    if case=='market':
        assert bot._place('20261210','005930','BUY',1,10000,'ENTRY')==SKIPPED
        assert not client.placed
        return
    if case=='budget':qty=6
    if case=='mode':bot.cfg.mode='real'
    if case=='client_mode':client.mode='real'
    if case in ('stale','wide','missing'):
        def quote(code):
            if case=='missing':raise RuntimeError('No quote')
            return {'code':code,'bid':10000,'ask':11000 if case=='wide' else 10010,
                    'observed_at':(clock()-timedelta(seconds=6 if case=='stale' else 0)).isoformat()}
        client.get_paper_orderbook=quote
    assert buy(bot,qty) in (SKIPPED,REJECTED)
    assert not client.placed
    assert {k:db.get_meta(k) for k in saved}==saved


def test_manual_kill_is_not_rewritten_as_historical_exception(approved_bot):
    bot,db,clock,client,saved=approved_bot
    db.set_kill_switch('20261210','manual stop')
    balance=bot._sync_balance('20261210')
    assert bot.risk.check_daily_loss('20261210',balance['total_equity'])
    assert db.get_daily_state('20261210')['kill_reason']=='manual stop'
    assert buy(bot)==SKIPPED
    assert not client.placed


def test_day_loss_stops_entries_without_resetting_old_peak(approved_bot):
    bot,db,clock,client,saved=approved_bot
    client.cash-=7000
    balance=bot._sync_balance('20261210')
    assert bot.risk.check_daily_loss('20261210',balance['total_equity'])
    assert buy(bot)==SKIPPED
    assert {k:db.get_meta(k) for k in saved}==saved


def test_normal_fill_does_not_force_an_immediate_round_trip(approved_bot):
    bot,db,clock,client,saved=approved_bot
    assert buy(bot)==SUBMITTED
    row=dict(db._query('SELECT * FROM orders')[0])
    db.update_order(row['id'],status='FILLED',filled_qty=1,avg_fill_price=10000)
    db.record_execution(order_id=row['id'],odno=row['odno'],code='005930',side='BUY',qty=1,
                        price=10000,trade_date='20261210',reason='synthetic')
    client.cash-=10050
    client.holdings=[{'code':'005930','qty':1,'avg_price':10000,'current_price':10000,'sellable_qty':1}]
    balance=bot._sync_balance('20261210')
    assert not bot.risk.check_daily_loss('20261210',balance['total_equity']), bot.risk.capital.paper_window.snapshot()
    assert not bot.risk.is_kill_switch('20261210')
    assert buy(bot)==SKIPPED
    assert client.placed==[('005930','BUY',1)]
    assert bot._place('20261210','005930','SELL',1,10000,'EXIT')==SUBMITTED


def test_quote_aging_during_journal_commit_blocks_send(approved_bot,monkeypatch):
    bot,db,clock,client,saved=approved_bot
    original=db.mark_order_sent
    def slow(*args):
        original(*args)
        clock.t+=timedelta(seconds=6)
    monkeypatch.setattr(db,'mark_order_sent',slow)
    assert buy(bot)==REJECTED
    assert not client.placed


def test_quote_get_does_not_run_inside_throttled_post_guard(approved_bot):
    bot,db,clock,client,saved=approved_bot
    quote=client.get_paper_orderbook
    calls=[]
    def outside(code):
        assert not client.inside_transport
        calls.append(code)
        return quote(code)
    client.get_paper_orderbook=outside
    client.repeat_guard=True
    assert buy(bot)==SUBMITTED
    assert calls==['005930']


@pytest.mark.parametrize('case',['activation_id','source','real_config','missing_file'])
def test_reconfigure_needs_separate_matching_authorization(approved_bot,monkeypatch,case):
    bot,db,clock,client,saved=approved_bot
    bot.risk.capital=CapitalGuard(POLICY,db)
    if case=='activation_id':monkeypatch.delenv('PAPER_VALIDATION_APPROVAL_ID')
    elif case=='source':monkeypatch.setenv('GITHUB_SHA','b'*40)
    elif case=='real_config':bot.cfg.mode='real'
    else:
        monkeypatch.setattr('paper_validation_runtime.load_approval',lambda path: (_ for _ in ()).throw(FileNotFoundError()))
    with pytest.raises((ConfigError,RuntimeError)):
        configure(bot.cfg,bot.risk,db,'synthetic-virtual-account',clock)
    assert {k:db.get_meta(k) for k in saved}==saved
    assert not client.placed


def test_storage_failure_aborts_cycle_instead_of_normal_completion(approved_bot,monkeypatch):
    from paper_validation import PaperValidationStorageError
    bot,db,clock,client,saved=approved_bot
    def fail(*args,**kwargs):raise PaperValidationStorageError('synthetic_storage_failure')
    monkeypatch.setattr(bot.risk.capital.paper_window,'reserve',fail)
    with pytest.raises(ReconciliationStatePersistenceError):buy(bot)
    assert bot._fatal_reconciliation_error is not None
    assert not client.placed
    assert db.open_orders()[0]['status']=='PENDING_SUBMIT'


def test_outer_commit_failure_leaves_order_unresolved_and_stops(approved_bot,monkeypatch):
    from contextlib import contextmanager
    import sqlite3
    bot,db,clock,client,saved=approved_bot
    original=db.transaction
    mark=db.mark_order_sent
    marked=[]
    def remember(*args):
        mark(*args)
        marked.append(True)
    monkeypatch.setattr(db,'mark_order_sent',remember)
    @contextmanager
    def failing_commit():
        outer=not db._conn.in_transaction
        with original():
            yield
            if outer and marked:
                raise sqlite3.OperationalError('synthetic commit failure')
    monkeypatch.setattr(db,'transaction',failing_commit)
    with pytest.raises(ReconciliationStatePersistenceError):buy(bot)
    assert bot._fatal_reconciliation_error is not None
    assert not client.placed
    row=db.open_orders()[0]
    assert row['status']=='PENDING_SUBMIT'
    assert row['ts'] != clock().isoformat(timespec='seconds')


def test_storage_failure_after_reservation_commit_still_stops(approved_bot,monkeypatch):
    from paper_validation import PaperValidationStorageError
    bot,db,clock,client,saved=approved_bot
    window=bot.risk.capital.paper_window
    reserve=window.reserve
    allowed=window.entry_allowed
    committed=[]
    def recorded(*args,**kwargs):
        result=reserve(*args,**kwargs)
        committed.append(True)
        return result
    def after(*args,**kwargs):
        if committed:raise PaperValidationStorageError('synthetic_post_commit_read_failure')
        return allowed(*args,**kwargs)
    monkeypatch.setattr(window,'reserve',recorded)
    monkeypatch.setattr(window,'entry_allowed',after)
    with pytest.raises(ReconciliationStatePersistenceError):buy(bot)
    assert bot._fatal_reconciliation_error is not None
    assert not client.placed
    assert db.open_orders()[0]['status']=='PENDING_SUBMIT'


def test_live_config_rejects_paper_window_even_before_loading_approval(approved_bot):
    bot,*_=approved_bot
    bot.cfg.raw['MODE']='real'
    with pytest.raises(ConfigError,match='live mode'):validate_config(bot.cfg.raw)


@pytest.mark.parametrize('content',['{"schema":1,"schema":1}', '{"x":NaN}', '[]'])
def test_approval_loader_rejects_ambiguous_documents(tmp_path,content):
    p=tmp_path/'approval.json';p.write_text(content)
    with pytest.raises((ConfigError,ValueError)):load_approval(p)
