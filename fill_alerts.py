"""Queue encrypted fill notices on a separate private branch; never send orders."""
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
from contextlib import closing
from cryptography.fernet import Fernet
from github_paper_runner import git, STATE_REPO


class NotificationLedgerAheadError(RuntimeError):
    """Notification cursor is newer than this ledger; never rewind it."""

def pending_fills(db_path, cursor):
    with closing(sqlite3.connect(Path(db_path).resolve().as_uri()+'?mode=ro',uri=True)) as db:
        db.row_factory=sqlite3.Row
        row=db.execute("SELECT value FROM meta WHERE key='account'").fetchone()
        if not row or cursor.get('account')!=row[0]:
            raise RuntimeError('Notification account must be explicitly initialized')
        maximum=db.execute('SELECT coalesce(max(id),0) FROM executions').fetchone()[0]
        if maximum<cursor['last_execution_id']:
            raise NotificationLedgerAheadError('Notification ledger reset requires review')
        rows=[dict(r) for r in db.execute('SELECT id,ts,trade_date,code,side,qty,price FROM executions WHERE id>? ORDER BY id',
                                          (cursor['last_execution_id'],))]
        return rows,maximum

def queue_fills(db_path, key, temp_root):
    # Clone only when called (runner polls locally and calls on a new execution).
    with tempfile.TemporaryDirectory(prefix='private-fill-',dir=temp_root) as tmp:
        folder=Path(tmp)/'alerts'
        git(Path(tmp),'clone','--depth','1','--single-branch','--branch','paper-alerts',
            f'git@github.com:{STATE_REPO}.git',str(folder))
        cursor=json.loads((folder/'cursor.json').read_text())
        try:
            rows,maximum=pending_fills(db_path,cursor)
        except NotificationLedgerAheadError as exc:
            # Bound checkpoint-lag grace to the cursor-changing commit, not to
            # a freshly published (potentially regressed) trading checkpoint.
            exc.cursor_advanced_at=git(folder,'log','-1','--format=%cI','--','cursor.json').decode().strip()
            raise
        if not rows: return maximum
        event_id=hashlib.sha256((cursor['account']+':'+','.join(str(r['id']) for r in rows)).encode()).hexdigest()
        payload={'schema':1,'event_id':event_id,'test':False,'fills':rows}
        (folder/'event.enc').write_bytes(Fernet(key.encode()).encrypt(json.dumps(payload,ensure_ascii=False).encode()))
        cursor['last_execution_id']=maximum
        (folder/'cursor.json').write_text(json.dumps(cursor),encoding='utf-8')
        git(folder,'add','cursor.json','event.enc')
        git(folder,'-c','user.name=Paper fill notifier','-c','user.email=paper-notifier@users.noreply.github.com',
            'commit','-m','Encrypted paper fill notification')
        # Fast-forward push prevents duplicate competing cursor advancement.
        # A conflict is retried on the next local poll, never with --force.
        git(folder,'push','origin','HEAD:paper-alerts')
        return maximum

def execution_max(db_path):
    with closing(sqlite3.connect(Path(db_path).resolve().as_uri()+'?mode=ro',uri=True)) as db:
        return db.execute('SELECT coalesce(max(id),0) FROM executions').fetchone()[0]
