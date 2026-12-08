"""Read-only, repeatable contest performance audit. No broker calls or orders."""
import argparse
import json
import sqlite3
from contextlib import closing
from datetime import date
from pathlib import Path
from trade_insights import build_round_trips
from readiness import readiness
from strategy_review import review
from order_cost_audit import reconcile


def audit(db_path, end_date='2026-12-20', cost_pct=0.23, cost_evidence=None):
    date.fromisoformat(end_date)
    if not 0 <= cost_pct <= 10:
        raise ValueError('Invalid estimated cost percentage')
    with closing(sqlite3.connect(Path(db_path).resolve().as_uri() + '?mode=ro', uri=True)) as db:
        db.row_factory = sqlite3.Row
        rows = [dict(r) for r in db.execute('SELECT * FROM executions ORDER BY ts,id')]
        daily = [dict(r) for r in db.execute('SELECT * FROM daily_reports ORDER BY trade_date')]
        has_balances = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='balances'").fetchone()
        balances = [dict(r) for r in db.execute('SELECT ts,trade_date,total_equity FROM balances ORDER BY id')] if has_balances else []
        has_meta=db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='meta'").fetchone()
        policy_row=db.execute("SELECT value FROM meta WHERE key='capital_policy_v1'").fetchone() if has_meta else None
        capital_policy=json.loads(policy_row[0]) if policy_row else None
        account_row=db.execute("SELECT value FROM meta WHERE key='account'").fetchone() if has_meta else None
        account_scope=account_row[0] if account_row else None
        costs=[json.loads(r[0]) for r in db.execute("SELECT value FROM meta WHERE key LIKE 'broker_costs:%'")] if has_meta else []
        selections=[json.loads(r[0]) for r in db.execute("SELECT value FROM meta WHERE key LIKE 'news_selection:%'")] if has_meta else []
    gross = build_round_trips(rows, 0)
    net = build_round_trips(rows, cost_pct)
    kinds = sorted({t.kind for t in net})
    observation=readiness(rows, daily, cost_pct=cost_pct, balances=balances)
    observation['active_capital_policy']=capital_policy
    observation['order_cost_reconciliation']=reconcile(rows,cost_evidence,account_scope=account_scope,daily_observations=costs)
    return {
        'contest_end_date_user_reported': end_date,
        'rank_user_reported': None,
        'rank_metric_and_participant_count': 'unknown',
        'estimated_round_trip_cost_pct_of_sale_value': cost_pct,
        'completed_strategy_trades_excludes_test_and_external': len(net),
        'gross_pnl': round(sum(t.pnl for t in gross), 2),
        'estimated_net_pnl': round(sum(t.pnl for t in net), 2),
        'estimated_net_winners': sum(t.pnl > 0 for t in net),
        'by_entry_kind': {k: {'trades': sum(t.kind == k for t in net),
                            'estimated_net_pnl': round(sum(t.pnl for t in net if t.kind == k), 2)} for k in kinds},
        'daily_account_reports': daily,
        'live_readiness_observation': observation,
        'strategy_comparison': review(rows, cost_pct),
        'broker_cost_observations': costs,
        'news_selection_observations': selections,
        'limitations': ['Estimated costs are not broker settlement amounts.',
                       'Small sample; historical filter comparisons do not establish future returns.',
                       'Daily reports may omit the active session; this is not a live balance query.',
                       'No account reset, order or database update is performed.'],
    }


if __name__ == '__main__':
    ap = argparse.ArgumentParser()
    ap.add_argument('--db', default=str(Path(__file__).with_name('trades.db')))
    ap.add_argument('--end-date', default='2026-12-20')
    ap.add_argument('--cost-pct', type=float, default=0.23)
    ap.add_argument('--output')
    ap.add_argument('--cost-evidence', help='Private normalized JSON; matching does not authenticate source')
    args = ap.parse_args()
    evidence=json.loads(Path(args.cost_evidence).read_text(encoding='utf-8')) if args.cost_evidence else None
    result = json.dumps(audit(args.db, args.end_date, args.cost_pct, evidence), ensure_ascii=False, indent=2)
    if args.output:
        Path(args.output).write_text(result, encoding='utf-8')
    else:
        print(result)
