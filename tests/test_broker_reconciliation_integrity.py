"""Synthetic detailed-order responses exercise the actual transactional ledger."""
from datetime import timedelta
from unittest.mock import MagicMock

import pytest

from kis_api import KISAPIError
from logger import TradeRecorder
from main import ReconciliationStatePersistenceError, TradingBot
from notifier import Notifier
from risk_manager import RiskManager
from test_bot import FakeClient, make_bot, uptrend_bars


def setup_order(tmp_path):
    client = FakeClient(uptrend_bars())
    bot, rec, clock = make_bot(tmp_path, client, watchlist=())
    oid = rec.record_order(code='005930', side='BUY', qty=10, price=100,
                           order_type='MARKET', reason='ENTRY', status='SUBMITTED',
                           odno='synthetic-1', org_no='synthetic-origin', trade_date='20250602')
    rec.mark_order_sent(oid, clock() - timedelta(seconds=300))
    client.cancel_order = MagicMock(side_effect=AssertionError('Unexpected synthetic cancellation'))
    row = dict(odno='synthetic-1', org_no='synthetic-origin', code='005930', side='BUY',
               ord_qty=10, filled_qty=5, avg_price=100.0, remaining_qty=5, cancelled=False,
               order_date='20250602', order_time='095500')
    return bot, rec, clock, client, oid, row


def ledger_state(rec):
    return tuple([dict(row) for row in rec._query('SELECT * FROM ' + table + ' ORDER BY rowid')]
                 for table in ('orders', 'executions', 'positions'))


@pytest.mark.parametrize('changes', [
    {'code': '000660'}, {'side': 'SELL'}, {'ord_qty': 11},
    {'ord_qty': True}, {'order_date': '20250603'},
])
def test_same_order_number_with_wrong_identity_never_changes_or_cancels_order(tmp_path, changes):
    bot, rec, clock, client, _, row = setup_order(tmp_path)
    client.orders = [{**row, **changes}]
    before = ledger_state(rec)
    bot._reconcile_orders(clock(), '20250602', allow_cancel=True)
    assert ledger_state(rec) == before
    assert bot.risk.lock.is_locked('005930')
    client.cancel_order.assert_not_called()
    assert client.placed == []


@pytest.mark.parametrize('conflicting', [False, True])
def test_duplicate_detail_order_identity_is_not_silently_last_row_wins(tmp_path, conflicting):
    bot, rec, clock, client, _, row = setup_order(tmp_path)
    second = {**row, 'filled_qty': 10, 'remaining_qty': 0} if conflicting else dict(row)
    client.orders = [row, second]
    before = ledger_state(rec)
    with pytest.raises(KISAPIError):
        bot._reconcile_orders(clock(), '20250602', allow_cancel=False)
    assert ledger_state(rec) == before
    assert client.placed == []


@pytest.mark.parametrize('average', [0, -1, float('nan'), float('inf'), 90, 110])
def test_same_fill_quantity_cannot_rewrite_price_or_finalize_inconsistent_terminal_observation(tmp_path, average):
    bot, rec, clock, client, _, row = setup_order(tmp_path)
    client.orders = [row]
    bot._reconcile_orders(clock(), '20250602', allow_cancel=False)
    before = ledger_state(rec)
    client.orders = [{**row, 'avg_price': average, 'cancelled': True, 'remaining_qty': 0}]
    bot._reconcile_orders(clock(), '20250602', allow_cancel=False)
    assert ledger_state(rec) == before
    assert bot.risk.lock.is_locked('005930')
    assert client.placed == []


@pytest.mark.parametrize('average', [40, 50])
def test_decreasing_or_unchanged_cumulative_amount_does_not_fabricate_incremental_fill(tmp_path, average):
    bot, rec, clock, client, _, row = setup_order(tmp_path)
    client.orders = [row]
    bot._reconcile_orders(clock(), '20250602', allow_cancel=False)
    before = ledger_state(rec)
    # Existing 5*100=500; purported 10*40=400 or 10*50=500 leaves
    # a negative/zero price for five NEW shares and must not be invented.
    client.orders = [{**row, 'filled_qty': 10, 'remaining_qty': 0, 'avg_price': average}]
    bot._reconcile_orders(clock(), '20250602', allow_cancel=False)
    assert ledger_state(rec) == before
    assert bot.risk.lock.is_locked('005930')


