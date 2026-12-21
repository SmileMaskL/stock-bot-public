"""A separate, fixed-schema private alert queue. Never touches trading state."""
import json
import os
from pathlib import Path
import re
import tempfile

from github_paper_runner import PUBLIC_REPO, STATE_REPO, git

BRANCH = 'monitor-notices'
GROUPS = {
    'session': {'paper_workflow_failed_or_interrupted','interrupted_session_requires_reconciliation',
                'morning_session_not_started','afternoon_session_not_started','daily_session_not_completed',
                'host_ownership_review','trading_heartbeat_stale'},
    'storage': {'private_checkpoint_stale','private_ledger_integrity_failed','private_retention_failed',
                'private_checkpoint_unavailable','private_daily_audit_failed'},
    'order': {'uncertain_orders_require_review','private_order_rejection','private_submission_unconfirmed',
              'private_order_integrity_failed','private_unresolved_prior_order','unsettled_orders_after_session'},
    'execution': {'private_execution_identity_failed','private_execution_totals_failed',
                  'private_execution_status_stale','private_reconciliation_error'},
    'delivery': {'private_fill_alert_queue_failed','notification_cursor_ahead_of_closed_ledger',
                 'notification_cursor_checkpoint_gap_requires_review','notification_ledger_integrity_requires_review'},
    'runtime': {'private_runtime_errors_detected','monitoring_could_not_verify_private_state'},
}


def ssh_identity(base):
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    identity = base/'identity'
    identity.write_text(os.environ['STATE_DEPLOY_KEY'].strip()+'\n', encoding='utf-8')
    identity.chmod(0o600)
    known = base/'known_hosts'
    known.write_text(os.environ['STATE_KNOWN_HOSTS'], encoding='utf-8')
    os.environ['GIT_SSH_COMMAND'] = (f'ssh -i "{identity}" -o IdentitiesOnly=yes '
        f'-o BatchMode=yes -o ConnectTimeout=10 -o StrictHostKeyChecking=yes -o UserKnownHostsFile="{known}"')


def enqueue(issues):
    # Never publish test or development events from a fork or a local command.
    if (os.getenv('GITHUB_ACTIONS') != 'true' or os.getenv('GITHUB_REPOSITORY') != PUBLIC_REPO
            or os.getenv('GITHUB_REF') != 'refs/heads/main'
            or os.getenv('GITHUB_WORKFLOW') not in ('Paper trading health alerts','Independent paper health watch')
            or os.getenv('VERIFY_ONLY') == 'true'):
        return False
    rid, attempt = os.environ['GITHUB_RUN_ID'], os.environ['GITHUB_RUN_ATTEMPT']
    if not all(re.fullmatch('[1-9][0-9]{0,18}', v) for v in (rid, attempt)):
        return False
    categories = [name for name, codes in GROUPS.items() if codes.intersection(issues)]
    # Keep const categories private, with no order IDs, ledger values, logs or exception messages.
    payload = {'version': 1, 'run': int(rid), 'attempt': int(attempt),
               'categories': categories or ['runtime']}
    with tempfile.TemporaryDirectory(dir=os.environ['RUNNER_TEMP']) as temp:
        base = Path(temp)
        previous = os.environ.get('GIT_SSH_COMMAND')
        try:
            ssh_identity(base)
            dest = base/'notice'
            git(base, 'clone','--depth','1','--single-branch','--branch',BRANCH,
                f'git@github.com:{STATE_REPO}.git',str(dest))
            f = dest/'incident.json'
            if f.is_symlink():
                raise ValueError('unsafe notice file')
            encoded = json.dumps(payload, sort_keys=True)
            if f.exists() and f.read_text(encoding='utf-8') == encoded:
                return True
            f.write_text(encoded, encoding='utf-8')
            git(dest, 'add','--','incident.json')
            git(dest, '-c','user.name=Paper health notifier','-c',
                'user.email=paper-health@users.noreply.github.com','commit','-m','Private health notification')
            git(dest, 'push','origin','HEAD:refs/heads/'+BRANCH)
            return True
        finally:
            if previous is None:
                os.environ.pop('GIT_SSH_COMMAND', None)
            else:
                os.environ['GIT_SSH_COMMAND'] = previous


def alarm(issues):
    safe = [code for code in issues if any(code in codes for codes in GROUPS.values())]
    safe = safe or ['monitoring_could_not_verify_private_state']
    print('HEALTH_ALERT: '+','.join(safe), flush=True)
    try:
        enqueue(safe)
    except Exception:
        print('HEALTH_ALERT: private_notice_not_confirmed', flush=True)
    # Preserve the independent GitHub Actions failure notification.
    return 1
