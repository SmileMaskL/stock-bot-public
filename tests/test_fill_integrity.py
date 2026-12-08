"""Notification history integrity checks using synthetic, local ledgers only."""
import copy
import json
from pathlib import Path
import re
import sqlite3

from cryptography.fernet import Fernet
import pytest

import fill_alerts


def make_ledger(path, count=3):
    with sqlite3.connect(path) as db:
        db.executescript(
            "CREATE TABLE meta(key TEXT,value TEXT);"
            "INSERT INTO meta VALUES('account','synthetic-account');"
            "CREATE TABLE executions("
            "id INTEGER PRIMARY KEY,ts TEXT,trade_date TEXT,code TEXT,"
            "side TEXT,qty INTEGER,price REAL);"
        )
        for execution_id in range(1, count + 1):
            append_fill(db, execution_id)


def append_fill(db, execution_id):
    db.execute(
        "INSERT INTO executions VALUES(?,?,?,?,?,?,?)",
        (execution_id, f"2026-01-05T09:0{execution_id}:00+09:00",
         "20260105", "000001", "BUY" if execution_id % 2 else "SELL",
         2, 100.0 + execution_id),
    )


def cursor_at(execution_id):
    return {"account": "synthetic-account", "last_execution_id": execution_id}


def bound_cursor(path, execution_id):
    cursor = cursor_at(execution_id)
    _, maximum, binding = fill_alerts._read_fills_snapshot(path, cursor)
    assert maximum == execution_id
    cursor["ledger_integrity"] = binding
    return cursor


def test_bound_unchanged_history_and_new_fill_are_read_only(tmp_path):
    path = tmp_path / "ledger.db"
    make_ledger(path)
    cursor = bound_cursor(path, 3)
    saved_cursor = copy.deepcopy(cursor)
    before = path.read_bytes()

    assert fill_alerts.pending_fills(path, cursor) == ([], 3)
    assert path.read_bytes() == before
    assert cursor == saved_cursor
    binding = cursor["ledger_integrity"]
    assert binding["version"] == 1
    assert binding["through_execution_id"] == 3
    assert re.fullmatch(r"[0-9a-f]{64}", binding["sha256"])

    with sqlite3.connect(path) as db:
        append_fill(db, 4)
    before = path.read_bytes()
    rows, maximum, advanced = fill_alerts._read_fills_snapshot(path, cursor)
    assert [row["id"] for row in rows] == [4]
    assert maximum == advanced["through_execution_id"] == 4
    assert advanced["sha256"] != binding["sha256"]
    assert path.read_bytes() == before
    assert cursor == saved_cursor


@pytest.mark.parametrize("change", [
    "UPDATE executions SET price=1.0 WHERE id=1",
    "UPDATE executions SET qty=7 WHERE id=1",
    "UPDATE executions SET code='000002' WHERE id=1",
    "UPDATE executions SET side='SELL' WHERE id=1",
    "UPDATE executions SET ts='changed' WHERE id=1",
    "UPDATE executions SET trade_date='20260106' WHERE id=1",
    "DELETE FROM executions WHERE id=1",
])
def test_same_maximum_cannot_hide_changed_acknowledged_fill(tmp_path, change):
    path = tmp_path / "ledger.db"
    make_ledger(path)
    cursor = bound_cursor(path, 3)
    with sqlite3.connect(path) as db:
        db.execute(change)
        assert db.execute("SELECT max(id) FROM executions").fetchone()[0] == 3
    before = path.read_bytes()

    with pytest.raises(fill_alerts.NotificationLedgerIntegrityError):
        fill_alerts.pending_fills(path, cursor)
    assert path.read_bytes() == before


@pytest.mark.parametrize("binding", [
    None,
    [],
    "invalid",
    {},
    {"version": 2, "through_execution_id": 3, "sha256": "0" * 64},
    {"version": True, "through_execution_id": 3, "sha256": "0" * 64},
    {"version": 1, "through_execution_id": -1, "sha256": "0" * 64},
    {"version": 1, "through_execution_id": 4, "sha256": "0" * 64},
    {"version": 1, "through_execution_id": True, "sha256": "0" * 64},
    {"version": 1, "through_execution_id": 3.0, "sha256": "0" * 64},
    {"version": 1, "through_execution_id": 3, "sha256": "short"},
    {"version": 1, "through_execution_id": 3, "sha256": "g" * 64},
    {"version": 1, "through_execution_id": 3, "sha256": None},
    {"version": 1, "through_execution_id": 3},
])
def test_malformed_binding_is_not_treated_as_legacy(tmp_path, binding):
    path = tmp_path / "ledger.db"
    make_ledger(path)
    cursor = cursor_at(3)
    cursor["ledger_integrity"] = binding
    with pytest.raises(fill_alerts.NotificationLedgerIntegrityError):
        fill_alerts.pending_fills(path, cursor)


