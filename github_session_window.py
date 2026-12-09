"""Pure GitHub paper-session window checks; no state access or orders."""
from datetime import date, datetime, time
import re
from zoneinfo import ZoneInfo

KST = ZoneInfo('Asia/Seoul')


class SessionWindowError(RuntimeError):
    """Missing or invalid morning-to-afternoon date evidence."""


def session_window_open(segment: str, now: datetime, *, session_date: str | None = None) -> bool:
    """Keep delayed jobs on their original KST day and within their segment.

    An AM job may finish by skipping its expired window, so its same-day PM
    dependency can still run. PM requires the date emitted by that AM job;
    a queued dependency must never adopt the next day's date implicitly.
    This check is not ownership, calendar, account or live authorization.
    """
    if segment not in ('am', 'pm'):
        raise SessionWindowError('Unsupported paper session segment')
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise SessionWindowError('Timezone-aware session clock required')
    local = now.astimezone(KST)
    if session_date is None:
        if segment == 'pm':
            raise SessionWindowError('Afternoon session requires the morning session date')
    else:
        if not isinstance(session_date, str) or not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', session_date):
            raise SessionWindowError('Invalid paper session date')
        try:
            expected_day = date.fromisoformat(session_date)
        except ValueError:
            raise SessionWindowError('Invalid paper session date') from None
        if expected_day != local.date():
            raise SessionWindowError('Paper session date does not match the current KST day')
    clock = local.time()
    # An overnight-delayed AM job must not consume the bounded runner timeout
    # while waiting hours for the open, then leave a dirty lock before trading.
    return time(8, 30) <= clock < time(12) if segment == 'am' else time(12) <= clock < time(15, 50)