def test_valid_partial_replay_then_fill_preserves_execution_amount_and_position(tmp_path):
    bot, rec, clock, client, oid, row = setup_order(tmp_path)
    client.orders = [row]
    bot._reconcile_orders(clock(), '20250602', allow_cancel=False)
    first = ledger_state(rec)
    bot._reconcile_orders(clock(), '20250602', allow_cancel=False)
    replay = ledger_state(rec)
    assert replay[1:] == first[1:]
    # A repeated PARTIAL observation may refresh its observation timestamp;
    # quantities, cost basis and executions must remain idempotent.
    assert [{key: value for key, value in order.items() if key != 'updated_ts'} for order in replay[0]] == [
        {key: value for key, value in order.items() if key != 'updated_ts'} for order in first[0]]
    client.orders = [{**row, 'filled_qty': 10, 'remaining_qty': 0, 'avg_price': 150.0}]
    bot._reconcile_orders(clock(), '20250602', allow_cancel=False)
    executions = rec._query('SELECT qty,price FROM executions ORDER BY id')
    assert [(r['qty'], r['price']) for r in executions] == [(5, 100.0), (5, 200.0)]
    order = rec._query('SELECT * FROM orders WHERE id=?', (oid,))[0]
    assert order['status'] == 'FILLED' and order['filled_qty'] == 10
    assert sum(r['qty'] * r['price'] for r in executions) == order['avg_fill_price'] * order['filled_qty']
    position = rec.get_position('005930')
    assert position['qty'] == 10 and position['avg_price'] == 150.0
    assert client.placed == []


def test_zero_fill_cancel_with_zero_average_remains_supported(tmp_path):
    bot, rec, clock, client, oid, row = setup_order(tmp_path)
    client.orders = [{**row, 'filled_qty': 0, 'avg_price': 0, 'remaining_qty': 0, 'cancelled': True}]
    bot._reconcile_orders(clock(), '20250602', allow_cancel=False)
    order = rec._query('SELECT * FROM orders WHERE id=?', (oid,))[0]
    assert order['status'] == 'CANCELLED' and order['filled_qty'] == 0
    assert rec._query('SELECT * FROM executions') == []
    assert rec.get_position('005930') is None


def test_same_quantity_cancel_preserves_verified_partial_fill(tmp_path):
    bot, rec, clock, client, oid, row = setup_order(tmp_path)
    client.orders = [row]
    bot._reconcile_orders(clock(), '20250602', allow_cancel=False)
    client.orders = [{**row, 'remaining_qty': 0, 'cancelled': True}]
    bot._reconcile_orders(clock(), '20250602', allow_cancel=False)
    order = rec._query('SELECT * FROM orders WHERE id=?', (oid,))[0]
    assert order['status'] == 'CANCELLED' and order['filled_qty'] == 5
    assert order['avg_fill_price'] == 100.0
    assert len(rec._query('SELECT * FROM executions')) == 1
    assert rec.get_position('005930')['qty'] == 5


def assert_locked_buy_is_not_retried(bot, rec, clock, client):
    from main import SKIPPED

    # Isolate the duplicate guard from unrelated strategy gating. The client is
    # entirely synthetic and raises if the order ever reaches its transport.
    bot.cfg.raw.setdefault('news_selection', {})['enabled'] = False
    bot.risk.capital = None
    bot.market_news = None
    bot._ai_allows = lambda *args, **kwargs: True
    bot.risk.is_market_open = lambda now: True
    client.place_order = MagicMock(side_effect=AssertionError('Duplicate order reached transport'))
    bot.risk.lock.acquire = MagicMock(wraps=bot.risk.lock.acquire)
    count = len(rec._query('SELECT * FROM orders'))
    assert bot._place(clock().strftime('%Y%m%d'), '005930', 'BUY', 1, 100, 'ENTRY') == SKIPPED
    bot.risk.lock.acquire.assert_called_once_with('005930', 'BUY')
    client.place_order.assert_not_called()
    assert len(rec._query('SELECT * FROM orders')) == count


