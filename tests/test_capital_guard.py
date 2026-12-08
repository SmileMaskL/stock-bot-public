import pytest
from test_bot import make_bot, FakeClient, uptrend_bars
from capital_guard import CapitalGuard


def policy():
    return dict(enabled=True,daily_target_pct=0.5,drawdown_target_pct=0.5,reserve_pct=0.15,
                buy_fee_pct=0.5,sell_fee_pct=0.5,sell_tax_pct=0.3,slippage_each_side_pct=0.1,
                stop_loss_pct=2,min_net_target_pct=0.3,max_entries_per_day=2,broker_rates_verified=False)


def setup(tmp_path):
    bot,db,clock=make_bot(tmp_path,FakeClient(uptrend_bars()))
    guard=CapitalGuard(policy(),db)
    bot.risk.capital=guard
    bot.risk.init_day('20250602',1000000)
    guard.observe('20250602',1000000)
    return bot,db,guard


def test_drawdown_halt_survives_restart_and_next_day(tmp_path):
    bot,db,g=setup(tmp_path)
    try:
        assert g.observe('20250602',996500)
        restored=CapitalGuard(policy(),db)
        bot.risk.init_day('20250603',1000000)
        assert restored.observe('20250603',1000000)
        assert bot.risk.is_kill_switch('20250603')
        assert not restored.allow_entry('20250603',3.5)[0]
    finally: db.close()


def test_peak_not_reset_on_restart_or_historical_bootstrap(tmp_path):
    bot,db,g=setup(tmp_path)
    try:
        g.observe('20250602',1020000)
        restored=CapitalGuard(policy(),db)
        assert restored.observe('20250602',1016400)
        assert float(db.get_meta(g.PEAK))==1020000
    finally: db.close()


def test_historical_peak_is_retained_on_first_activation(tmp_path):
    bot,db,clock=make_bot(tmp_path,FakeClient(uptrend_bars()))
    try:
        db.record_balance(1000000,1000000,[],trade_date='20250601')
        bot.risk.init_day('20250602',990000)
        g=CapitalGuard(policy(),db)
        assert g.observe('20250602',990000)
    finally: db.close()


def test_cost_gate_and_daily_count_do_not_block_second_pending_order(tmp_path):
    bot,db,g=setup(tmp_path)
    try:
        assert not g.allow_entry('20250602',1)[0]
        assert g.allow_entry('20250602',3.5)[0]
        assert not g.allow_entry('20250602',3.5,is_real=True)[0]
        ids=[]
        for n in range(2):
            assert g.allow_entry('20250602',3.5)[0]
            ids.append(db.record_order(code=str(n),side='BUY',qty=1,price=100,order_type='LIMIT',
                       reason='ENTRY',status='PENDING_SUBMIT',trade_date='20250602'))
            assert g.allow_entry('20250602',3.5,exclude_order_id=ids[-1])[0]
        assert not g.allow_entry('20250602',3.5)[0]
    finally: db.close()


def test_position_budget_shrinks_with_remaining_loss_headroom(tmp_path):
    bot,db,g=setup(tmp_path)
    try:
        before=g.position_budget('20250602',1000000,2)
        assert before==pytest.approx(50000)
        g.observe('20250602',997000)
        assert g.position_budget('20250602',997000,2)<before/5
    finally: db.close()


@pytest.mark.parametrize('field,value',[('reserve_pct',0.5),('buy_fee_pct',float('nan')),
                                       ('max_entries_per_day',0),('drawdown_target_pct',-1)])
def test_invalid_protection_configuration_fails_closed(tmp_path,field,value):
    bot,db,g=setup(tmp_path)
    try:
        p=policy(); p[field]=value
        with pytest.raises(ValueError): CapitalGuard(p,db)
    finally: db.close()


def test_costs_do_not_block_exit_or_create_profit_ceiling(tmp_path):
    bot,db,g=setup(tmp_path)
    try:
        bot._buy_guard=lambda *args: lambda: True
        bot._ai_allows=lambda *args: True
        assert bot._place('20250602','005930','SELL',1,10000,'STOP_LOSS')=='SUBMITTED'
        assert g.observe('20250602',2000000) is None
        assert g.allow_entry('20250602',3.5)[0]
    finally: db.close()


def test_gap_can_exceed_target_but_latches_protection(tmp_path):
    bot,db,g=setup(tmp_path)
    try:
        assert g.observe('20250602',980000)
        # 2% gap exceeds the 0.5% target before the next observation.
        assert (1000000-980000)/1000000*100>g.p['daily_target_pct']
        assert bot.risk.is_kill_switch('20250602')
        assert not g.allow_entry('20250602',3.5)[0]
    finally: db.close()


def test_halt_reaches_existing_liquidation_path_without_real_orders(tmp_path):
    from unittest.mock import MagicMock
    bot,db,g=setup(tmp_path)
    try:
        balance={'cash':996000,'total_equity':996000,'holdings':[]}
        bot._sync_balance=lambda day:balance
        bot._reconcile_orders=lambda *args,**kwargs:None
        bot._maybe_ai_refresh=lambda *args:None
        bot._update_subscriptions=lambda *args:None
        bot._liquidate_all=MagicMock()
        bot._scan_entries=MagicMock()
        bot._run_cycle(bot.clock())
        bot._liquidate_all.assert_called_once_with('20250602',balance,reason='KILL_SWITCH')
        bot._scan_entries.assert_not_called()
    finally: db.close()


def test_direct_buy_cannot_bypass_capital_sizing(tmp_path):
    bot,db,g=setup(tmp_path)
    try:
        bot._ai_allows=lambda *args:True
        assert bot._place('20250602','005930','BUY',1000,10000,'ENTRY')=='SKIPPED'
        assert not bot.client.placed
        assert not db.open_orders()
    finally: db.close()


def test_explicit_policy_start_scope_preserves_old_balances_and_its_own_peak(tmp_path):
    bot,db,clock=make_bot(tmp_path,FakeClient(uptrend_bars()))
    try:
        db.record_balance(1100000,1100000,[],trade_date='20250601')
        p=policy(); p['peak_scope']='policy_start'
        bot.risk.init_day('20250602',1000000)
        g=CapitalGuard(p,db)
        assert g.observe('20250602',1000000) is None
        assert float(db.get_meta(g.PEAK))==1000000
        assert db._query('SELECT MAX(total_equity) AS peak FROM balances')[0]['peak']==1100000
        g.observe('20250602',1010000)
        restored=CapitalGuard(p,db)
        assert restored.observe('20250602',1006465)
        assert float(db.get_meta(g.PEAK))==1010000
    finally: db.close()
