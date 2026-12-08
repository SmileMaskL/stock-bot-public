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


def test_empty_performance_not_reported_as_zero_risk_or_infinite_profit():
    r=review([])['performance_evidence']
    assert r['profit_factor'] is None and r['win_rate_pct'] is None
    assert r['account_max_drawdown_pct'] is None
    assert all(s['estimated_net_pnl'] is None for s in r['cost_sensitivity'])


def test_additional_costs_can_turn_gross_winner_into_net_loss():
    r=review(pair('20261208',pnl=0.4))['performance_evidence']
    scenarios=r['cost_sensitivity']
    assert scenarios[0]['estimated_net_pnl']>0
    assert scenarios[-1]['estimated_net_pnl']<0
    assert not r['live_profitability_verified']


def test_losses_and_profit_factor_are_closed_trade_diagnostics():
    r=review(pair('20261208',pnl=-3)+pair('20261209',pnl=-2)+pair('20261210',pnl=6))['performance_evidence']
    assert r['max_consecutive_losses']==2
    assert r['win_rate_pct']==33.33
    assert r['profit_factor']>0
    assert r['account_max_drawdown_pct'] is None


def test_news_comparison_uses_order_marker_not_just_calendar_date():
    old=pair('20261208',pnl=1)
    news=pair('20261209',pnl=2)
    news[0]['reason']+=' / 뉴스선정 synthetic'
    r=review(old+news)['news_strategy_validation']
    assert r['news_marked']['trades']==1 and r['without_news_marker']['trades']==1
    assert not r['profitability_verified']


def test_scale_in_with_changed_news_policy_is_not_new_strategy_evidence():
    rows=pair('20261208',pnl=3)
    extra=dict(rows[0],reason=rows[0]['reason']+' / 뉴스선정 synthetic')
    rows.insert(1,extra)
    rows[-1]['qty']=2
    r=review(rows)['news_strategy_validation']
    assert r['news_marked']['trades']==0
    assert r['without_news_marker']['trades']==0
    assert r['mixed_entry_provenance']['trades']==1


def test_different_commits_on_scale_in_are_not_attributed_to_first_commit():
    rows=pair('20261208',pnl=3)
    rows[0]['reason']+=' / source_commit '+'a'*40+' / 뉴스선정 synthetic'
    extra=dict(rows[0],reason=rows[0]['reason'].replace('a'*40,'b'*40))
    rows.insert(1,extra)
    rows[-1]['qty']=2
    r=review(rows)['news_strategy_validation']
    assert r['news_marked']['trades']==0
    assert r['by_source_commit']['mixed']['trades']==1


def test_identical_version_partial_fills_stay_one_version_cohort():
    rows=pair('20261208',pnl=3)
    rows[0]['reason']+=' / source_commit '+'c'*40+' / 뉴스선정 synthetic'
    rows.insert(1,dict(rows[0]))
    rows[-1]['qty']=2
    r=review(rows)['news_strategy_validation']
    assert r['news_marked']['trades']==1
    assert r['by_source_commit']['c'*40]['trades']==1
    assert not r['profitability_verified']
