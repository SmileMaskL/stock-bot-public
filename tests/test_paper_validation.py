"""Offline synthetic evidence for a default-disabled, explicitly approved window."""
from copy import deepcopy
from datetime import datetime, timedelta
import json
import sqlite3

import pytest

from config import KST
from logger import TradeRecorder
from paper_validation import PaperValidationWindow, PaperValidationError, PaperValidationStorageError


class Clock:
    def __init__(self):
        self.now = datetime(2026, 12, 10, 10, tzinfo=KST)

    def __call__(self):
        return self.now

    def day(self, day):
        self.now = datetime.fromisoformat(day+'T10:00:00+09:00')


@pytest.fixture
def setup(tmp_path):
    db = TradeRecorder(tmp_path/'synthetic.sqlite', tmp_path/'reports')
    db.bind_account('synthetic-account')
    db.set_meta('capital_peak_v1', '10100000')
    db.set_meta('capital_drawdown_halt_v1', 'synthetic historical halt')
    clock = Clock()
    approval = dict(schema=1, approved=True, approval_id='synthetic-window', mode='virtual',
        account_scope='synthetic-account', source_commit='a'*40, config_digest='b'*64,
        approved_at='2026-12-09T16:00:00+09:00',
        trade_dates=['2026-12-10','2026-12-11','2026-12-14'], initial_equity=10_000_000,
        original_peak='10100000', original_halt='synthetic historical halt')
    def build(*, policy=None, enabled=True, **kwargs):
        args = dict(mode='virtual',account_scope='synthetic-account',source_commit='a'*40,
                    config_digest='b'*64,clock=clock,is_trading_day=lambda d:d.weekday()<5,enabled=enabled)
        args.update(kwargs)
        return PaperValidationWindow(deepcopy(approval if policy is None else policy),db,**args)
    yield db, clock, approval, build
    db.close()


def activate(setup):
    db, clock, approval, build = setup
    window = build()
    day = clock().strftime('%Y%m%d')
    db.set_kill_switch(day, approval['original_halt'])
    assert window.observe(day,10_000_000,[],reconciled=True,now=clock())['eligible']
    return window


def order(db,clock,*,side='BUY',qty=4,price=10000,code='SYNTH',status='PENDING_SUBMIT'):
    return db.record_order(code=code,side=side,qty=qty,price=price,order_type='LIMIT',
        trade_date=clock().strftime('%Y%m%d'),reason='synthetic',status=status)


def quote(clock,**updates):
    result = dict(code='SYNTH',bid=9990,ask=10000,observed_at=clock().isoformat())
    result.update(updates)
    return result


def reserve(window,db,clock,*,identifier=None,qty=4,price=10000,book=None):
    identifier = order(db,clock,qty=qty,price=price) if identifier is None else identifier
    assert window.reserve(identifier,'SYNTH',qty,price,clock().strftime('%Y%m%d'),
                          quote(clock) if book is None else book,clock()) is True
    return identifier


def fill(db,clock,identifier,*,side='BUY',qty=4,price=10000,pnl=None):
    db.update_order(identifier,status='FILLED',filled_qty=qty,avg_fill_price=price)
    db.record_execution(order_id=identifier,odno='SYNTHETIC',code='SYNTH',side=side,
                        qty=qty,price=price,pnl=pnl,trade_date=clock().strftime('%Y%m%d'))


def legacy(db):
    return {key: db.get_meta(key) for key in ('account','capital_peak_v1','capital_drawdown_halt_v1')}


def journal(db,window):
    return [tuple(row) for row in db._query('SELECT key,value FROM meta WHERE key GLOB ? ORDER BY key',
                                            (window.prefix+'*',))]


def test_disabled_is_noop_even_with_no_approval(setup):
    db,clock,approval,build=setup
    before=db._conn.total_changes
    window=build(enabled=False,policy={})
    assert not window.is_eligible('20261210')
    assert not window.protection_allows('20261210')
    assert not window.overrides_original_halt('20261210')
    assert window.observe('bad',float('nan'),None,reconciled=False,now=None)['enabled'] is False
    assert window.budget()==0
    with pytest.raises(PaperValidationError,match='window_disabled'):
        reserve(window,db,clock,identifier=999)
    assert db._conn.total_changes==before


