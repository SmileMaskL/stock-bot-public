"""Operator-dispatched registration of an already user-approved paper window.

This never contacts the broker, never places/cancels orders, never sets the
activation variables and never edits historical peak/halt, kill or order
records. It copies the stored protection evidence verbatim into the approval,
proves the approval would be accepted by the real loader on a throwaway copy of
the ledger, then stores the approval inside the encrypted private checkpoint.
Live mode is rejected. Only result codes reach Actions stdout.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
import tempfile
from contextlib import closing
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from zoneinfo import ZoneInfo

KST = ZoneInfo('Asia/Seoul')
ROOT = Path(__file__).resolve().parent
APPROVAL_NAME = 'paper-validation-approval.json'
CONFIRM_PHRASE = 'APPROVE-PAPER-ONLY'
OPEN_STATUSES = ('PENDING_SUBMIT', 'SUBMITTED', 'PARTIAL', 'UNCERTAIN')


class RegistrationError(RuntimeError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def parse_request(approval_id, trade_dates, confirm):
    if confirm != CONFIRM_PHRASE:
        raise RegistrationError('confirmation_phrase_missing')
    if not isinstance(approval_id, str) or re.fullmatch(r'[A-Za-z0-9_-]{1,64}', approval_id) is None:
        raise RegistrationError('approval_id_invalid')
    dates = [item.strip() for item in (trade_dates or '').split(',')]
    if len(dates) != 3 or any(re.fullmatch(r'\d{4}-\d{2}-\d{2}', d) is None for d in dates):
        raise RegistrationError('trade_dates_invalid')
    return approval_id, dates


def check_control(meta, last_date):
    if meta.get('schema') != 1 or meta.get('owner') != 'github':
        raise RegistrationError('trading_owner_not_github')
    if meta.get('dirty') is not False or meta.get('active_run') not in (None, ''):
        raise RegistrationError('active_or_unreconciled_session')
    if (os.getenv('PAPER_CONTINUE_AFTER_CONTEST') != 'true'
            and str(meta.get('enabled_until', '')) < last_date):
        raise RegistrationError('session_authorization_ends_before_window')


def ledger_evidence(db_path, approval_id, today):
    """Read-only ledger checks. Any missing or ambiguous evidence fails closed."""
    uri = Path(db_path).resolve().as_uri() + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.row_factory = sqlite3.Row

        def meta(key):
            row = db.execute('SELECT value FROM meta WHERE key=?', (key,)).fetchone()
            return None if row is None else row['value']

        account, peak, halt = meta('account'), meta('capital_peak_v1'), meta('capital_drawdown_halt_v1')
        if not isinstance(account, str) or not account or len(account) > 128:
            raise RegistrationError('account_scope_missing')
        if not isinstance(peak, str) or not isinstance(halt, str) or not halt.strip():
            raise RegistrationError('original_protection_missing')
        try:
            if not Decimal(peak).is_finite() or Decimal(peak) <= 0:
                raise InvalidOperation
        except (InvalidOperation, ValueError):
            raise RegistrationError('original_protection_missing') from None
        marks = ','.join('?' * len(OPEN_STATUSES))
        if db.execute(f'SELECT COUNT(*) FROM orders WHERE status IN ({marks})', OPEN_STATUSES).fetchone()[0]:
            raise RegistrationError('unresolved_orders')
        if db.execute('SELECT COUNT(*) FROM positions').fetchone()[0]:
            raise RegistrationError('open_positions')
        prefix = f'paper_validation:v1:{approval_id}:'
        if (db.execute('SELECT COUNT(*) FROM meta WHERE key GLOB ?', (prefix + '*',)).fetchone()[0]
                or meta(f'paper_validation_revoked:{approval_id}') is not None):
            raise RegistrationError('approval_id_already_used')
        balance = db.execute('SELECT ts, trade_date, total_equity, holdings_json FROM balances '
                             'ORDER BY id DESC LIMIT 1').fetchone()
    if balance is None:
        raise RegistrationError('balance_missing')
    try:
        stamp = datetime.fromisoformat(balance['ts'])
        stamp = (stamp if stamp.tzinfo else stamp.replace(tzinfo=KST)).astimezone(KST)
        holdings = json.loads(balance['holdings_json'])
        equity = Decimal(str(balance['total_equity']))
    except (TypeError, ValueError, InvalidOperation):
        raise RegistrationError('balance_unverified') from None
    if stamp.date() != today or balance['trade_date'] != today.strftime('%Y%m%d'):
        raise RegistrationError('balance_not_from_today')
    if not isinstance(holdings, list):
        raise RegistrationError('holdings_unverified')
    for row in holdings:
        qty = row.get('qty') if isinstance(row, dict) else None
        if isinstance(qty, bool) or not isinstance(qty, (int, float, str)):
            raise RegistrationError('holdings_unverified')
        try:
            if Decimal(str(qty)) != 0:
                raise RegistrationError('open_holdings')
        except InvalidOperation:
            raise RegistrationError('holdings_unverified') from None
    if not equity.is_finite() or equity <= 0:
        raise RegistrationError('equity_invalid')
    return {'account_scope': account, 'original_peak': peak, 'original_halt': halt,
            'initial_equity': format(equity.normalize(), 'f')}


def build_approval(approval_id, dates, evidence, *, source_commit, digest, now):
    from paper_validation import SCHEMA
    return {'schema': SCHEMA, 'approved': True, 'approval_id': approval_id, 'mode': 'virtual',
            'account_scope': evidence['account_scope'], 'source_commit': source_commit,
            'config_digest': digest, 'approved_at': now.isoformat(), 'trade_dates': list(dates),
            'initial_equity': evidence['initial_equity'], 'original_peak': evidence['original_peak'],
            'original_halt': evidence['original_halt']}


def verify_with_runtime_loader(approval, db_path, config_path, clock):
    """Run the production loader against a disposable ledger copy; never the real one."""
    from config import load_config
    from logger import TradeRecorder
    from paper_validation_runtime import configure
    from risk_manager import RiskManager
    with tempfile.TemporaryDirectory(prefix='approval-check-') as tmp:
        copy = Path(tmp) / 'trades.db'
        with closing(sqlite3.connect(Path(db_path).resolve().as_uri() + '?mode=ro', uri=True)) as src:
            with closing(sqlite3.connect(copy)) as dst:
                src.backup(dst)
        reports = Path(tmp) / 'reports'
        reports.mkdir()
        (reports / APPROVAL_NAME).write_text(json.dumps(approval, ensure_ascii=False), encoding='utf-8')
        cfg = load_config(config_path)
        if cfg.mode != 'virtual':
            raise RegistrationError('virtual_mode_required')
        cfg.raw['paths']['report_dir'] = str(reports)
        cfg.raw['risk']['paper_validation'] = {'enabled': True}
        recorder = TradeRecorder(copy, reports)
        previous = os.environ.get('PAPER_VALIDATION_APPROVAL_ID')
        os.environ['PAPER_VALIDATION_APPROVAL_ID'] = approval['approval_id']
        try:
            recorder.bind_account(approval['account_scope'])
            risk = RiskManager(cfg.risk, cfg.market, recorder, cfg.strategy)
            configure(cfg, risk, recorder, approval['account_scope'], clock)
        except RegistrationError:
            raise
        except Exception:
            raise RegistrationError('runtime_loader_rejected') from None
        finally:
            recorder.close()
            if previous is None:
                os.environ.pop('PAPER_VALIDATION_APPROVAL_ID', None)
            else:
                os.environ['PAPER_VALIDATION_APPROVAL_ID'] = previous


def register(data, meta, request, *, source_commit, config_path, clock):
    """Return the approval to store, or raise. Pure apart from the disposable check."""
    from config import load_config
    from paper_validation_runtime import config_digest
    approval_id, dates = parse_request(*request)
    if re.fullmatch(r'[0-9a-f]{40}', source_commit or '') is None:
        raise RegistrationError('source_commit_invalid')
    now = clock()
    check_control(meta, dates[-1])
    if (Path(data) / 'reports' / APPROVAL_NAME).exists():
        raise RegistrationError('approval_already_present')
    evidence = ledger_evidence(Path(data) / 'trades.db', approval_id, now.date())
    digest = config_digest(load_config(config_path).raw)
    approval = build_approval(approval_id, dates, evidence, source_commit=source_commit,
                              digest=digest, now=now)
    verify_with_runtime_loader(approval, Path(data) / 'trades.db', config_path, clock)
    return approval


def execute():
    from github_paper_runner import PUBLIC_REPO, STATE_REPO, State, git, unpack_state
    from server_runner import prepare_config
    if os.getenv('GITHUB_REPOSITORY') != PUBLIC_REPO or os.getenv('GITHUB_REF') != 'refs/heads/main':
        raise RegistrationError('unsupported_execution_context')
    if os.getenv('ACTIONS_STEP_DEBUG', '').lower() == 'true' or os.getenv('ACTIONS_RUNNER_DEBUG', '').lower() == 'true':
        raise RegistrationError('debug_logging_not_allowed')
    if os.getenv('PAPER_VALIDATION_ENABLED') == 'true':
        raise RegistrationError('activation_switch_already_on')
    key = os.environ['STATE_ENCRYPTION_KEY']
    base = Path(os.environ['RUNNER_TEMP']) / 'stockbot-approval'
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    identity = base / 'identity'
    identity.write_text(os.environ['STATE_DEPLOY_KEY'].strip() + '\n', encoding='utf-8')
    identity.chmod(0o600)
    known = base / 'known_hosts'
    known.write_text(os.environ['STATE_KNOWN_HOSTS'], encoding='utf-8')
    os.environ['GIT_SSH_COMMAND'] = (f'ssh -i "{identity}" -o IdentitiesOnly=yes -o StrictHostKeyChecking=yes '
                                     f'-o UserKnownHostsFile="{known}"')
    state_dir = base / 'state'
    git(base, 'clone', '--depth', '1', '--single-branch', '--branch', 'runtime-state',
        f'git@github.com:{STATE_REPO}.git', str(state_dir))
    state = State(state_dir)
    data = base / 'data'
    unpack_state((state_dir / 'ledger.enc').read_bytes(), data, key)
    config_path = prepare_config(ROOT / 'config.yaml', data)
    request = (os.getenv('APPROVAL_ID'), os.getenv('APPROVAL_TRADE_DATES'), os.getenv('APPROVAL_CONFIRM'))
    approval = register(data, state.meta, request, source_commit=os.getenv('GITHUB_SHA', ''),
                        config_path=config_path, clock=lambda: datetime.now(KST))
    reports = data / 'reports'
    reports.mkdir(exist_ok=True)
    target = reports / APPROVAL_NAME
    with target.open('x', encoding='utf-8') as handle:  # never overwrite
        json.dump(approval, handle, ensure_ascii=False, sort_keys=True)
    state.publish(data, key)  # fast-forward push only; a concurrent session makes this fail closed
    return approval


def main():
    try:
        approval = execute()
    except RegistrationError as error:
        print(f'BLOCKED: {error.code}. Nothing was registered.')
        return 2
    except BaseException:
        # Never echo exception bodies; they can contain private ledger or broker data.
        print('BLOCKED: private-state validation failed. Nothing was registered; review privately.')
        return 2
    print('REGISTERED: paper-only approval stored in encrypted private state.')
    print(f"approval_id={approval['approval_id']} trade_dates={','.join(approval['trade_dates'])} "
          f"source_commit={approval['source_commit']}")
    print('Activation variables were NOT changed. Historical peak/halt records were copied, not reset.')
    return 0


if __name__ == '__main__':
    sys.exit(main())