@pytest.mark.parametrize('ambiguous', [False, True])
def test_unknown_order_survives_rollover_until_unique_late_match_then_applies_once(tmp_path, ambiguous):
    bot, rec, clock, client, oid, row = setup_order(tmp_path)
    rec.set_order_number(oid, '', '')
    rec.update_order(oid, status='UNCERTAIN')
    clock.t += timedelta(days=1)
    client.orders = [row, {**row, 'odno': 'synthetic-other'}] if ambiguous else []
    bot.notifier.error = MagicMock(wraps=bot.notifier.error)
    before = ledger_state(rec)
    for _ in range(3):
        bot._reconcile_orders(clock(), '20250603', allow_cancel=True)
    assert ledger_state(rec) == before
    assert rec.open_orders()[0]['status'] == 'UNCERTAIN'
    assert bot.risk.lock.is_locked('005930')
    assert bot.notifier.error.call_count == 1
    assert '검토 필요' in bot.notifier.error.call_args.args[0]
    assert len(rec._query("SELECT * FROM errors WHERE source='reconcile_integrity'")) == 1
    client.cancel_order.assert_not_called()
    assert_locked_buy_is_not_retried(bot, rec, clock, client)

    client.orders = [{**row, 'filled_qty': 10, 'avg_price': 100, 'remaining_qty': 0}]
    bot._reconcile_orders(clock(), '20250603', allow_cancel=False)
    final = ledger_state(rec)
    assert final[0][0]['status'] == 'FILLED'
    assert final[0][0]['odno'] == 'synthetic-1'
    assert len(final[1]) == 1 and final[1][0]['qty'] == 10
    assert final[2][0]['qty'] == 10
    assert not bot.risk.lock.is_locked('005930')
    bot._reconcile_orders(clock(), '20250603', allow_cancel=False)
    assert ledger_state(rec) == final
    assert bot.notifier.error.call_count == 1


@pytest.mark.parametrize('empty_details', [False, True])
@pytest.mark.parametrize('partially_filled', [False, True])
def test_known_order_missing_after_rollover_retains_records_and_lock_until_detail_returns(tmp_path, empty_details, partially_filled):
    bot, rec, clock, client, _, row = setup_order(tmp_path)
    if partially_filled:
        client.orders = [row]
        bot._reconcile_orders(clock(), '20250602', allow_cancel=False)
    clock.t += timedelta(days=1)
    client.orders = [] if empty_details else [{**row, 'odno': 'unrelated', 'code': '000660'}]
    # An empty aggregate is not proof of this prior-day order's disposition.
    client.get_order_totals = MagicMock(return_value={'ord_qty': 0, 'filled_qty': 0, 'filled_amt': 0})
    bot.notifier.error = MagicMock(wraps=bot.notifier.error)
    before = ledger_state(rec)
    for _ in range(3):
        bot._reconcile_orders(clock(), '20250603', allow_cancel=True)
    assert ledger_state(rec) == before
    assert bot.risk.lock.is_locked('005930')
    assert rec.open_orders()[0]['status'] == ('PARTIAL' if partially_filled else 'SUBMITTED')
    assert bot.notifier.error.call_count == 1
    assert len(rec._query("SELECT * FROM errors WHERE source='reconcile_integrity'")) == 1
    client.get_order_totals.assert_not_called()
    client.cancel_order.assert_not_called()
    assert_locked_buy_is_not_retried(bot, rec, clock, client)

    client.orders = [{**row, 'filled_qty': 10, 'avg_price': 100, 'remaining_qty': 0}]
    bot._reconcile_orders(clock(), '20250603', allow_cancel=False)
    final = ledger_state(rec)
    assert final[0][0]['status'] == 'FILLED'
    assert sum(fill['qty'] for fill in final[1]) == 10
    assert len(final[1]) == (2 if partially_filled else 1)
    assert final[2][0]['qty'] == 10
    assert not bot.risk.lock.is_locked('005930')
    bot._reconcile_orders(clock(), '20250603', allow_cancel=False)
    assert ledger_state(rec) == final


def test_confirmed_prior_day_partial_order_can_still_expire_only_its_remainder(tmp_path):
    bot, rec, clock, client, _, row = setup_order(tmp_path)
    clock.t += timedelta(days=1)
    client.orders = [row]
    bot._reconcile_orders(clock(), '20250603', allow_cancel=False)
    state = ledger_state(rec)
    assert state[0][0]['status'] == 'EXPIRED'
    assert state[0][0]['filled_qty'] == 5
    assert len(state[1]) == 1 and state[1][0]['qty'] == 5
    assert state[2][0]['qty'] == 5
    assert not bot.risk.lock.is_locked('005930')


