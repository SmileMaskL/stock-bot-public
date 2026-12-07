from strategy_review import review


def pair(day, kind='ENTRY', pnl=-10, price=100, target=100):
    return [dict(code='SYNTH',side='BUY',qty=1,price=price,trade_date=day,reason=f'{kind} 기준가 {target}'),
            dict(code='SYNTH',side='SELL',qty=1,price=price+pnl,trade_date=day,reason='EOD_CLOSE',pnl=pnl)]


def test_filter_replay_and_prospective_period_are_not_conflated():
    rows=pair('20261201')+pair('20261202','AI_MOMENTUM')+pair('20261203',price=103)+pair('20261208',pnl=5)
    r=review(rows)
    assert r['baseline_before_20261208']['trades']==3
    assert r['observed_after_20261208']['trades']==1
    assert r['historical_fixed_fill_filter_replay']['exclude_ai_and_over_1pct_chase']['trades']==1
    assert r['observed_after_20261208']['estimated_net_pnl']==4.76


def test_test_orders_unknown_pnl_and_incomplete_positions_excluded():
    rows=pair('20261201','TEST_ORDER')+pair('20261202')
    rows[-1]['pnl']=None
    rows+=pair('20261203')[:1]
    r=review(rows)
    assert r['baseline_before_20261208']['trades']==0
    assert r['observed_after_20261208']['net_return_on_traded_notional_pct'] is None


def test_partial_fills_make_one_completed_episode():
    rows=pair('20261201')
    rows[0]['qty']=2
    rows.append(dict(rows[1]))
    r=review(rows)
    assert r['baseline_before_20261208']['trades']==1
    assert r['baseline_before_20261208']['gross_pnl']==-20
