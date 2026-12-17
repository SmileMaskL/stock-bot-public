"""A storage failure must never turn into an unjournaled broker order."""
from unittest.mock import MagicMock
import pytest
from test_bot import FakeClient, make_bot, uptrend_bars


@pytest.mark.parametrize('mode', ['virtual', 'real'])
@pytest.mark.parametrize('side', ['BUY', 'SELL'])
@pytest.mark.parametrize('failure', ['write_failed', 'intent_missing'])
def test_order_journal_failure_blocks_transport_and_alerts(tmp_path, mode, side, failure):
    bot, db, clock = make_bot(tmp_path, FakeClient(uptrend_bars()))
    bot.cfg.mode = mode
    bot._buy_guard = lambda *args: lambda: True
    bot._ai_allows = lambda *args: True
    bot.notifier.error = MagicMock()
    transport = MagicMock()
    if mode == "real" and side == "SELL":
        bot.manage_external = False
        oid = db.record_order(code="005930", side="BUY", qty=1, price=10000, order_type="LIMIT",
                              reason="ENTRY", status="FILLED", trade_date="20250602", odno="2")
        db.record_execution(order_id=oid, odno="2", code="005930", side="BUY", qty=1, price=10000, trade_date="20250602")
        db.update_order(oid, filled_qty=1, avg_fill_price=10000)
        db.reset_position("005930", entry_date="20250602", avg_price=10000, qty=1)
        bot._last_holdings["005930"] = 1
        bot._last_sellable["005930"] = 1
    real_mark = db.mark_order_sent

    def mark(order_id, now):
        if failure == 'write_failed':
            raise OSError('simulated storage failure')
        real_mark(order_id + 1000, now)

    db.mark_order_sent = mark

    def send(*args, guard, **kwargs):
        assert guard()
        transport()
        raise AssertionError('Must not reach transport')

    bot.client.place_order = send
    try:
        assert bot._place('20250602', '005930', side, 1, 10000, 'ENTRY' if side == 'BUY' else 'STOP_LOSS',
                          limit_price=10000 if side == 'BUY' else None) == 'REJECTED'
        transport.assert_not_called()
        assert db._query('SELECT status FROM orders ORDER BY id DESC')[0]['status'] == 'REJECTED'
        assert not bot.risk.lock.is_locked('005930')
        bot.notifier.error.assert_called_once()
    finally:
        db.close()


def test_order_journal_success_records_actual_send_time(tmp_path):
    bot, db, clock = make_bot(tmp_path, FakeClient(uptrend_bars()))
    def send(*args, guard, **kwargs):
        assert guard()
        assert db._query('SELECT ts FROM orders')[0]['ts'] == clock().isoformat(timespec='seconds')
        return {'odno':'synthetic', 'org_no':'test', 'message':'ok'}
    bot.client.place_order = send
    try:
        assert bot._place('20250602', '005930', 'SELL', 1, 10000, 'STOP_LOSS') == 'SUBMITTED'
    finally:
        db.close()


@pytest.mark.parametrize('mode', ['virtual', 'real'])
@pytest.mark.parametrize('failure', ['ack_write', 'uncertain_write', 'rejection_write'])
def test_order_journal_failure_retains_lock_and_prevents_retry(tmp_path, mode, failure):
    from kis_api import InvalidOrderError, OrderUncertainError
    client = FakeClient(uptrend_bars())
    bot, db, clock = make_bot(tmp_path, client)
    bot.cfg.mode = mode
    bot._buy_guard = lambda *args: lambda: True
    bot._ai_allows = lambda *args: True
    bot.notifier.error = MagicMock()
    original_update = db.update_order

    def update(order_id, **kwargs):
        if failure != 'ack_write' or kwargs.get('status') == 'SUBMITTED':
            raise OSError('simulated full disk')
        return original_update(order_id, **kwargs)

    db.update_order = update
    def send(*args, guard, **kwargs):
        assert guard()
        if failure == 'uncertain_write':
            raise OrderUncertainError('UNCERTAIN', 'synthetic timeout')
        if failure == 'rejection_write':
            raise InvalidOrderError('synthetic rejection')
        return {'odno':'synthetic', 'org_no':'test', 'message':'ok'}
    client.place_order = MagicMock(side_effect=send)
    try:
        assert bot._place('20250602','005930','BUY',1,10000,'ENTRY',limit_price=10000) == 'UNCERTAIN'
        assert bot.risk.lock.is_locked('005930')
        row = db.open_orders()[0]
        assert row['status'] in ('PENDING_SUBMIT', 'UNCERTAIN')
        assert not row['odno']  # partial acknowledgment transaction rolled back
        assert bot._place('20250602','005930','BUY',1,10000,'ENTRY',limit_price=10000) == 'SKIPPED'
        client.place_order.assert_called_once()
        assert bot.notifier.error.called
    finally:
        db.close()


def test_order_journal_ack_failure_recovers_by_broker_query_without_resubmit(tmp_path):
    client = FakeClient(uptrend_bars())
    client.quote = {'price':10000}
    bot, db, clock = make_bot(tmp_path, client)
    bot._buy_guard = lambda *args: lambda: True
    bot._ai_allows = lambda *args: True
    original = db.set_order_number
    original_send = client.place_order
    def send(*args, guard, **kwargs):
        assert guard()
        return original_send(*args, **kwargs)
    client.place_order = send
    db.set_order_number = MagicMock(side_effect=OSError('synthetic disk failure'))
    try:
        assert bot._place('20250602','005930','BUY',1,10000,'ENTRY',limit_price=10000) == 'UNCERTAIN'
        db.set_order_number = original
        client.orders[0]['order_time'] = clock().strftime('%H%M%S')
        bot._reconcile_orders(clock(), '20250602', allow_cancel=False)
        row = db._query('SELECT status, odno FROM orders')[0]
        assert row['status'] == 'FILLED'
        assert row['odno'] == '1'
        assert len(client.placed) == 1
        assert len(db._query('SELECT * FROM executions')) == 1
        bot._reconcile_orders(clock(), '20250602', allow_cancel=False)
        assert len(db._query('SELECT * FROM executions')) == 1
    finally:
        db.close()


def test_order_journal_commit_failure_rolls_back_and_allows_durable_recovery(tmp_path):
    import sqlite3
    bot, db, clock = make_bot(tmp_path, FakeClient(uptrend_bars()))
    real = db._conn
    class FailOneCommit:
        failed = False
        def __getattr__(self, name):
            return getattr(real, name)
        def execute(self, sql, *args):
            if sql == 'COMMIT' and not self.failed:
                self.failed = True
                raise sqlite3.OperationalError('synthetic commit failure')
            return real.execute(sql, *args)
    try:
        oid = db.record_order(code='005930',side='BUY',qty=1,price=10000,
                              order_type='MARKET',reason='ENTRY',status='PENDING_SUBMIT')
        db._conn = FailOneCommit()
        with pytest.raises(sqlite3.OperationalError):
            with db.transaction():
                db.set_order_number(oid, 'synthetic', 'test')
                db.update_order(oid, status='SUBMITTED')
        assert not real.in_transaction
        row = db.open_orders()[0]
        assert row['status'] == 'PENDING_SUBMIT' and not row['odno']
        db.update_order(oid, status='UNCERTAIN')
        assert not real.in_transaction
        assert db.open_orders()[0]['status'] == 'UNCERTAIN'
    finally:
        db._conn = real
        db.close()