@pytest.mark.parametrize('field,value',[
    ('schema',True),('schema',2),('approved',False),('approved',1),('mode','real'),
    ('approval_id','../unsafe'),('account_scope','other-account'),('source_commit','c'*40),
    ('source_commit','a'*39),('config_digest','c'*64),('config_digest','b'*63),
    ('initial_equity',True),('initial_equity',float('nan')),('initial_equity',-1),
    ('original_peak','0'),('original_halt',''),('approved_at','2026-12-09T10:00:00'),
    ('approved_at','2026-12-11T10:00:00+09:00'),('trade_dates',None),
    ('trade_dates',['2026-12-10','2026-12-10','2026-12-14']),
    ('trade_dates',['2026-12-10','2026-12-12','2026-12-14']),
    ('trade_dates',['2026-12-10','2026-12-14','2026-12-15']),
    ('trade_dates',['2026-12-10','2027-12-10','2028-12-11'])])
def test_invalid_approval_never_creates_window(setup,field,value):
    db,clock,approval,build=setup
    original=legacy(db)
    approval[field]=value
    with pytest.raises(PaperValidationError):build(policy=approval)
    assert not db._query("SELECT key FROM meta WHERE key LIKE 'paper_validation:%'")
    assert legacy(db)==original


@pytest.mark.parametrize('updates',[{'mode':'real'},{'enabled':1},{'account_scope':'wrong'},
                                  {'source_commit':'b'*40},{'config_digest':'c'*64}])
def test_runtime_identity_or_enable_cannot_masquerade_as_approval(setup,updates):
    with pytest.raises(PaperValidationError):setup[3](**updates)


def test_unknown_manifest_field_and_reused_id_changed_manifest_fail(setup):
    db,clock,approval,build=setup
    invalid=deepcopy(approval);invalid['override_halt']=True
    with pytest.raises(PaperValidationError):build(policy=invalid)
    window=build();before=journal(db,window)
    changed=deepcopy(approval);changed['initial_equity']-=1
    with pytest.raises(PaperValidationError,match='approval_manifest_changed'):build(policy=changed)
    assert journal(db,window)==before
    assert journal(db,build())==before


@pytest.mark.parametrize('field,value', [('initial_equity',20_000_000),
    ('trade_dates',['2026-12-10','2026-12-11','2026-12-15']), ('original_halt','other')])
def test_in_memory_approval_mutation_cannot_increase_budget_or_extend_dates(setup,field,value):
    db,clock,approval,build=setup
    window=activate(setup);before=journal(db,window);saved=legacy(db)
    window.approval[field]=value
    with pytest.raises(PaperValidationStorageError,match='approval_in_memory_changed'):
        window.protection_allows('20261210')
    with pytest.raises(PaperValidationStorageError):window.budget()
    assert journal(db,window)==before
    assert legacy(db)==saved


def test_constructor_copies_callers_mutable_approval(setup):
    db,clock,approval,build=setup
    window=PaperValidationWindow(approval,db,mode='virtual',account_scope='synthetic-account',
        source_commit='a'*40,config_digest='b'*64,clock=clock,
        is_trading_day=lambda d:d.weekday()<5,enabled=True)
    approval['trade_dates'].append('2026-12-15')
    approval['initial_equity']=20_000_000
    assert window.observe('20261210',10_000_000,[],reconciled=True,now=clock())['eligible']
    assert len(window.approval['trade_dates'])==3


def test_calendar_holidays_define_consecutive_dates(setup):
    db,clock,approval,build=setup
    approval['trade_dates']=['2026-12-10','2026-12-14','2026-12-15']
    window=build(policy=approval,is_trading_day=lambda d:d.weekday()<5 and d.isoformat()!='2026-12-11')
    assert window.snapshot()['active'] is False


