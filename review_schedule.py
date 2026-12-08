"""Observation review scheduling, never an authorization to trade live."""
from datetime import date, timedelta


def review_schedule(report, *, as_of=None):
    today = date.fromisoformat(as_of or report['as_of'])
    initial = date.fromisoformat(report['earliest_observation_review_date'])
    reasons = list(report.get('unverified_gates') or [])
    if 'unverified_gates' not in report:
        reasons.append('Verification evidence missing')
    remaining = max(0, report.get('initial_sample_target', 100) - report.get('completed_strategy_round_trips', 0))
    if remaining:
        reasons.append(f'Completed round-trip sample shortfall: {remaining}')
    # A fixed cadence anchored to the original date avoids sliding the review
    # date forward on every daily check. Missed reviews catch up deterministically.
    count = ((today-initial).days // 14 + 1) if reasons and today >= initial else 0
    next_date = initial + timedelta(days=14*count)
    return {
        'automatic_extension_enabled': True,
        'extension_interval_days': 14,
        'extension_count': count,
        'extension_days': count*14,
        'next_review_date': next_date.isoformat(),
        'remaining_days_to_next_review': max(0, (next_date-today).days),
        'extension_status': 'extended' if count else ('awaiting_initial_review' if today < initial else 'manual_review_required'),
        'extension_reasons': reasons,
        'live_authorized': False,
        'confirmed_live_start_date': None,
    }
