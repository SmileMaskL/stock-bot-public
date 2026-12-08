"""Synthetic real-mode requests only. No external broker access."""
from unittest.mock import MagicMock
import pytest
from test_bot import FakeClient, make_bot, uptrend_bars
from test_ext_orders import make_client
from kis_api import InvalidOrderError


@pytest.mark.parametrize('side', ['BUY','SELL'])
def test_real_test_intent_blocked_before_recording_or_api(tmp_path, side):
    bot, db, clock = make_bot(tmp_path, FakeClient(uptrend_bars()))
    bot.cfg.mode='real'
    bot.client.place_order=MagicMock()
    assert bot._place('20250602','005930',side,1,10000,'TEST_ORDER') == 'SKIPPED'
    bot.client.place_order.assert_not_called()
    assert db._query('select * from orders') == []
    assert not bot.risk.lock.is_locked('005930')


@pytest.mark.parametrize('mode', ['real','virtual'])
@pytest.mark.parametrize('price', [True,False,float('nan'),float('inf'),-1,0,0.5,10000.5,'10000',None])
def test_invalid_domestic_limit_price_never_reaches_transport(tmp_path, mode, price):
    client=make_client(tmp_path,mode)
    client._request=MagicMock()
    with pytest.raises(InvalidOrderError):
        client.place_order('005930','BUY',1,price=price,order_type='LIMIT')
    client._request.assert_not_called()