@pytest.mark.parametrize('case',['held','pending','uncertain','unreconciled','stale','future','naive','amount','deposit'])
def test_unverified_activation_cannot_create_eligible_window(setup,case):
    db,clock,approval,build=setup
    window=build();original=legacy(db);held=[];reconciled=True;when=clock();equity=10_000_000
    if case=='held':held=[dict(code='SYNTH',qty=1,current_price=10000,avg_price=10000)]
    if case in ('pending','uncertain'):order(db,clock,status='UNCERTAIN' if case=='uncertain' else 'PENDING_SUBMIT')
    if case=='unreconciled':reconciled=False
    if case=='stale':when-=timedelta(seconds=61)
    if case=='future':when+=timedelta(seconds=1)
    if case=='naive':when=when.replace(tzinfo=None)
    if case=='amount':equity-=1
    if case=='deposit':equity+=10000
    result=window.observe('20261210',equity,held,reconciled=reconciled,now=when)
    assert result['halted'] and not result['eligible']
    assert not build().protection_allows('20261210')
    assert legacy(db)==original


def test_default_caps_count_rejected_intents_and_restart_without_reset(setup):
    db,clock,approval,build=setup
    window=activate(setup);original=legacy(db)
    for day in approval['trade_dates']:
        clock.day(day)
        window=build()
        assert window.observe(clock().strftime('%Y%m%d'),10_000_000,[],reconciled=True,now=clock())['eligible']
        identifier=reserve(window,db,clock)
        before=journal(db,window)
        reserve(build(),db,clock,identifier=identifier)
        assert journal(db,window)==before  # retry retains a single durable intent
        db.update_order(identifier,status='REJECTED')
        assert not build().entry_allowed(clock().strftime('%Y%m%d'))[0]
        assert build().protection_allows(clock().strftime('%Y%m%d'))
    assert build().snapshot()['reservations']==3
    clock.day('2026-12-15')
    assert window.observe('20261215',10_000_000,[],reconciled=True,now=clock())['halted']
    clock.day('2026-12-10')
    assert not build().protection_allows('20261210')
    assert legacy(db)==original


def test_rejected_before_reservation_consumes_daily_intent(setup):
    db,clock,approval,build=setup
    window=activate(setup)
    order(db,clock,status='REJECTED')
    assert window.entry_allowed('20261210')==(False,'daily_intent_limit')
    assert window.protection_allows('20261210')


def test_normal_pending_and_fill_manage_without_authorizing_additional_buy(setup):
    db,clock,approval,build=setup
    window=activate(setup);identifier=reserve(window,db,clock)
    assert window.protection_allows('20261210')
    assert window.overrides_original_halt('20261210',approval['original_halt'])
    assert not window.is_eligible('20261210')
    assert window.entry_allowed('20261210',exclude_order_id=identifier)[0]
    fill(db,clock,identifier)
    held=[dict(code='SYNTH',qty=4,current_price=10000,avg_price=10000)]
    result=window.observe('20261210',9_999_800,held,reconciled=True,now=clock())
    assert not result['halted'] and not result['eligible']
    assert window.protection_allows('20261210')
    assert not window.entry_allowed('20261210')[0]
    sell=order(db,clock,side='SELL')
    fill(db,clock,sell,side='SELL',price=10000,pnl=0)
    assert not window.observe('20261210',9_999_600,[],reconciled=True,now=clock())['halted']
    assert window.protection_allows('20261210')


@pytest.mark.parametrize('marker',['', 'false', '0', 'revoked'])
def test_revocation_presence_is_permanent_even_after_marker_removed(setup,marker):
    db,clock,approval,build=setup
    window=activate(setup);saved=legacy(db)
    key='paper_validation_revoked:'+approval['approval_id']
    db.set_meta(key,marker)
    assert not window.protection_allows('20261210')
    assert window.snapshot()['halt_reason']=='approval_revoked'
    db._exec('DELETE FROM meta WHERE key=?',(key,))
    assert build().observe('20261210',10_000_000,[],reconciled=True,now=clock())['halted']
    assert legacy(db)==saved


def test_revoked_before_activation_does_not_activate_or_raise_storage_error(setup):
    db,clock,approval,build=setup
    db.set_meta('paper_validation_revoked:'+approval['approval_id'],'')
    window=build()
    result=window.observe('20261210',10_000_000,[],reconciled=True,now=clock())
    assert result['halted'] and not result['active']


