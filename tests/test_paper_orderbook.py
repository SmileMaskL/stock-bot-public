"""Synthetic GET-only paper quotes; no broker access or trading activation."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock
import socket

import pytest

import kis_api
from kis_api import KISAPIError, KST
from test_bot import FakeResp, make_client


NOW = datetime(2026, 12, 9, 10, 0, 3, tzinfo=KST)


@pytest.fixture(autouse=True)
def forbid_network(monkeypatch):
    def blocked(*args, **kwargs):
        raise AssertionError('External network forbidden in synthetic quote tests')
    monkeypatch.setattr(socket.socket, 'connect', blocked)
    monkeypatch.setattr(socket.socket, 'connect_ex', blocked)


@pytest.fixture
def quote_client(tmp_path, monkeypatch):
    state = SimpleNamespace(now=NOW, monotonic=100.0)
    session = MagicMock()
    session.get.return_value = FakeResp(200, {'rt_cd': '0', 'output1': {
        'askp1': '10010', 'bidp1': '10000', 'aspr_acpt_hour': '100002'}})
    client = make_client(tmp_path, session=session, clock=lambda: state.now)
    # Authentication is independently tested. Even token POST is forbidden here.
    monkeypatch.setattr(client, '_headers', lambda tr, cont: {'tr_id': tr})
    monkeypatch.setattr(kis_api.time, 'monotonic', lambda: state.monotonic)
    return SimpleNamespace(client=client, session=session, clock=state)


def output(h, **changes):
    body = {'askp1': '10010', 'bidp1': '10000', 'aspr_acpt_hour': '100002'}
    body.update(changes)
    h.session.get.return_value = FakeResp(200, {'rt_cd': '0', 'output1': body})


def test_official_virtual_route_is_get_only_and_preserves_server_time(quote_client):
    h = quote_client
    result = h.client.get_paper_orderbook('000001')
    assert result == {'code': '000001', 'bid': 10000.0, 'ask': 10010.0,
        'observed_at': '2026-12-09T10:00:02+09:00', 'received_at': NOW.isoformat(),
        'market': 'KRX', 'supported': True}
    call = h.session.get.call_args
    assert call.args == ('https://openapivts.koreainvestment.com:29443/uapi/domestic-stock/v1/quotations/inquire-asking-price-exp-ccn',)
    assert call.kwargs['headers']['tr_id'] == 'FHKST01010200'
    assert call.kwargs['params'] == {'FID_COND_MRKT_DIV_CODE': 'J', 'FID_INPUT_ISCD': '000001'}
    assert call.kwargs['allow_redirects'] is False
    assert h.session.get.call_count == 1
    h.session.post.assert_not_called()


@pytest.mark.parametrize('mode', ['real', '', None])
def test_nonvirtual_mode_rejects_before_any_request(quote_client, mode):
    h = quote_client
    h.client.mode = mode
    with pytest.raises(KISAPIError, match='PAPER_ONLY'):
        h.client.get_paper_orderbook('000001')
    h.session.get.assert_not_called()
    h.session.post.assert_not_called()


@pytest.mark.parametrize('code', [None, True, 1, '', '1', '０００００１', ' 000001', '000001 '])
def test_malformed_code_rejects_before_network(quote_client, code):
    with pytest.raises(KISAPIError):
        quote_client.client.get_paper_orderbook(code)
    quote_client.session.get.assert_not_called()


@pytest.mark.parametrize('field', ['bidp1', 'askp1'])
@pytest.mark.parametrize('value', [None, True, False, '', 'NaN', 'Infinity', float('nan'),
    float('inf'), '-1', '0', 0, [], {}, 'PRIVATE-SYNTHETIC', '1,000', '１', '9'*400,
    '0.' + '0'*400 + '1'])
def test_missing_malformed_nonfinite_or_nonpositive_quote_is_not_supported(quote_client, field, value):
    h = quote_client
    output(h, **{field: value})
    with pytest.raises(KISAPIError) as error:
        h.client.get_paper_orderbook('000001')
    assert error.value.msg_cd == 'BAD_PAPER_QUOTE'
    assert 'PRIVATE-SYNTHETIC' not in str(error.value)
    h.session.post.assert_not_called()


@pytest.mark.parametrize('server_time', [None, '', 100002, True, '10002', '100002.0', ' 100002',
    '240000', '106000', '100060', '１００００２'])
def test_missing_or_invalid_server_time_never_uses_local_receipt_as_quote(quote_client, server_time):
    output(quote_client, aspr_acpt_hour=server_time)
    with pytest.raises(KISAPIError, match='BAD_PAPER_QUOTE'):
        quote_client.client.get_paper_orderbook('000001')


@pytest.mark.parametrize('server_time', ['095957', '100004'])
def test_stale_or_future_server_time_is_rejected(quote_client, server_time):
    output(quote_client, aspr_acpt_hour=server_time)
    with pytest.raises(KISAPIError, match='STALE_PAPER_QUOTE'):
        quote_client.client.get_paper_orderbook('000001')


@pytest.mark.parametrize('server_time', ['095958', '100003'])
def test_zero_and_five_second_server_age_boundaries_are_allowed(quote_client, server_time):
    output(quote_client, aspr_acpt_hour=server_time)
    assert quote_client.client.get_paper_orderbook('000001')['supported'] is True


@pytest.mark.parametrize('body', [None, [], {'output1': []}, {'output': {'stck_prpr': '10000'}},
    {'output2': {'askp1': '10010', 'bidp1': '10000', 'aspr_acpt_hour': '100002'}}])
def test_no_current_price_or_expected_execution_fallback(quote_client, monkeypatch, body):
    h = quote_client
    monkeypatch.setattr(h.client, 'request', lambda *args, **kwargs: (body, {}))
    with pytest.raises(KISAPIError, match='BAD_PAPER_QUOTE'):
        h.client.get_paper_orderbook('000001')


@pytest.mark.parametrize('bid,ask,allowed', [('10000','10000',True), ('10000','10020',True),
    ('10000','10020.01',False), ('10010','10000',False)])
def test_crossed_and_wide_book_fail_with_exact_spread_boundary(quote_client, bid, ask, allowed):
    output(quote_client, bidp1=bid, askp1=ask)
    if allowed:
        assert quote_client.client.get_paper_orderbook('000001')['supported'] is True
    else:
        with pytest.raises(KISAPIError, match='BAD_PAPER_QUOTE'):
            quote_client.client.get_paper_orderbook('000001')


@pytest.mark.parametrize('wall_delta,mono_delta', [(5.001,1), (1,5.001), (-1,1), (1,-1), (1,float('nan'))])
def test_entire_request_duration_checks_wall_and_monotonic_clocks(quote_client, wall_delta, mono_delta):
    h = quote_client
    def slow_get(*args, **kwargs):
        h.clock.now += timedelta(seconds=wall_delta)
        h.clock.monotonic += mono_delta
        return FakeResp(200, {'rt_cd':'0','output1': {'bidp1':'10000','askp1':'10010',
            'aspr_acpt_hour':h.clock.now.strftime('%H%M%S')}})
    h.session.get.side_effect = slow_get
    with pytest.raises(KISAPIError, match='STALE_PAPER_QUOTE'):
        h.client.get_paper_orderbook('000001')


def test_token_header_wait_is_included_in_quote_request_budget(quote_client, monkeypatch):
    h = quote_client
    def headers(tr, cont):
        h.clock.monotonic += 6
        return {'tr_id':tr}
    monkeypatch.setattr(h.client, '_headers', headers)
    with pytest.raises(KISAPIError, match='STALE_PAPER_QUOTE'):
        h.client.get_paper_orderbook('000001')


def test_exact_five_second_total_request_budget_is_allowed(quote_client):
    h = quote_client
    def boundary_get(*args, **kwargs):
        h.clock.now += timedelta(seconds=5)
        h.clock.monotonic += 5
        return FakeResp(200, {'rt_cd':'0','output1': {
            'bidp1':'10000','askp1':'10010','aspr_acpt_hour':'100008'}})
    h.session.get.side_effect = boundary_get
    assert h.client.get_paper_orderbook('000001')['supported'] is True


def test_retry_wait_is_included_even_when_final_quote_is_fresh(quote_client):
    h = quote_client
    def retry_get(*args, **kwargs):
        if h.session.get.call_count == 1:
            h.clock.monotonic += 3
            return FakeResp(429, {'rt_cd':'1','msg_cd':'EGW00201'})
        h.clock.monotonic += 3
        return FakeResp(200, {'rt_cd':'0','output1': {'bidp1':'10000','askp1':'10010','aspr_acpt_hour':'100003'}})
    h.session.get.side_effect = retry_get
    with pytest.raises(KISAPIError, match='STALE_PAPER_QUOTE'):
        h.client.get_paper_orderbook('000001')
    assert h.session.get.call_count == 2
    h.session.post.assert_not_called()


@pytest.mark.parametrize('stamp', [None, '2026-12-09T10:00:03+09:00', NOW.replace(tzinfo=None)])
def test_clock_without_aware_datetime_blocks_before_get(quote_client, stamp):
    h = quote_client
    h.clock.now = stamp
    with pytest.raises(KISAPIError, match='BAD_PAPER_QUOTE'):
        h.client.get_paper_orderbook('000001')
    h.session.get.assert_not_called()


def test_utc_clock_is_bound_to_kst_day(quote_client):
    h = quote_client
    h.clock.now = NOW.astimezone(timezone.utc)
    assert h.client.get_paper_orderbook('000001')['received_at'] == NOW.isoformat()


def test_request_crossing_midnight_cannot_invent_server_trade_date(quote_client):
    h = quote_client
    h.clock.now = NOW.replace(hour=23, minute=59, second=59)
    def next_day_get(*args, **kwargs):
        h.clock.now += timedelta(seconds=2)
        h.clock.monotonic += 2
        return FakeResp(200, {'rt_cd':'0','output1': {'bidp1':'10000','askp1':'10010','aspr_acpt_hour':'000001'}})
    h.session.get.side_effect = next_day_get
    with pytest.raises(KISAPIError, match='STALE_PAPER_QUOTE'):
        h.client.get_paper_orderbook('000001')
