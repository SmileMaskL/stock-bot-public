from datetime import datetime,timedelta
from zoneinfo import ZoneInfo
from github_watchdog_loop import monitor


def test_polling_continues_without_new_schedule_events_and_stops_at_deadline():
    now=[datetime(2026,12,9,12,0,tzinfo=ZoneInfo('Asia/Seoul'))]
    calls=[]
    def sleep(seconds):now[0]+=timedelta(seconds=seconds)
    assert monitor('12:05',clock=lambda:now[0],sleep=sleep,probe=lambda:calls.append(1) or 0)==0
    assert calls==[1]


def test_failure_exits_for_github_failure_notification_without_restart():
    now=datetime(2026,12,9,10,tzinfo=ZoneInfo('Asia/Seoul'))
    sleeps=[]
    assert monitor('12:05',clock=lambda:now,sleep=sleeps.append,probe=lambda:1)==1
    assert sleeps==[]


def test_after_deadline_does_not_poll_private_state():
    now=datetime(2026,12,9,16,21,tzinfo=ZoneInfo('Asia/Seoul'))
    def forbidden():raise AssertionError('Unexpected private state access')
    assert monitor('16:20',clock=lambda:now,probe=forbidden)==0


def test_early_trading_start_waits_for_monitor_window_instead_of_exiting():
    now=[datetime(2026,12,9,8,54,tzinfo=ZoneInfo('Asia/Seoul'))]
    sleeps=[]
    def sleep(seconds):
        sleeps.append(seconds)
        now[0]+=timedelta(seconds=seconds)
    assert monitor('12:05',clock=lambda:now[0],sleep=sleep,probe=lambda:1)==1
    assert sleeps==[60]


def test_morning_and_afternoon_do_not_run_past_date_boundary():
    times=iter([datetime(2026,12,9,10,tzinfo=ZoneInfo('Asia/Seoul')),
                datetime(2026,12,10,10,tzinfo=ZoneInfo('Asia/Seoul'))])
    assert monitor('16:20',clock=lambda:next(times),probe=lambda:1)==0