@pytest.mark.parametrize('outer',[False,True])
def test_late_reservation_revocation_remains_fatal_even_if_operator_removes_marker(setup,outer):
    db,clock,approval,build=setup
    window=activate(setup);identifier=order(db,clock)
    assert window.entry_allowed('20261210',exclude_order_id=identifier)[0]
    before=journal(db,window)
    key='paper_validation_revoked:'+approval['approval_id']
    db.set_meta(key,'revoked after eligibility check')
    with pytest.raises(PaperValidationStorageError,match='late_revocation_requires_reconciliation'):
        if outer:
            with db.transaction():reserve(window,db,clock,identifier=identifier)
        else:
            reserve(window,db,clock,identifier=identifier)
    assert journal(db,window)==before
    db._exec('DELETE FROM meta WHERE key=?',(key,))
    with pytest.raises(PaperValidationStorageError,match='window_storage_unavailable'):
        window.protection_allows('20261210')
    with pytest.raises(PaperValidationStorageError):reserve(window,db,clock,identifier=identifier)
    assert dict(db._query('SELECT * FROM orders WHERE id=?',(identifier,))[0])['status']=='PENDING_SUBMIT'


def test_arbitrary_daily_halt_is_never_overridden(setup):
    db,clock,approval,build=setup
    window=activate(setup)
    db.set_kill_switch('20261210','manual stop')
    assert not window.protection_allows('20261210')
    assert not window.overrides_original_halt('20261210','manual stop')
    assert not window.overrides_original_halt('20261210',approval['original_halt'])
    assert db.get_daily_state('20261210')['kill_reason']=='manual stop'


@pytest.mark.parametrize('field,value',[('capital_peak_v1','9000000'),('capital_drawdown_halt_v1',''),('account','other')])
def test_original_protection_identity_change_blocks_without_repair(setup,field,value):
    db,clock,approval,build=setup
    window=activate(setup);db.set_meta(field,value)
    with pytest.raises(PaperValidationError,match='original_protection_changed'):
        window.protection_allows('20261210')
    assert db.get_meta(field)==value


@pytest.mark.parametrize('case',['bid_zero','ask_nan','crossed','wide','tick','age','future','naive','wrong_code'])
def test_quote_evidence_blocks_reservation_before_intent_journal(setup,case):
    db,clock,approval,build=setup
    window=activate(setup);identifier=order(db,clock);book=quote(clock)
    if case=='bid_zero':book['bid']=0
    if case=='ask_nan':book['ask']=float('nan')
    if case=='crossed':book.update(bid=10010,ask=10000)
    if case=='wide':book['bid']=9900
    if case=='tick':book['bid']=9991
    if case=='age':book['observed_at']=(clock()-timedelta(seconds=5.000001)).isoformat()
    if case=='future':book['observed_at']=(clock()+timedelta(seconds=.001)).isoformat()
    if case=='naive':book['observed_at']=clock().replace(tzinfo=None).isoformat()
    if case=='wrong_code':book['code']='OTHER'
    before=journal(db,window)
    with pytest.raises(PaperValidationError):reserve(window,db,clock,identifier=identifier,book=book)
    assert journal(db,window)==before


def test_fee_buffer_and_remaining_loss_headroom_reduce_position_budget(setup):
    db,clock,approval,build=setup
    window=activate(setup)
    assert window.budget()==50000
    with pytest.raises(PaperValidationError,match='exposure_budget_exceeded'):
        reserve(window,db,clock,qty=5)  # 50,000 gross + cost buffer is over cap
    db.update_order(1,status='REJECTED')
    clock.day('2026-12-11')
    result=window.observe('20261211',9_993_100,[],reconciled=True,now=clock())
    assert not result['halted']
    assert result['budget']==pytest.approx(100/.035)
    with pytest.raises(PaperValidationError,match='exposure_budget_exceeded'):
        reserve(window,db,clock,qty=1)


@pytest.mark.parametrize('loss',[7000,7001,100000])
def test_loss_trigger_persists_no_refill_on_restart_or_next_day(setup,loss):
    db,clock,approval,build=setup
    window=activate(setup);original=legacy(db)
    assert window.observe('20261210',10_000_000-loss,[],reconciled=True,now=clock())['halted']
    clock.day('2026-12-11')
    assert build().observe('20261211',10_000_000,[],reconciled=True,now=clock())['halted']
    assert build().budget()==0
    assert legacy(db)==original