def test_old_writer_can_advance_cursor_while_preserving_older_binding(tmp_path):
    path = tmp_path / "ledger.db"
    make_ledger(path, count=2)
    cursor = bound_cursor(path, 2)
    with sqlite3.connect(path) as db:
        append_fill(db, 3)
        append_fill(db, 4)
    cursor["last_execution_id"] = 3
    rows, maximum = fill_alerts.pending_fills(path, cursor)
    assert [row["id"] for row in rows] == [4]
    assert maximum == 4
    assert cursor["ledger_integrity"]["through_execution_id"] == 2

    with sqlite3.connect(path) as db:
        db.execute("UPDATE executions SET price=9.0 WHERE id=1")
    with pytest.raises(fill_alerts.NotificationLedgerIntegrityError):
        fill_alerts.pending_fills(path, cursor)


def fake_private_git(monkeypatch, initial_cursor):
    calls, committed = [], {}

    def fake_git(cwd, *args):
        calls.append(args)
        if args[0] == "clone":
            folder = Path(args[-1])
            folder.mkdir()
            (folder / "cursor.json").write_text(json.dumps(initial_cursor), encoding="utf-8")
        elif "commit" in args:
            committed["cursor"] = json.loads((Path(cwd) / "cursor.json").read_text())
            committed["event"] = (Path(cwd) / "event.enc").read_bytes()
        return b""

    monkeypatch.setattr(fill_alerts, "git", fake_git)
    return calls, committed


def test_legacy_cursor_without_new_fills_is_not_reseeded(tmp_path, monkeypatch):
    path = tmp_path / "ledger.db"
    make_ledger(path)
    cursor = cursor_at(3)
    calls, committed = fake_private_git(monkeypatch, cursor)
    before = path.read_bytes()
    assert fill_alerts.queue_fills(path, Fernet.generate_key().decode(), tmp_path) == 3
    assert len(calls) == 1 and calls[0][0] == "clone"
    assert committed == {}
    assert "ledger_integrity" not in cursor
    assert path.read_bytes() == before


def test_normal_new_fill_atomically_commits_notice_and_binding(tmp_path, monkeypatch):
    path = tmp_path / "ledger.db"
    make_ledger(path)
    cursor = cursor_at(2)
    _, _, expected_binding = fill_alerts._read_fills_snapshot(path, cursor)
    calls, committed = fake_private_git(monkeypatch, cursor)
    key = Fernet.generate_key()
    before = path.read_bytes()
    assert fill_alerts.queue_fills(path, key.decode(), tmp_path) == 3
    assert committed["cursor"]["last_execution_id"] == 3
    assert committed["cursor"]["ledger_integrity"] == expected_binding
    payload = json.loads(Fernet(key).decrypt(committed["event"]))
    assert [fill["id"] for fill in payload["fills"]] == [3]
    assert payload["test"] is False
    assert sum("commit" in args for args in calls) == 1
    assert sum(args[0] == "push" for args in calls) == 1
    assert path.read_bytes() == before


def test_integrity_failure_does_not_commit_or_push(tmp_path, monkeypatch):
    path = tmp_path / "ledger.db"
    make_ledger(path)
    cursor = bound_cursor(path, 3)
    with sqlite3.connect(path) as db:
        db.execute("UPDATE executions SET price=9.0 WHERE id=1")
    calls, committed = fake_private_git(monkeypatch, cursor)
    before = path.read_bytes()
    with pytest.raises(fill_alerts.NotificationLedgerIntegrityError):
        fill_alerts.queue_fills(path, Fernet.generate_key().decode(), tmp_path)
    assert len(calls) == 1 and calls[0][0] == "clone"
    assert committed == {}
    assert path.read_bytes() == before


def test_wal_writer_cannot_split_payload_maximum_and_binding(tmp_path, monkeypatch):
    path = tmp_path / "ledger.db"
    make_ledger(path, count=2)
    original_connect = sqlite3.connect
    writer = original_connect(path)
    inserted = []
    try:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        cursor = cursor_at(1)
        expected_rows, expected_maximum, expected_binding = fill_alerts._read_fills_snapshot(path, cursor)

        class InterleavedReader(sqlite3.Connection):
            def execute(self, sql, *args, **kwargs):
                result = super().execute(sql, *args, **kwargs)
                if sql.startswith("SELECT value FROM meta") and not inserted:
                    # A different connection commits after the first SELECT
                    # starts the read snapshot, before the max-ID query.
                    append_fill(writer, 3)
                    writer.commit()
                    inserted.append(3)
                return result

        def interleaved_connect(*args, **kwargs):
            return original_connect(*args, factory=InterleavedReader, **kwargs)

        monkeypatch.setattr(fill_alerts.sqlite3, "connect", interleaved_connect)
        rows, maximum, binding = fill_alerts._read_fills_snapshot(path, cursor)
        assert inserted == [3]
        assert rows == expected_rows
        assert maximum == expected_maximum == 2
        assert binding == expected_binding

        next_cursor = cursor_at(2)
        next_cursor["ledger_integrity"] = binding
        rows, maximum, binding = fill_alerts._read_fills_snapshot(path, next_cursor)
        assert [row["id"] for row in rows] == [3]
        assert maximum == binding["through_execution_id"] == 3
        assert binding["sha256"] != expected_binding["sha256"]
    finally:
        writer.close()
