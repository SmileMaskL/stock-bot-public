"""Synthetic real-mode requests only. No external broker access."""
from unittest.mock import MagicMock
import pytest
from test_bot import FakeClient, make_bot, uptrend_bars
from test_ext_orders import make_client
from kis_api import InvalidOrderError
from config import AppConfig, ConfigError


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


def test_unapproved_candidate_blocks_live_before_credentials_or_database(tmp_path, monkeypatch):
    import main
    (tmp_path/'CANDIDATE-NOT-APPROVED.txt').write_text('not approved')
    monkeypatch.setattr(main,'__file__',str(tmp_path/'main.py'))
    monkeypatch.setattr(main,'load_config',lambda *_:AppConfig(mode='real',raw={}))
    secrets=MagicMock()
    monkeypatch.setattr(main,'load_secrets',secrets)
    with pytest.raises(ConfigError,match='Unapproved runtime candidate'):
        main.build_bot(skip_confirm=True)
    secrets.assert_not_called()