@pytest.mark.parametrize('case',['external_buy','external_sell','wrong_identity','excess_sell','fake_pnl','deposit','held_quantity'])
def test_external_activity_cannot_refill_or_borrow_approved_symbol(setup,case):
    db,clock,approval,build=setup
    window=activate(setup);identifier=reserve(window,db,clock);fill(db,clock,identifier)
    held=[dict(code='SYNTH',qty=4,current_price=10000,avg_price=10000)]
    equity=10_000_000
    if case=='external_buy':
        external=order(db,clock,qty=1)
        fill(db,clock,external,qty=1);held[0]['qty']=5
    if case in ('external_sell','excess_sell','fake_pnl'):
        sell=order(db,clock,side='SELL',qty=5 if case=='excess_sell' else 4)
        fill(db,clock,sell,side='SELL',qty=5 if case=='excess_sell' else 4,
             pnl=1000 if case=='fake_pnl' else 0)
        held=[]
        if case=='external_sell':db._exec('UPDATE executions SET order_id=NULL WHERE side=?',('SELL',))
    if case=='wrong_identity':db._exec("UPDATE executions SET trade_date='20261211'")
    if case=='deposit':equity+=1
    if case=='held_quantity':held[0]['qty']=3
    result=window.observe('20261210',equity,held,reconciled=True,now=clock())
    assert result['halted'] and not result['eligible']


def test_proven_gross_gain_is_upper_bound_not_fee_verified_profit(setup):
    db,clock,approval,build=setup
    window=activate(setup);identifier=reserve(window,db,clock);fill(db,clock,identifier)
    held=[dict(code='SYNTH',qty=4,current_price=10500,avg_price=10000)]
    assert not window.observe('20261210',10_001_800,held,reconciled=True,now=clock())['halted']
    assert window.snapshot()['window_peak']==10_001_800
    sell=order(db,clock,side='SELL',price=10500)
    fill(db,clock,sell,side='SELL',price=10500,pnl=2000)
    assert not window.observe('20261210',10_001_600,[],reconciled=True,now=clock())['halted']
    # Falling 0.07% from the new peak triggers even above the original-window stop.
    assert window.observe('20261210',9_994_798,[],reconciled=True,now=clock())['halted']


def test_outer_transaction_rollback_leaves_no_cached_reservation(setup):
    db,clock,approval,build=setup
    window=activate(setup);identifier=order(db,clock);before=journal(db,window)
    with pytest.raises(RuntimeError,match='synthetic rollback'):
        with db.transaction():
            reserve(window,db,clock,identifier=identifier)
            assert db._conn.in_transaction
            raise RuntimeError('synthetic rollback')
    assert journal(db,window)==before
    assert build().snapshot()['reservations']==0
    reserve(window,db,clock,identifier=identifier)
    assert build().snapshot()['reservations']==1


@pytest.mark.parametrize('case',['delete','tail','all_events','head','manifest','corrupt','duplicate_key',
                                 'unknown_key','reserved_identity','reserved_order_missing'])
def test_journal_or_reserved_identity_damage_fails_closed_without_repair(setup,case):
    db,clock,approval,build=setup
    window=activate(setup);identifier=reserve(window,db,clock)
    if case=='delete':db._exec('DELETE FROM meta WHERE key=?',(window.prefix+'event:00000001',))
    if case=='tail':db._exec('DELETE FROM meta WHERE key=?',(window.prefix+'event:00000003',))
    if case=='all_events':db._exec('DELETE FROM meta WHERE key GLOB ?',(window.prefix+'event:*',))
    if case=='head':db._exec('DELETE FROM meta WHERE key=?',(window.prefix+'head',))
    if case=='manifest':db._exec('DELETE FROM meta WHERE key=?',(window.prefix+'manifest',))
    if case=='corrupt':db.set_meta(window.prefix+'event:00000002','{}')
    if case=='duplicate_key':db.set_meta(window.prefix+'event:00000002','{"seq":2,"seq":2}')
    if case=='unknown_key':db.set_meta(window.prefix+'unexpected','value')
    if case=='reserved_identity':db._exec('UPDATE orders SET qty=qty+1 WHERE id=?',(identifier,))
    if case=='reserved_order_missing':db._exec('DELETE FROM orders WHERE id=?',(identifier,))
    before=journal(db,window)
    with pytest.raises(PaperValidationStorageError):window.protection_allows('20261210')
    assert journal(db,window)==before