@pytest.mark.parametrize('change', [
    {'code': '000660'},
    {'avg_price': 0},
    {'avg_price': 90, 'remaining_qty': 0, 'cancelled': True},
    {'filled_qty': 10, 'avg_price': 40, 'remaining_qty': 0},
])
def test_reconciliation_integrity_issue_is_recorded_and_notified_once_per_order(tmp_path, change):
    bot, rec, clock, client, _, row = setup_order(tmp_path)
    client.orders = [row]
    bot._reconcile_orders(clock(), '20250602', allow_cancel=False)
    before = ledger_state(rec)
    bot.notifier.error = MagicMock(wraps=bot.notifier.error)
    client.orders = [{**row, **change}]
    for _ in range(3):
        bot._reconcile_orders(clock(), '20250602', allow_cancel=False)
    assert ledger_state(rec) == before
    assert bot.risk.lock.is_locked('005930')
    assert bot.notifier.error.call_count == 1
    errors = rec._query("SELECT * FROM errors WHERE source='reconcile_integrity'")
    assert len(errors) == 1
    assert '검토 필요' in errors[0]['message']
    assert len(rec._query("SELECT * FROM events WHERE level='ERROR'")) == 1


def test_diagnostic_failure_cannot_release_or_rewrite_inconsistent_order(tmp_path):
    bot, rec, clock, client, _, row = setup_order(tmp_path)
    client.orders = [{**row, 'code': '000660'}]
    before = ledger_state(rec)
    rec.record_error = MagicMock(side_effect=RuntimeError('Synthetic diagnostic storage failure'))
    bot.notifier.error = MagicMock(side_effect=RuntimeError('Synthetic notification failure'))
    bot._reconcile_orders(clock(), '20250602', allow_cancel=False)
    assert ledger_state(rec) == before
    assert bot.risk.lock.is_locked('005930')


@pytest.mark.parametrize('case', ['prior_day', 'wrong_identity'])
@pytest.mark.parametrize('path', ['full_close_cycle', 'kill_switch', 'disclosure_exit', 'emergency_exit'])
def test_all_automatic_exit_paths_respect_order_date_and_identity_cancel_barrier(tmp_path, case, path):
    bot, rec, clock, client, oid, row = setup_order(tmp_path)
    if case == 'prior_day':
        clock.t += timedelta(days=2)  # June 3 is a holiday; exercise an open session.
        client.orders = [{**row, 'odno': 'unrelated', 'code': '000660'}]
    else:
        client.orders = [{**row, 'code': '000660'}]
    if path == 'full_close_cycle':
        clock.t = clock.t.replace(hour=15, minute=16)
    today = clock().strftime('%Y%m%d')
    bot.notifier.error = MagicMock(wraps=bot.notifier.error)
    if path == 'full_close_cycle':
        # This must reach the post-reconciliation force-exit cancellation loop.
        assert bot.run_once(clock()) is True
    else:
        bot._reconcile_orders(clock(), today, allow_cancel=False)
        if path == 'kill_switch':
            bot._liquidate_all(today, {'holdings': []}, 'KILL_SWITCH')
        else:
            rec.reset_position('005930', entry_date='20250602', avg_price=100, qty=5)
            holding = {'code': '005930', 'qty': 5, 'ord_psbl_qty': 0,
                       'avg_price': 100, 'current_price': 97}
            bot._dart_severe = lambda *_: path == 'disclosure_exit'
            bot._manage_one(clock(), today, holding, rec.open_orders(), {'005930'})
    assert rec.open_orders()[0]['id'] == oid
    assert rec.open_orders()[0]['status'] == 'SUBMITTED'
    assert bot.risk.lock.is_locked('005930')
    client.cancel_order.assert_not_called()
    assert client.placed == []
    assert len(rec._query('SELECT * FROM orders')) == 1
    assert rec._query('SELECT * FROM executions') == []
    # Legacy/direct callers cannot bypass the operational order-aware guard.
    assert bot._cancel('synthetic-origin', 'synthetic-1') is False
    client.cancel_order.assert_not_called()


def test_identity_cancel_barrier_survives_missing_detail_then_lifts_on_verified_identity(tmp_path):
    bot, rec, clock, client, _, row = setup_order(tmp_path)
    client.cancel_order = MagicMock(return_value={'odno': 'synthetic-1', 'message': 'synthetic accepted'})
    client.orders = [{**row, 'code': '000660'}]
    bot._reconcile_orders(clock(), '20250602', allow_cancel=True)
    client.orders = [{**row, 'odno': 'unrelated', 'code': '000660'}]
    bot._reconcile_orders(clock(), '20250602', allow_cancel=True)
    bot._liquidate_all('20250602', {'holdings': []}, 'KILL_SWITCH')
    client.cancel_order.assert_not_called()

    # Correct identity is sufficient to allow cancelling a known current-day
    # remainder even if its fill average is still temporarily unavailable.
    client.orders = [{**row, 'avg_price': 0}]
    bot._reconcile_orders(clock(), '20250602', allow_cancel=True)
    assert client.cancel_order.call_count == 1
    assert rec.open_orders()[0]['filled_qty'] == 0
    assert rec._query('SELECT * FROM executions') == []
    bot._reconcile_orders(clock(), '20250602', allow_cancel=True)
    assert client.cancel_order.call_count == 1


