"""Manual plan lifetime tests use synthetic config and mocked KIS transport."""
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
import socket

import pytest
import requests

from ext_orders import (MANUAL_PLAN_MAX_AGE_SECONDS, OrderPlan, OrderRejected,
                        execute, plan_nxt_order, plan_us_order)
from kis_api import OrderBlockedError
from market_sessions import ET, KST
from test_ext_orders import make_cfg, make_client, ok, Resp


@pytest.fixture(autouse=True)
def no_external_network(monkeypatch):
    def blocked(*args, **kwargs):
        raise AssertionError('External requests forbidden in manual-plan tests')
    monkeypatch.setattr(socket.socket, 'connect', blocked)
    monkeypatch.setattr(socket.socket, 'connect_ex', blocked)


def make_plan(market, stamp=None, quote=None, *, quote_observed_at=None, require_quote=True):
    if market == 'NXT':
        stamp = stamp or datetime(2026, 12, 9, 10, tzinfo=KST)
        return plan_nxt_order(make_cfg(nxt={'enabled': True}), stamp, '005930', 'BUY', 1, 70000,
            quote=70000 if quote is None else quote, is_trading_day=lambda day: True,
            require_quote=require_quote, quote_observed_at=quote_observed_at)
    stamp = stamp or datetime(2026, 12, 9, 0, 30, tzinfo=KST)
    return plan_us_order(make_cfg(us={'enabled': True, 'sessions': ['overnight', 'regular', 'after_market', 'pre_market']}),
        stamp, 'AAPL', 'BUY', 1, 190, quote=190 if quote is None else quote,
        require_quote=require_quote, quote_observed_at=quote_observed_at)


@pytest.mark.parametrize('market', ['NXT', 'US'])
@pytest.mark.parametrize('quote', [True, False, float('nan'), float('inf'), float('-inf'),
                                  0, -1, '190', '', {}, [], 10**1000])
def test_nonfinite_boolean_or_malformed_quote_is_rejected_before_band(market, quote):
    with pytest.raises(OrderRejected, match='현재가'):
        make_plan(market, quote=quote)


@pytest.mark.parametrize('market', ['NXT', 'US'])
def test_plans_record_local_observation_without_claiming_exchange_freshness(market):
    plan = make_plan(market)
    assert plan.created_at == plan.quote_observed_at
    assert plan.created_at.tzinfo is not None
    assert plan.quote_time_basis == 'local_observation_not_exchange_timestamp'
    expected = plan.created_at.astimezone(KST).date() if market == 'NXT' else plan.created_at.astimezone(ET).date()
    assert plan.trade_date == expected


@pytest.mark.parametrize('market', ['NXT', 'US'])
@pytest.mark.parametrize('seconds', [0, MANUAL_PLAN_MAX_AGE_SECONDS])
def test_fresh_plan_executes_at_exact_validity_boundary(tmp_path, market, seconds):
    plan = make_plan(market)
    client = make_client(tmp_path)
    client.session.post.return_value = ok({'ODNO': 'synthetic-order'})
    execute(plan, client, lambda: (plan.created_at+timedelta(seconds=seconds)).astimezone(timezone.utc))
    assert client.session.post.call_count == 1


@pytest.mark.parametrize('market', ['NXT', 'US'])
@pytest.mark.parametrize('delta', [timedelta(microseconds=-1),
                                  timedelta(seconds=MANUAL_PLAN_MAX_AGE_SECONDS, microseconds=1),
                                  timedelta(days=1)])
def test_future_expired_or_cross_day_plan_never_sends(tmp_path, market, delta):
    plan = make_plan(market)
    client = make_client(tmp_path)
    with pytest.raises(OrderBlockedError):
        execute(plan, client, lambda: plan.created_at+delta)
    client.session.post.assert_not_called()


@pytest.mark.parametrize('market', ['NXT', 'US'])
@pytest.mark.parametrize('changes', [
    {'created_at': None}, {'quote_observed_at': None}, {'trade_date': None},
    {'created_at': '2026-12-09T10:00:00+09:00'},
    {'quote_observed_at': datetime(2026, 12, 9, 10)},
    {'trade_date': date(2026, 12, 7)}, {'quote': float('nan')}, {'quote': True},
    {'session': 'closed'},
])
def test_missing_or_malformed_restored_plan_evidence_blocks_send(tmp_path, market, changes):
    initial = make_plan(market)
    plan = replace(initial, **changes)
    client = make_client(tmp_path)
    with pytest.raises(OrderBlockedError):
        execute(plan, client, lambda: initial.created_at)
    client.session.post.assert_not_called()


