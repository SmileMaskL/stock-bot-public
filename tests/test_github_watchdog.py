from datetime import datetime,timedelta,time
from zoneinfo import ZoneInfo
from github_watchdog import assess
from github_watchdog import queue_snapshot_fills
from fill_alerts import NotificationLedgerAheadError,NotificationLedgerIntegrityError


def test_integrity_failure_never_receives_checkpoint_lag_grace(monkeypatch):
    def failure(*args):
        exc=NotificationLedgerIntegrityError('synthetic')
        exc.cursor_advanced_at=NOW.isoformat()
        raise exc
    monkeypatch.setattr('fill_alerts.queue_fills',failure)
    for active in (True,False):
        assert queue_snapshot_fills('unused','unused','unused',active=active,now=NOW)==['notification_ledger_integrity_requires_review']


def test_newer_live_fill_notice_can_precede_active_checkpoint(monkeypatch):
    def ahead(*args):
        exc=NotificationLedgerAheadError('synthetic')
        exc.cursor_advanced_at=(NOW-timedelta(minutes=1)).isoformat()
        raise exc
    monkeypatch.setattr('fill_alerts.queue_fills',ahead)
    assert queue_snapshot_fills('unused','unused','unused',active=True,now=NOW)==[]
    assert queue_snapshot_fills('unused','unused','unused',active=False)==['notification_cursor_ahead_of_closed_ledger']


def test_snapshot_race_exception_does_not_hide_other_notification_failures(monkeypatch):
    def failure(*args):raise RuntimeError('synthetic')
    monkeypatch.setattr('fill_alerts.queue_fills',failure)
    assert queue_snapshot_fills('unused','unused','unused',active=True)==['private_fill_alert_queue_failed']


def test_cursor_lag_grace_is_bounded_even_if_trading_checkpoint_is_fresh(monkeypatch):
    for timestamp in (None,(NOW-timedelta(minutes=13)).isoformat(),(NOW+timedelta(seconds=1)).isoformat(),'invalid'):
        def ahead(*args):
            exc=NotificationLedgerAheadError('synthetic')
            if timestamp is not None:exc.cursor_advanced_at=timestamp
            raise exc
        monkeypatch.setattr('fill_alerts.queue_fills',ahead)
        assert queue_snapshot_fills('unused','unused','unused',active=True,now=NOW)==['notification_cursor_checkpoint_gap_requires_review']

NOW=datetime(2026,12,7,10,tzinfo=ZoneInfo('Asia/Seoul'))
ACTIVE={'owner':'github','dirty':True,'completed':[]}

def test_running_dirty_is_normal():
    assert assess(ACTIVE,NOW,NOW,NOW,'in_progress')==[]

def test_failed_session_is_not_unlocked():
    before=ACTIVE.copy()
    assert assess(ACTIVE,NOW,NOW,NOW,'completed')==['interrupted_session_requires_reconciliation']
    assert ACTIVE==before

def test_stale_checkpoint_and_frozen_child():
    issues=assess(ACTIVE,NOW,NOW-timedelta(minutes=13),NOW-timedelta(minutes=16),'in_progress')
    assert 'private_checkpoint_stale' in issues
    assert 'trading_heartbeat_stale' in issues

def test_private_errors_are_fixed_codes_only():
    assert assess(ACTIVE,NOW,NOW,NOW,'in_progress',2,1)==['private_runtime_errors_detected','uncertain_orders_require_review']

def test_missing_schedule_detected():
    assert assess({'owner':'github','dirty':False},NOW,NOW,None,None)==['morning_session_not_started']

def test_handoff_grace_and_afternoon_detection():
    state={'owner':'github','dirty':False,'completed':['2026-12-07:am']}
    assert assess(state,NOW.replace(hour=12,minute=5),NOW,None,None)==[]
    assert assess(state,NOW.replace(hour=12,minute=16),NOW,None,None)==['afternoon_session_not_started']

def test_clean_close_and_failed_audit():
    state={'owner':'github','dirty':False,'completed':['2026-12-07:pm']}
    assert assess(state,NOW.replace(hour=16,minute=11),NOW,None,None)==[]
    state.update(last_audit_date='2026-12-07',last_audit_ok=False)
    assert assess(state,NOW.replace(hour=16,minute=11),NOW,None,None)==['private_daily_audit_failed']


def test_normal_post_market_idle_does_not_raise_false_heartbeat_alert():
    end=NOW.replace(hour=15,minute=40)
    beat=NOW.replace(hour=15,minute=16)
    assert assess(ACTIVE,end,end,beat,'in_progress') == []
    assert assess(ACTIVE,end,end-timedelta(minutes=13),beat,'in_progress') == ['private_checkpoint_stale']
    assert assess(ACTIVE,end,end,beat,'in_progress',heartbeat_close=time(16)) == ['trading_heartbeat_stale']


def test_clean_runner_exit_does_not_hide_unsettled_or_uncertain_orders():
    now=NOW.replace(hour=15,minute=55)
    closed={'owner':'github','dirty':False,'completed':['2026-12-07:pm'],
            'last_audit_date':'2026-12-07','last_audit_ok':True}
    assert assess(closed,now,now,None,None,unsettled_orders=1)==['unsettled_orders_after_session']
    assert assess(closed,now,now,None,None,uncertain_orders=1,unsettled_orders=1)==['uncertain_orders_require_review']
    assert assess(closed,now,now,None,None)==[]


def test_normal_active_partial_fill_and_midday_handoff_are_not_closed_session_incidents():
    assert assess(ACTIVE,NOW,NOW,NOW,'in_progress',unsettled_orders=1)==[]
    handoff={'owner':'github','dirty':False,'completed':['2026-12-07:am']}
    now=NOW.replace(hour=12,minute=5)
    assert assess(handoff,now,now,None,None,unsettled_orders=1)==[]