@pytest.mark.parametrize('quantity,amount', [(0, 0), (5, 500)])
def test_empty_detail_aggregate_cannot_forge_identity_reverification(tmp_path, quantity, amount):
    bot, rec, clock, client, oid, row = setup_order(tmp_path)
    client.orders = [{**row, 'code': '000660'}]
    bot._reconcile_orders(clock(), '20250602', allow_cancel=True)
    before = ledger_state(rec)
    client.orders = []
    client.get_order_totals = MagicMock(return_value={
        'ord_qty': 10, 'filled_qty': quantity, 'filled_amt': amount,
    })
    for _ in range(2):
        bot._reconcile_orders(clock(), '20250602', allow_cancel=True)
        bot._liquidate_all('20250602', {'holdings': []}, 'KILL_SWITCH')
    assert ledger_state(rec) == before
    assert oid in bot._identity_blocked_orders
    assert bot.risk.lock.is_locked('005930')
    client.get_order_totals.assert_not_called()
    client.cancel_order.assert_not_called()
    assert client.placed == []


def test_valid_same_day_forced_close_still_cancels_once(tmp_path):
    bot, rec, clock, client, oid, row = setup_order(tmp_path)
    clock.t = clock.t.replace(hour=15, minute=16)
    rec.mark_order_sent(oid, clock())  # Ensure this is force-exit, not timeout.
    client.orders = [{**row, 'filled_qty': 0, 'avg_price': 0, 'remaining_qty': 10}]
    client.cancel_order = MagicMock(return_value={'odno': 'synthetic-1', 'message': 'synthetic accepted'})
    bot.run_once(clock())
    assert client.cancel_order.call_count == 1
    assert client.placed == []
    assert rec.open_orders()[0]['status'] == 'SUBMITTED'
    assert rec._query('SELECT * FROM executions') == []
    bot.run_once(clock())
    assert client.cancel_order.call_count == 1


def test_cancel_guard_rechecks_kst_date_after_waiting_for_transport(tmp_path):
    bot, rec, clock, client, _, _ = setup_order(tmp_path)

    def delayed_cancel(org_no, odno, guard):
        clock.t += timedelta(days=1)
        assert guard() is False
        raise InvalidOrderError('Synthetic date changed before submission')

    from kis_api import InvalidOrderError
    client.cancel_order = MagicMock(side_effect=delayed_cancel)
    assert bot._cancel_order(rec.open_orders()[0]) is False
    assert rec.open_orders()[0]['status'] == 'SUBMITTED'
    assert rec._query('SELECT * FROM executions') == []


def test_auto_cancel_date_uses_kst_instead_of_clock_timezone_date(tmp_path):
    from datetime import timezone

    bot, rec, clock, _, _, _ = setup_order(tmp_path)
    clock.t = clock.t.astimezone(timezone.utc)
    assert bot._auto_cancel_allowed(rec.open_orders()[0]) is True
    clock.t = clock.t.replace(hour=23)
    assert bot._auto_cancel_allowed(rec.open_orders()[0]) is False


def test_same_day_close_cannot_expire_order_from_empty_details_and_zero_aggregate(tmp_path):
    bot,rec,clock,client,_,row=setup_order(tmp_path)
    clock.t=clock.t.replace(hour=15,minute=45)
    client.orders=[]
    client.get_order_totals=MagicMock(return_value={'ord_qty':0,'filled_qty':0,'filled_amt':0})
    before=ledger_state(rec)
    bot._reconcile_orders(clock(),'20250602',allow_cancel=False)
    assert ledger_state(rec)==before
    assert bot.risk.lock.is_locked('005930')
    client.get_order_totals.assert_not_called()
    assert len(rec._query("SELECT * FROM errors WHERE source='reconcile_integrity'"))==1
    client.orders=[{**row,'filled_qty':10,'remaining_qty':0}]
    bot._reconcile_orders(clock(),'20250602',allow_cancel=False)
    assert rec._query('SELECT status FROM orders')[0]['status']=='FILLED'
    assert len(rec._query('SELECT * FROM executions'))==1
    assert not bot.risk.lock.is_locked('005930')


