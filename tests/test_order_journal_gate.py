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
        assert bot._place('20250602', '005930', side, 1, 10000, 'ENTRY' if side == 'BUY' else 'STOP_LOSS') == 'REJECTED'
        transport.assert_not_called()
        assert db._query('SELECT status FROM orders')[0]['status'] == 'REJECTED'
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
