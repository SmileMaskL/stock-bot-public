"""Evidence progress, not a live-trading authorization or probability of success."""
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo
from trade_insights import build_round_trips
from review_schedule import review_schedule
from equity_risk import equity_risk
from readiness_blockers import assessment_requirements

COHORT_START = '2026-12-08'


def readiness(executions, daily_reports, *, as_of=None, cohort_start=COHORT_START, cost_pct=0.23, balances=None):
    today = date.fromisoformat(as_of) if as_of else datetime.now(ZoneInfo('Asia/Seoul')).date()
    start = date.fromisoformat(cohort_start)
    cutoff = start.strftime('%Y%m%d')
    end = today.strftime('%Y%m%d')
    trips = [t for t in build_round_trips(executions, cost_pct)
             if cutoff <= t.open_date <= t.close_date <= end]
    days = len({r['trade_date'] for r in daily_reports if cutoff <= r['trade_date'] <= end})
    elapsed = max(0, (today-start).days)
    result = {
        'as_of': today.isoformat(), 'cohort_start': cohort_start,
        'cohort_description': 'Free cloud strategy with official-news guard; prior AI-assisted trades excluded',
        'live_authorized': False, 'confirmed_live_start_date': None,
        'calendar_observation_days': elapsed,
        'initial_observation_target_days': [56, 84],
        'remaining_calendar_days_to_initial_review': max(0, (start+timedelta(days=56)-today).days),
        'earliest_observation_review_date': (start+timedelta(days=56)).isoformat(),
        'extended_observation_review_date': (start+timedelta(days=84)).isoformat(),
        'days_with_account_reports': days,
        'completed_strategy_round_trips': len(trips),
        'initial_sample_target': 100,
        'sample_target_progress_pct': min(100.0, len(trips)),
        'remaining_trades_to_initial_review': max(0, 100-len(trips)),
        'estimated_net_pnl': round(sum(t.pnl for t in trips), 2),
        'unverified_gates': [
            'Broker-by-order reconciliation and observed cloud buy/sell/partial-fill evidence',
            'Out-of-sample net profitability including actual fees, tax and slippage',
            'Drawdown across market regimes against an explicit user loss tolerance',
            'Recovery, duplicate prevention and real-broker operational differences',
            'Reliable live hosting and explicit live-trading authorization',
            'Extended-hours live runner integration: broker session/order codes, venue eligibility, quote routing, limit exits and session-transition reconciliation',
        ],
        'limitations': [
            'Targets are observation milestones, not financial safety standards or pass conditions.',
            'Sample percentage is not overall live-readiness percentage.',
            'Reports and executions are ledger evidence, not independently verified broker evidence.',
            'A material strategy change requires cohort review; do not silently mix versions.',
            'No live start date can be inferred from elapsed time or database size alone.',
            'Regular-session paper samples do not validate pre-market or after-market live performance.',
        ],
    }
    result['equity_risk'] = equity_risk(balances or [], start_date=cohort_start, as_of=today.isoformat())
    result['assessment'] = assessment_requirements()
    result.update(review_schedule(result))
    return result