class DurableBot:
    """File-backed synthetic restart harness, never a broker-connected bot."""
    def __init__(self, tmp_path):
        self.client = FakeClient(uptrend_bars())
        template, memory, self.clock = make_bot(tmp_path, self.client, watchlist=())
        self.cfg = template.cfg
        memory.close()
        self.path = tmp_path / 'synthetic-recovery.db'
        self.report_dir = tmp_path / 'reports'
        self.open()
        self.oid = self.rec.record_order(
            code='005930', side='BUY', qty=10, price=100, order_type='MARKET',
            reason='ENTRY', status='SUBMITTED', odno='synthetic-recovery-order',
            org_no='synthetic-origin', trade_date='20250602')
        self.rec.mark_order_sent(self.oid, self.clock() - timedelta(seconds=300))
        self.row = dict(odno='synthetic-recovery-order', org_no='synthetic-origin',
                        code='005930', side='BUY', ord_qty=10, filled_qty=5,
                        avg_price=100.0, remaining_qty=5, cancelled=False,
                        order_date='20250602', order_time='095500')
        self.client.cancel_order = MagicMock(return_value={'message': 'synthetic accepted'})

    def open(self):
        self.rec = TradeRecorder(self.path, self.report_dir)
        risk = RiskManager(self.cfg.risk, self.cfg.market, self.rec, self.cfg.strategy)
        self.bot = TradingBot(self.cfg, self.client, self.rec,
                              Notifier(self.rec, clock=self.clock), risk, clock=self.clock)

    def restart(self):
        self.rec.close()
        self.open()

    def reconcile(self, *, cancel=True):
        self.bot._reconcile_orders(self.clock(), '20250602', allow_cancel=cancel)


@pytest.fixture
def durable_bot(tmp_path):
    h = DurableBot(tmp_path)
    try:
        yield h
    finally:
        h.rec.close()


@pytest.mark.parametrize('quantity,amount', [(0, 0), (5, 500)])
def test_restart_cannot_forget_identity_mismatch_or_reassign_aggregate(durable_bot, quantity, amount):
    h = durable_bot
    h.client.orders = [{**h.row, 'code': '000660'}]
    h.reconcile()
    before = ledger_state(h.rec)
    h.restart()
    h.client.orders = []
    h.client.get_order_totals = MagicMock(return_value={
        'ord_qty': 10, 'filled_qty': quantity, 'filled_amt': amount,
    })
    h.reconcile()
    h.bot._liquidate_all('20250602', {'holdings': []}, 'KILL_SWITCH')
    assert ledger_state(h.rec) == before
    assert h.bot.risk.lock.is_locked('005930')
    h.client.get_order_totals.assert_not_called()
    h.client.cancel_order.assert_not_called()
    assert h.client.placed == []


def test_verified_detail_clears_durable_block_and_replay_after_restart_is_idempotent(durable_bot):
    h = durable_bot
    h.client.orders = [{**h.row, 'side': 'SELL'}]
    h.reconcile(cancel=False)
    h.restart()
    h.client.orders = [dict(h.row)]
    h.reconcile(cancel=False)
    assert h.rec.get_position('005930')['qty'] == 5
    assert h.oid not in h.bot._identity_blocked_orders
    h.restart()
    assert h.oid not in h.bot._identity_blocked_orders
    h.reconcile(cancel=False)
    assert [(r['qty'], r['price']) for r in h.rec._query('SELECT * FROM executions')] == [(5, 100.0)]
    h.client.orders = [{**h.row, 'filled_qty': 10, 'remaining_qty': 0, 'avg_price': 150.0}]
    h.reconcile(cancel=False)
    h.restart()
    h.reconcile(cancel=False)
    assert [(r['qty'], r['price']) for r in h.rec._query('SELECT * FROM executions ORDER BY id')] == [
        (5, 100.0), (5, 200.0)]
    assert h.rec.get_position('005930')['qty'] == 10
    assert h.rec._query('SELECT status FROM orders')[0]['status'] == 'FILLED'
    h.client.cancel_order.assert_not_called()
    assert h.client.placed == []