def test_legacy_constructed_plan_without_timestamps_is_preview_only(tmp_path):
    plan = OrderPlan('NXT', '005930', 'BUY', 1, 70000, 'NXT', 'main', False, 'KRW', 70000, 70000)
    assert '005930' in plan.describe()
    client = make_client(tmp_path)
    with pytest.raises(OrderBlockedError):
        execute(plan, client, lambda: datetime(2026, 12, 9, 10, tzinfo=KST))
    client.session.post.assert_not_called()


@pytest.mark.parametrize('market', ['NXT', 'US'])
def test_explicit_original_quote_time_cannot_be_reset_by_new_plan(market):
    stamp = make_plan(market).created_at
    with pytest.raises(OrderRejected, match='관측 시각'):
        make_plan(market, stamp, quote_observed_at=stamp-timedelta(seconds=MANUAL_PLAN_MAX_AGE_SECONDS+1))
    with pytest.raises(OrderRejected, match='관측 시각'):
        make_plan(market, stamp, quote_observed_at=stamp+timedelta(seconds=1))


@pytest.mark.parametrize('market', ['NXT', 'US'])
def test_older_local_quote_expires_before_new_plan_does(tmp_path, market):
    stamp = make_plan(market).created_at
    plan = make_plan(market, stamp, quote_observed_at=stamp-timedelta(seconds=30))
    client = make_client(tmp_path)
    with pytest.raises(OrderBlockedError):
        execute(plan, client, lambda: stamp+timedelta(seconds=31))
    client.session.post.assert_not_called()


def test_us_overnight_uses_reference_trading_day_across_et_midnight(tmp_path):
    stamp = datetime(2026, 12, 8, 23, 59, 50, tzinfo=ET)
    plan = make_plan('US', stamp)
    assert plan.trade_date == date(2026, 12, 9)
    client = make_client(tmp_path)
    client.session.post.return_value = ok({'ODNO': 'synthetic-order'})
    execute(plan, client, lambda: stamp+timedelta(seconds=20))
    assert client.session.post.call_count == 1


def test_quote_from_previous_session_cannot_be_reused_at_new_session(tmp_path):
    stamp = datetime(2026, 12, 9, 9, 30, 5, tzinfo=ET)
    plan = make_plan('US', stamp, quote_observed_at=stamp-timedelta(seconds=10))
    client = make_client(tmp_path)
    with pytest.raises(OrderBlockedError):
        execute(plan, client, lambda: stamp)
    client.session.post.assert_not_called()


@pytest.mark.parametrize('market', ['NXT', 'US'])
def test_token_delay_is_checked_after_token_preparation_before_post(tmp_path, market):
    plan = make_plan(market)
    now = [plan.created_at]
    client = make_client(tmp_path)
    def delayed_token(force=False):
        now[0] += timedelta(seconds=MANUAL_PLAN_MAX_AGE_SECONDS+1)
        return 'SYNTHETIC_TOKEN'
    client.get_token = delayed_token
    with pytest.raises(OrderBlockedError):
        execute(plan, client, lambda: now[0])
    client.session.post.assert_not_called()


@pytest.mark.parametrize('market', ['NXT', 'US'])
@pytest.mark.parametrize('failure', ['connect_timeout', 'rate_limit', 'token_refresh'])
def test_safe_retry_revalidates_original_plan_age_and_never_renews_it(tmp_path, market, failure):
    plan = make_plan(market)
    now = [plan.created_at]
    client = make_client(tmp_path)
    client.get_token = lambda force=False: 'SYNTHETIC_TOKEN'
    def post(*args, **kwargs):
        now[0] += timedelta(seconds=MANUAL_PLAN_MAX_AGE_SECONDS+1)
        if failure == 'connect_timeout':
            raise requests.ConnectTimeout('Synthetic connection failure')
        return Resp({'rt_cd': '1', 'msg_cd': 'EGW00201' if failure == 'rate_limit' else 'SYNTHETIC_AUTH'},
                    status=429 if failure == 'rate_limit' else 401)
    client.session.post.side_effect = post
    with pytest.raises(OrderBlockedError):
        execute(plan, client, lambda: now[0])
    assert client.session.post.call_count == 1


def test_missing_quote_preview_cannot_be_transmitted(tmp_path):
    stamp = datetime(2026, 12, 9, 10, tzinfo=KST)
    plan = plan_nxt_order(make_cfg(nxt={'enabled': True}), stamp, '005930', 'BUY', 1, 70000)
    assert plan.quote is None and plan.warnings
    client = make_client(tmp_path)
    with pytest.raises(OrderBlockedError):
        execute(plan, client, lambda: stamp)
    client.session.post.assert_not_called()
