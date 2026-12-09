"""Disposable offline recovery harness; never opens a production trading ledger."""
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from session_rehearsal import apply_cumulative_fill

MARKER = 'synthetic-session-recovery-v1'


def create(path, holdings, order):
    path = Path(path)
    # Exclusive creation prevents overwriting any pre-existing ledger.
    with path.open('xb'):
        pass
    with closing(sqlite3.connect(path)) as db, db:
        db.execute('CREATE TABLE rehearsal_state (id INTEGER PRIMARY KEY CHECK(id=1), marker TEXT, holdings TEXT, order_json TEXT)')
        db.execute('INSERT INTO rehearsal_state VALUES (1,?,?,?)',
                   (MARKER,json.dumps(holdings),json.dumps(order)))


def _unique_json_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            # A last-key-wins parser could erase exposure or forget a fill.
            raise ValueError('Ambiguous synthetic recovery JSON')
        result[key] = value
    return result


def read(db):
    row = db.execute('SELECT marker,holdings,order_json FROM rehearsal_state WHERE id=1').fetchone()
    if not row or row[0] != MARKER:
        raise ValueError('Not a synthetic rehearsal ledger')
    return (json.loads(row[1], object_pairs_hook=_unique_json_object),
            json.loads(row[2], object_pairs_hook=_unique_json_object))


def snapshot(path):
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+'?mode=ro',uri=True)) as db:
        return read(db)


def apply(path, cumulative_qty, *, fault=None):
    """Atomically persist holding and cumulative fill; fault is test-only."""
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+'?mode=rw',uri=True)) as db:
        db.execute('PRAGMA synchronous=FULL')
        db.execute('BEGIN IMMEDIATE')
        try:
            held,order = read(db)
            held,order = apply_cumulative_fill(held,order,cumulative_qty)
            db.execute('UPDATE rehearsal_state SET holdings=? WHERE id=1',(json.dumps(held),))
            if fault:
                fault('after_holdings_write')
            db.execute('UPDATE rehearsal_state SET order_json=? WHERE id=1',(json.dumps(order),))
            if fault:
                fault('before_commit')
            db.commit()
            if fault:
                fault('after_commit')
            return held,order
        except BaseException:
            if db.in_transaction:
                db.rollback()
            raise