@pytest.mark.parametrize('marker', ['', 'false', 'corrupt', 'null', '0'])
def test_unknown_persisted_identity_marker_is_blocked_until_matching_detail(durable_bot, marker):
    h = durable_bot
    h.rec.set_meta(h.bot.IDENTITY_REVIEW_META_PREFIX + str(h.oid), marker)
    before = ledger_state(h.rec)
    h.restart()
    h.client.orders = []
    h.client.get_order_totals = MagicMock(side_effect=AssertionError('Unverified aggregate lookup'))
    h.reconcile()
    h.bot._liquidate_all('20250602', {'holdings': []}, 'KILL_SWITCH')
    assert ledger_state(h.rec) == before
    h.client.cancel_order.assert_not_called()
    h.client.get_order_totals.assert_not_called()
    # A temporary missing average can still permit cancelling an independently
    # identified current-day remainder; it must never fabricate an execution.
    h.client.orders = [{**h.row, 'avg_price': 0}]
    h.reconcile()
    assert h.client.cancel_order.call_count == 1
    assert h.rec._query('SELECT * FROM executions') == []
    h.restart()
    assert h.oid not in h.bot._identity_blocked_orders


def test_identity_marker_read_failure_aborts_startup(durable_bot, monkeypatch):
    h = durable_bot
    monkeypatch.setattr(h.rec, 'get_meta', MagicMock(side_effect=OSError('Synthetic read failure')))
    with pytest.raises(ReconciliationStatePersistenceError, match='읽기 실패'):
        TradingBot(h.cfg, h.client, h.rec, Notifier(h.rec, clock=h.clock),
                   RiskManager(h.cfg.risk, h.cfg.market, h.rec, h.cfg.strategy), clock=h.clock)
    h.client.cancel_order.assert_not_called()
    assert h.client.placed == []


def test_identity_marker_write_failure_keeps_current_process_guard_and_symbol_lock(durable_bot, monkeypatch):
    h = durable_bot
    h.client.orders = [{**h.row, 'code': '000660'}]
    before = ledger_state(h.rec)
    monkeypatch.setattr(h.rec, 'set_meta', MagicMock(side_effect=OSError('Synthetic write failure')))
    with pytest.raises(ReconciliationStatePersistenceError, match='저장 실패'):
        h.reconcile()
    assert h.oid in h.bot._identity_blocked_orders
    assert h.bot.risk.lock.is_locked('005930')
    h.client.orders = []
    h.client.get_order_totals = MagicMock(side_effect=AssertionError('Unverified aggregate lookup'))
    with pytest.raises(ReconciliationStatePersistenceError, match='저장 실패'):
        h.reconcile()
    h.bot._liquidate_all('20250602', {'holdings': []}, 'KILL_SWITCH')
    assert ledger_state(h.rec) == before
    h.client.get_order_totals.assert_not_called()
    h.client.cancel_order.assert_not_called()
    assert h.client.placed == []


def test_identity_clear_write_failure_retains_durable_guard_without_partial_fill(durable_bot, monkeypatch):
    h = durable_bot
    h.client.orders = [{**h.row, 'code': '000660'}]
    h.reconcile()
    before = ledger_state(h.rec)
    h.client.orders = [dict(h.row)]
    with monkeypatch.context() as patch:
        patch.setattr(h.rec, 'set_meta', MagicMock(side_effect=OSError('Synthetic clear failure')))
        with pytest.raises(ReconciliationStatePersistenceError, match='저장 실패'):
            h.reconcile()
        h.bot._liquidate_all('20250602', {'holdings': []}, 'KILL_SWITCH')
    assert ledger_state(h.rec) == before
    h.restart()
    h.client.orders = []
    h.client.get_order_totals = MagicMock(side_effect=AssertionError('Unverified aggregate lookup'))
    h.reconcile()
    h.client.cancel_order.assert_not_called()
    h.client.get_order_totals.assert_not_called()
    assert ledger_state(h.rec) == before
    h.client.orders = [dict(h.row)]
    h.reconcile(cancel=False)
    assert h.rec.get_position('005930')['qty'] == 5
    assert len(h.rec._query('SELECT * FROM executions')) == 1


def test_durable_identity_marker_is_scoped_to_original_order_id(durable_bot):
    h = durable_bot
    h.client.orders = [{**h.row, 'code': '000660'}]
    h.reconcile()
    other_id = h.rec.record_order(
        code='000660', side='BUY', qty=2, price=100, order_type='MARKET',
        reason='ENTRY', status='SUBMITTED', odno='other-synthetic-order',
        org_no='synthetic-origin', trade_date='20250602')
    h.rec.mark_order_sent(other_id, h.clock() - timedelta(seconds=300))
    h.restart()
    h.client.orders = [{**h.row, 'odno': 'other-synthetic-order', 'code': '000660',
                        'ord_qty': 2, 'filled_qty': 0, 'avg_price': 0, 'remaining_qty': 2}]
    h.reconcile()
    assert h.oid in h.bot._identity_blocked_orders
    assert other_id not in h.bot._identity_blocked_orders
    assert [call.args[1] for call in h.client.cancel_order.call_args_list] == ['other-synthetic-order']
    assert h.rec._query('SELECT * FROM executions') == []
    assert h.client.placed == []


