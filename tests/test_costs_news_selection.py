from datetime import datetime,timedelta
from zoneinfo import ZoneInfo
from broker_costs import daily_costs
from news_selection import select_candidates
import pytest

NOW=datetime(2026,12,8,10,tzinfo=ZoneInfo('Asia/Seoul'))


def test_missing_news_does_not_remove_watchlist_from_data_collection(tmp_path):
    from types import SimpleNamespace
    from test_bot import make_bot,FakeClient,uptrend_bars
    bot,db,clock=make_bot(tmp_path,FakeClient(uptrend_bars()))
    bot.cfg.raw['news_selection']={'enabled':True}
    watched={}
    bot.feed=SimpleNamespace(set_codes=lambda codes:watched.update(feed=codes))
    bot.dart=SimpleNamespace(last_ok=None,set_codes=lambda codes:watched.update(dart=codes))
    try:
        assert bot._scan_codes('20250602')==[]
        bot._update_subscriptions('20250602',{'holdings':[{'code':'SYNTH-HELD'}]})
        assert watched['feed']==watched['dart']
        assert watched['feed'][0]=='SYNTH-HELD'
        assert set(bot.cfg.watchlist).issubset(watched['feed'])
        assert bot._scan_codes('20250602')==[]
        assert not bot.client.placed
    finally: db.close()


@pytest.mark.parametrize('value',[None,'',True,'NaN','Infinity','-1','bad'])
def test_unknown_cost_is_not_zero(value):
    r=daily_costs({'thdt_tlex_amt':value})
    assert r['reported_daily_total_cost_krw'] is None
    assert r['status']=='unavailable'


def test_reported_cost_is_not_allocated_or_finalized():
    r=daily_costs({'thdt_tlex_amt':'123','thdt_buy_amt':'100000','thdt_sll_amt':'40000'})
    assert r['reported_daily_total_cost_krw']=='123'
    assert not r['per_order_cost_verified'] and not r['fee_tax_split_verified']
    assert daily_costs({'thdt_tlex_amt':'0'})['reported_daily_total_cost_krw']=='0'


def test_fresh_disclosures_rank_only_existing_candidates_and_preserve_neutral():
    rows=[dict(stock_code='B',rcept_dt='20261208',severity='positive',rcept_no='1'),
          dict(stock_code='C',rcept_dt='20261208',severity='negative',rcept_no='2'),
          dict(stock_code='UNKNOWN',rcept_dt='20261208',severity='positive',rcept_no='3')]
    r=select_candidates(['A','B','C'],rows,NOW,last_ok=NOW)
    assert [x['code'] for x in r['candidates']]==['B','A']
    assert r['candidates'][1]['priority']==0
    assert r['excluded'][0]['code']=='C'


@pytest.mark.parametrize('last_ok',[None,NOW-timedelta(minutes=16),NOW+timedelta(seconds=1)])
def test_stale_or_future_source_cannot_select(last_ok):
    assert select_candidates(['A'],[],NOW,last_ok=last_ok)['candidates']==[]


def test_future_and_old_disclosures_do_not_influence_selection():
    rows=[dict(stock_code='A',rcept_dt=d,severity='positive',rcept_no=d) for d in ['20261209','20261201']]
    r=select_candidates(['A'],rows,NOW,last_ok=NOW)
    assert r['candidates'][0]['priority']==0
    assert select_candidates(['A'],[],NOW,last_ok=NOW,macro_pause='policy cooldown')['candidates']==[]


def test_missing_news_blocks_buy_but_not_protective_sell(tmp_path):
    from test_bot import make_bot,FakeClient,uptrend_bars
    bot,db,clock=make_bot(tmp_path,FakeClient(uptrend_bars()))
    bot.cfg.raw['news_selection']={'enabled':True}
    try:
        assert bot._place('20250602','005930','BUY',1,10000,'ENTRY')=='SKIPPED'
        assert bot._place('20250602','005930','SELL',1,10000,'STOP_LOSS')=='SUBMITTED'
        assert len(bot.client.placed)==1
    finally: db.close()


def test_daily_cost_snapshots_replace_cumulative_value_not_add(tmp_path):
    import json
    from test_bot import make_bot,FakeClient,uptrend_bars
    client=FakeClient(uptrend_bars())
    bot,db,clock=make_bot(tmp_path,client)
    original=client.get_balance
    amount=['100']
    def balance():
        b=original(); b['broker_costs']=daily_costs({'thdt_tlex_amt':amount[0]})
        return b
    client.get_balance=balance
    try:
        bot._sync_balance('20250602')
        amount[0]='150'; client.cash-=50
        bot._sync_balance('20250602')
        stored=json.loads(db.get_meta('broker_costs:20250602'))
        assert stored['reported_daily_total_cost_krw']=='150'
    finally: db.close()
