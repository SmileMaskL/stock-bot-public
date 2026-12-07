from datetime import datetime, timedelta, timezone
from pathlib import Path
import pytest
from us_auto import USBot, State, settings, SessionCalendar
from us_auto_api import USPaperAPI, number
from kis_api import KISAPIError


class Calendar:
    def bounds(self, now):
        return now.replace(hour=14, minute=30, second=0), now.replace(hour=21, minute=0, second=0)


class API:
    def __init__(self):
        self.rows, self.bal, self.orders, self.cancels = [], {}, [], []
        self.price = 100
        self.fail = False
    def history(self, start, end): return self.rows
    def holdings(self, exchanges): return self.bal
    def quote(self, symbol, exchange): return {'price': self.price, 'prev_close': 99}
    def buying_power(self, *args): return 2000, 100
    def order(self, symbol, side, qty, price, exchange, guard):
        assert guard()
        self.orders.append((symbol, side, qty, price))
        if self.fail: raise TimeoutError('lost response')
        return {'odno': str(len(self.orders))}
    def cancel(self, *args): self.cancels.append(args)


@pytest.fixture
def env(tmp_path):
    s = settings(Path(__file__).parents[1] / 'us_auto.yaml')
    s['watchlist'] = [{'symbol': 'AAPL', 'exchange': 'NASD'}]
    state = State(tmp_path / 'us.db', 'test-account')
    api = API()
    now = [datetime(2026, 12, 7, 15, tzinfo=timezone.utc)]
    bot = USBot(api, state, s, Calendar(), lambda: now[0])
    yield bot, api, state, now
    state.close()


def row(qty=4, filled=2, amount=200, left=2, status='접수'):
    return dict(odno='0001', ord_dt='20261207', pdno='AAPL', sll_buy_dvsn_cd='02',
                ovrs_excg_cd='NASD', tr_crcy_cd='USD', ft_ord_qty=str(qty),
                ft_ccld_qty=str(filled), ft_ccld_amt3=str(amount), nccs_qty=str(left), prcs_stat_name=status)


def test_trend_buys_after_warmup_and_not_again_while_pending(env):
    bot, api, st, now = env
    for i in range(20):
        api.price = 100 + i * .01
        bot.tick()
        now[0] += timedelta(minutes=1)
    assert len(api.orders) == 1 and api.orders[0][1] == 'BUY'
    api.rows = [row()]
    bot.tick()
    assert len(api.orders) == 1
    assert st.data['positions']['AAPL']['qty'] == 2


def test_partial_fills_are_cumulative_and_persisted(env):
    bot, api, st, now = env
    bot.submit('AAPL', 'NASD', 'BUY', 4, 100, now[0])
    api.rows = [row()]
    bot.reconcile(now[0]); bot.reconcile(now[0])
    assert st.data['positions']['AAPL']['qty'] == 2
    api.rows = [row(filled=4, amount=401, left=0)]
    bot.reconcile(now[0])
    assert st.data['positions']['AAPL']['qty'] == 4
    assert st.data['positions']['AAPL']['cost'] == pytest.approx(401 * 1.0025)
    assert not bot.pending()
    recovered = State(st.db.execute('PRAGMA database_list').fetchone()[2], 'test-account')
    assert recovered.data == st.data
    recovered.close()


def test_uncertain_submit_is_persisted_and_not_retried(env):
    bot, api, st, now = env
    api.fail = True
    with pytest.raises(TimeoutError): bot.submit('AAPL', 'NASD', 'BUY', 4, 100, now[0])
    with pytest.raises(RuntimeError, match='Uncertain'): bot.tick()
    assert len(api.orders) == 1
    bot.submit('AAPL', 'NASD', 'BUY', 4, 100, now[0])
    assert len(api.orders) == 1


def test_cancel_ack_does_not_release_pending(env):
    bot, api, st, now = env
    bot.submit('AAPL', 'NASD', 'BUY', 4, 100, now[0])
    api.rows = [row()]
    now[0] += timedelta(minutes=3)
    bot.reconcile(now[0]); bot.reconcile(now[0])
    assert len(api.cancels) == 1 and bot.pending()
    api.rows = [row(left=0, status='취소완료')]
    bot.reconcile(now[0])
    assert not bot.pending() and st.data['positions']['AAPL']['qty'] == 2


@pytest.mark.parametrize('change', [{'ft_ccld_qty':'nan'}, {'ft_ord_qty':'5'}, {'pdno':'MSFT'}, {'ft_ccld_amt3':'-1'}, {'tr_crcy_cd':'KRW'}])
def test_malformed_history_fails_closed(env, change):
    bot, api, st, now = env
    bot.submit('AAPL', 'NASD', 'BUY', 4, 100, now[0])
    api.rows = [{**row(), **change}]
    with pytest.raises((RuntimeError, KISAPIError)): bot.reconcile(now[0])
    assert bot.pending() and not st.data['positions']


@pytest.mark.parametrize('price', [97, 104])
def test_stop_loss_and_take_profit_sell_owned_shares(env, price):
    bot, api, st, now = env
    st.data['positions']['AAPL'] = {'qty': 2, 'cost': 200, 'exchange': 'NASD'}
    api.bal = {('NASD', 'AAPL'): {'qty': 2, 'sellable': 2}}
    api.price = price
    assert bot.tick() == 'exit'
    assert api.orders[0][1:3] == ('SELL', 2)


