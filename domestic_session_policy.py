"""Mode-specific session planning for a future live runner. Never sends orders.

The current paper runner deliberately does not consume these live windows.
Calendar/venue/product permissions must be supplied from independently verified
broker data at live cutover; a time window alone never authorizes execution.
"""
from dataclasses import asdict, dataclass
from datetime import datetime, time
import argparse
import json

from market_sessions import KST


@dataclass(frozen=True)
class Session:
    name: str
    venue: str
    quote_market: str
    start: str
    end: str
    entry_end: str
    flatten_at: str
    order_type: str = 'LIMIT'

    def contains(self, now: datetime) -> bool:
        return time.fromisoformat(self.start) <= now.time() < time.fromisoformat(self.end)


# End-exclusive, continuous-trading windows only. Auction and session gaps
# remain excluded. A position must be reconciled before entering another session.
PAPER = (
    Session('paper_regular', 'KRX', 'J', '09:00', '15:20', '15:00', '15:15'),
)
LIVE = (
    Session('nxt_pre', 'NXT', 'NX', '08:00', '08:50', '08:40', '08:45'),
    Session('krx_regular', 'KRX', 'J', '09:00', '15:20', '15:00', '15:15'),
    Session('nxt_regular', 'NXT', 'NX', '09:00:30', '15:20', '15:00', '15:15'),
    Session('nxt_after', 'NXT', 'NX', '15:40', '20:00', '19:40', '19:50'),
    Session('krx_after', 'KRX', 'J', '16:00', '20:00', '19:40', '19:50'),
)


def _valid_capability_collection(values, allowed: set[str]) -> bool:
    # A string performs substring matching; a mapping only tests its keys even
    # when their values are False. Neither is evidence of verified capabilities.
    return isinstance(values, (tuple, list)) and all(
        isinstance(value, str) and value in allowed for value in values
    )


def session_plan(mode: str, now: datetime, *, trading_day: bool | None = None,
                 verified_sessions: tuple[str, ...] = (),
                 eligible_venues: tuple[str, ...] = ()) -> dict:
    """Preview only; no secrets/API/DB access and no order permission emitted.

    `verified_sessions` and `eligible_venues` are caller evidence, not inferred
    from the mode or from the clock. Do not interpret candidates as authorization.
    Special-day schedules must be reviewed separately before use.
    """
    if mode not in ('virtual', 'real'):
        raise ValueError('mode must be virtual or real')
    if now.tzinfo is None:
        raise ValueError('Timezone-aware datetime required')
    local = now.astimezone(KST)
    sessions = PAPER if mode == 'virtual' else LIVE
    sessions_valid = _valid_capability_collection(
        verified_sessions, {session.name for session in PAPER + LIVE})
    venues_valid = _valid_capability_collection(eligible_venues, {'KRX', 'NXT'})
    candidates = []
    for session in sessions:
        if not session.contains(local):
            continue
        reasons = []
        if local.weekday() >= 5 or trading_day is not True:
            reasons.append('trading_day_not_verified')
        if not sessions_valid:
            reasons.append('broker_session_evidence_invalid')
        if not venues_valid:
            reasons.append('instrument_venue_evidence_invalid')
        if not sessions_valid or session.name not in verified_sessions:
            reasons.append('broker_session_not_verified')
        if not venues_valid or session.venue not in eligible_venues:
            reasons.append('instrument_venue_not_verified')
        phase = ('flatten' if local.time() >= time.fromisoformat(session.flatten_at)
                 else 'manage_only' if local.time() >= time.fromisoformat(session.entry_end)
                 else 'entry_window')
        if mode == 'virtual' and local.time() < time(9, 5):
            phase = 'manage_only'
        candidates.append({**asdict(session), 'phase': phase,
                           'blocking_reasons': reasons,
                           'time_and_capability_checks_passed': not reasons})
    return {
        'mode': mode, 'as_of_kst': local.isoformat(), 'preview_only': True,
        'order_submission_enabled': False,
        'sessions': [asdict(s) for s in sessions], 'current_candidates': candidates,
        'routing': 'Choose one verified venue per order; never submit to all candidates',
        'session_transition': 'Reconcile fills and cancel remaining orders on their original venue before new orders',
        'unfilled_exit': 'Keep exposure recorded, stop new entries and alert; never mark an unfilled exit as flat',
        'live_integration_status': 'Not enabled: live execution, reconciliation and hosting acceptance remain required',
    }


def main():
    parser = argparse.ArgumentParser(description='Domestic session preview; no orders or credentials')
    parser.add_argument('--mode', choices=('virtual', 'real'), default='virtual')
    parser.add_argument('--at', help='ISO timestamp with timezone; default current KST')
    args = parser.parse_args()
    stamp = datetime.fromisoformat(args.at) if args.at else datetime.now(KST)
    print(json.dumps(session_plan(args.mode, stamp), ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