def test_partial_fills_and_partial_exit_reconcile_without_adding_intents(setup):
    db,clock,approval,build=setup
    window=activate(setup);identifier=reserve(window,db,clock)
    db.update_order(identifier,status='PARTIAL',filled_qty=2,avg_fill_price=10000)
    db.record_execution(order_id=identifier,odno='SYNTHETIC',code='SYNTH',side='BUY',qty=2,
                        price=10000,trade_date='20261210')
    held=[dict(code='SYNTH',qty=2,current_price=10000,avg_price=10000)]
    assert not window.observe('20261210',9_999_900,held,reconciled=True,now=clock())['halted']
    assert window.protection_allows('20261210')
    db.update_order(identifier,status='FILLED',filled_qty=4)
    db.record_execution(order_id=identifier,odno='SYNTHETIC',code='SYNTH',side='BUY',qty=2,
                        price=10000,trade_date='20261210')
    sell=order(db,clock,side='SELL',qty=2,price=10010)
    fill(db,clock,sell,side='SELL',qty=2,price=10010,pnl=20)
    assert not build().observe('20261210',9_999_800,held,reconciled=True,now=clock())['halted']
    assert build().snapshot()['reservations']==1


def test_filled_order_without_execution_evidence_is_not_a_flat_success(setup):
    db,clock,approval,build=setup
    window=activate(setup);identifier=reserve(window,db,clock)
    db.update_order(identifier,status='FILLED',filled_qty=4,avg_fill_price=10000)
    result=window.observe('20261210',10_000_000,[],reconciled=True,now=clock())
    assert result['halt_reason']=='execution_quantity_unverified'


def test_old_caller_clock_cannot_override_a_crossday_or_stale_window(setup):
    db,clock,approval,build=setup
    window=activate(setup);old=clock()
    clock.now+=timedelta(seconds=6)
    assert not window.protection_allows('20261210',now=old)
    clock.day('2026-12-11')
    assert not window.protection_allows('20261210',now=old)


def test_five_second_quote_and_sixty_second_balance_boundaries(setup):
    db,clock,approval,build=setup
    window=activate(setup)
    clock.now+=timedelta(seconds=60)
    assert window.protection_allows('20261210')
    book=quote(clock,observed_at=(clock()-timedelta(seconds=5)).isoformat())
    reserve(window,db,clock,book=book)
    clock.now+=timedelta(microseconds=1)
    assert not window.protection_allows('20261210')


@pytest.mark.parametrize('operation',['read','write'])
def test_storage_failure_is_sticky_fatal_without_claiming_safe_handoff(setup,monkeypatch,operation):
    db,clock,approval,build=setup
    window=activate(setup);identifier=order(db,clock)
    method='_query' if operation=='read' else '_exec'
    original=getattr(db,method)
    def fail(*args,**kwargs):raise sqlite3.OperationalError('synthetic disk failure')
    monkeypatch.setattr(db,method,fail)
    with pytest.raises(PaperValidationStorageError):reserve(window,db,clock,identifier=identifier)
    monkeypatch.setattr(db,method,original)
    with pytest.raises(PaperValidationStorageError,match='window_storage_unavailable'):
        window.protection_allows('20261210')
    assert build().snapshot()['reservations']==0


def test_stale_balance_and_unknown_order_status_fail_closed(setup):
    db,clock,approval,build=setup
    window=activate(setup)
    clock.now+=timedelta(seconds=61)
    assert not window.protection_allows('20261210')
    window.observe('20261210',10_000_000,[],reconciled=True,now=clock())
    order(db,clock,status='UNRECOGNIZED')
    result=window.observe('20261210',10_000_000,[],reconciled=True,now=clock())
    assert result['halted'] and result['halt_reason']=='order_state_unverified'