def test_external_holdings_not_sold_and_mismatch_blocks(env):
    bot, api, st, now = env
    api.bal = {('NASD', 'AAPL'): {'qty': 5, 'sellable': 5}}
    api.price = 95
    bot.tick()
    assert not api.orders
    st.data['positions']['AAPL'] = {'qty': 2, 'cost': 200, 'exchange': 'NASD'}
    with pytest.raises(RuntimeError, match='mismatch'): bot.tick()
    assert not api.orders


def test_external_open_order_blocks_entry(env):
    bot, api, st, now = env
    api.rows = [row()]
    with pytest.raises(RuntimeError, match='External'): bot.tick()
    assert not api.orders


def test_cash_budget_and_closed_market(env):
    bot, api, st, now = env
    now[0] = now[0].replace(hour=22)
    assert bot.tick() == 'closed'
    bot.submit('AAPL', 'NASD', 'BUY', 1, 100, now[0])
    assert not api.orders


def test_daily_loss_latches_and_persists(env):
    bot, api, st, now = env
    bot.tick()
    st.data['realized'] = -70
    bot.tick()
    assert st.data['kill']
    st.data['realized'] = 0
    bot.tick()
    assert st.data['kill']


def test_account_mismatch(tmp_path):
    state = State(tmp_path/'us.db', 'one'); state.close()
    with pytest.raises(ValueError, match='account mismatch'): State(tmp_path/'us.db', 'two')


def test_settings_reject_invalid(tmp_path):
    import yaml
    original = settings(Path(__file__).parents[1] / 'us_auto.yaml')
    for value in [float('nan'), True, -1, 0]:
        cfg = tmp_path/'config.yaml'
        cfg.write_text(yaml.safe_dump({**original, 'budget_usd': value}), encoding='utf-8')
        with pytest.raises(ValueError): settings(cfg)


def test_official_calendar_dst_holiday_early_close():
    pytest.importorskip('exchange_calendars')
    cal = SessionCalendar()
    def at(day): return datetime.fromisoformat(day+'T16:00:00+00:00')
    assert cal.bounds(at('2026-12-25')) is None
    assert cal.bounds(at('2026-12-06')) is None
    assert cal.bounds(at('2026-12-07'))[0].hour == 14
    assert cal.bounds(at('2026-07-06'))[0].hour == 13
    assert cal.bounds(at('2026-11-27'))[1].hour == 18
    assert SessionCalendar(['2026-12-07']).bounds(at('2026-12-07')) is None


def test_virtual_history_filters_and_pagination():
    class Client:
        mode = 'virtual'
        calls = []
        def _account(self): return {'CANO': 'dummy'}
        def request(self, *args, **kw):
            self.calls.append((args, kw))
            if len(self.calls) == 1:
                return {'output':[row()], 'ctx_area_fk200':'f', 'ctx_area_nk200':'n'}, {'tr_cont':'M'}
            return {'output':[]}, {}
    c = Client()
    assert len(USPaperAPI(c).history('20261207', '20261207')) == 1
    assert c.calls[0][0][2] == 'VTTS3035R'
    p = c.calls[0][1]['params']
    assert p['PDNO'] == p['OVRS_EXCG_CD'] == p['ODNO'] == ''
    assert p['SLL_BUY_DVSN'] == p['CCLD_NCCS_DVSN'] == '00'
    assert c.calls[1][1]['tr_cont'] == 'N'


def test_real_api_refused():
    class Client: mode = 'real'
    with pytest.raises(ValueError): USPaperAPI(Client())

def test_sell_fill_updates_profit_and_removes_position(env):
    bot, api, st, now = env
    st.data['positions']['AAPL'] = {'qty': 2, 'cost': 200, 'exchange': 'NASD'}
    bot.submit('AAPL', 'NASD', 'SELL', 2, 104, now[0])
    api.rows = [{**row(qty=2, filled=2, amount=208, left=0), 'sll_buy_dvsn_cd':'01'}]
    bot.reconcile(now[0]); bot.reconcile(now[0])
    assert not st.data['positions']
    assert st.data['realized'] == pytest.approx(8 - 208 * .0025)

def test_early_close_exits_before_close(env):
    bot, api, st, now = env
    class Early:
        def bounds(self, now):
            return now.replace(hour=14, minute=30), now.replace(hour=18, minute=0)
    bot.calendar = Early()
    now[0] = now[0].replace(hour=17, minute=46)
    st.data['positions']['AAPL'] = {'qty': 2, 'cost': 200, 'exchange': 'NASD'}
    api.bal = {('NASD', 'AAPL'): {'qty':2, 'sellable':2}}
    assert bot.tick() == 'exit'

def test_zero_buying_power_never_orders(env):
    bot, api, st, now = env
    api.buying_power = lambda *args: (0, 0)
    for i in range(21):
        api.price = 100 + i*.01
        bot.tick(); now[0] += timedelta(minutes=1)
    assert not api.orders

def test_broker_rejection_is_not_uncertain(env):
    bot, api, st, now = env
    def reject(*args): raise KISAPIError('REJECTED', 'no funds')
    api.order = reject
    with pytest.raises(KISAPIError): bot.submit('AAPL','NASD','BUY',1,100,now[0])
    assert not bot.pending()
    assert 'AAPL' in st.data['entries']

def test_entry_guard_rechecks_cutoff(env):
    from kis_api import OrderBlockedError
    bot, api, st, now = env
    now[0] = now[0].replace(hour=20, minute=29, second=50)
    def delayed(symbol, side, qty, price, exchange, guard):
        now[0] += timedelta(seconds=20)
        assert not guard()
        raise OrderBlockedError('BLOCKED', 'not sent')
    api.order = delayed
    with pytest.raises(OrderBlockedError): bot.submit('AAPL','NASD','BUY',1,100,now[0])
    assert not bot.pending()