@pytest.mark.parametrize('entry', ['cycle', 'forever'])
def test_safety_marker_storage_failure_escapes_retry_loops_and_closes_submission_guards(
        durable_bot, monkeypatch, entry):
    h = durable_bot
    h.client.orders = [{**h.row, 'code': '000660'}]
    before = ledger_state(h.rec)
    monkeypatch.setattr(h.rec, 'set_meta', MagicMock(side_effect=OSError('Synthetic write failure')))
    h.bot._sleep = MagicMock(side_effect=AssertionError('Must not retry a failed safety-state write'))
    with pytest.raises(ReconciliationStatePersistenceError, match='저장 실패'):
        if entry == 'cycle':
            h.bot.run_once(h.clock())
        else:
            h.bot.run_forever()
    assert h.bot._market_guard() is False
    assert h.bot._buy_guard('20250602', '005930')() is False
    for side in ('BUY', 'SELL'):
        assert h.bot._place('20250602', '000660', side, 1, 100, 'ENTRY') == 'SKIPPED'
    assert h.bot._cancel('synthetic-origin', 'unknown-synthetic-order') is False
    assert ledger_state(h.rec) == before
    h.bot._sleep.assert_not_called()
    h.client.cancel_order.assert_not_called()
    assert h.client.placed == []
    # A caller swallowing the first exception cannot turn stop/deadline into a
    # successful run. The runner needs the nonzero exit to preserve dirty=True.
    h.bot.stop()
    with pytest.raises(ReconciliationStatePersistenceError):
        h.bot.run_forever(exit_at=h.clock().time())


@pytest.mark.parametrize('argv', [[], ['--once'], ['--check']])
def test_cli_cannot_report_success_after_safety_state_write_failure(durable_bot, monkeypatch, argv):
    import main as main_mod

    h = durable_bot
    h.client.orders = [{**h.row, 'code': '000660'}]
    monkeypatch.setattr(h.rec, 'set_meta', MagicMock(side_effect=OSError('Synthetic write failure')))
    with pytest.raises(ReconciliationStatePersistenceError):
        h.reconcile()
    monkeypatch.setattr(main_mod, 'build_bot', lambda *_: h.bot)
    monkeypatch.setattr(main_mod, 'keep_system_awake', lambda *_: False)
    monkeypatch.setattr(main_mod, 'disable_console_quick_edit', lambda: False)
    monkeypatch.setattr(main_mod.signal, 'signal', lambda *_: None)
    assert main_mod.main(argv) == 1
    h.client.cancel_order.assert_not_called()
    assert h.client.placed == []


def test_cli_startup_read_failure_returns_nonzero_without_starting_bot(monkeypatch):
    import main as main_mod

    monkeypatch.setattr(main_mod, 'build_bot', MagicMock(side_effect=
                        ReconciliationStatePersistenceError('Synthetic safety-state read failure')))
    assert main_mod.main(['--check']) == 1


@pytest.mark.parametrize('failure', ['first_log', 'notification_and_fallback_log'])
def test_diagnostic_failure_cannot_mask_fatal_safety_state_storage_error(durable_bot, monkeypatch, failure):
    h = durable_bot
    h.client.orders = [{**h.row, 'code': '000660'}]
    before = ledger_state(h.rec)
    monkeypatch.setattr(h.rec, 'set_meta', MagicMock(side_effect=OSError('Synthetic write failure')))
    if failure == 'first_log':
        monkeypatch.setattr(h.bot.log, 'error', MagicMock(side_effect=OSError('Synthetic log failure')))
    else:
        monkeypatch.setattr(h.bot.notifier, 'error', MagicMock(side_effect=OSError('Synthetic notify failure')))
        monkeypatch.setattr(h.bot.log, 'exception', MagicMock(side_effect=OSError('Synthetic fallback log failure')))
    with pytest.raises(ReconciliationStatePersistenceError, match='저장 실패'):
        h.bot.run_once(h.clock())
    assert ledger_state(h.rec) == before
    assert h.bot._cancel('synthetic-origin', 'synthetic-recovery-order') is False
    h.client.cancel_order.assert_not_called()
    assert h.client.placed == []
