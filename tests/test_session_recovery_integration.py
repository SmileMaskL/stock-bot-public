"""Synthetic restart observations must not authorize session entry or exits."""
from datetime import datetime
import json
import sqlite3

import pytest

from market_sessions import KST
from rehearsal_recovery import apply, create, snapshot
from session_rehearsal import evaluate


def evaluate_restored(holdings, *, hour=19, minute=51, reconciled=True,
                      previous_session="nxt_after", pending=None):
    now = datetime(2026, 12, 8, hour, minute, tzinfo=KST)
    return evaluate(
        now, session_name="nxt_after", venue="NXT", trading_day=True,
        verified_sessions=("nxt_after",), eligible_venues=("NXT",),
        quote_code="SYNTH", quote_at=now, bid=100, ask=101,
        holdings=holdings, pending=[] if pending is None else pending,
        reconciled=reconciled, previous_session=previous_session,
    )


@pytest.mark.parametrize("quantity", [True, False, -1, 1.5, "3", None])
@pytest.mark.parametrize("hour,minute", [(16, 1), (19, 51)])
def test_malformed_restart_exposure_blocks_both_entry_and_exit(tmp_path, quantity, hour, minute):
    path = tmp_path / "synthetic.db"
    create(path, {"SYNTH": quantity},
           dict(code="SYNTH", side="SELL", qty=3, filled_qty=0))
    holdings, _ = snapshot(path)
    before = path.read_bytes()

    result = evaluate_restored(holdings, hour=hour, minute=minute)
    assert result["blockers"] == ["restored_holdings_invalid"]
    assert result["actions"] == []
    assert result["retained_holdings"] == holdings
    assert result["order_submission_enabled"] is False
    assert result["rehearsal_only"] is True
    with pytest.raises(ValueError, match="Invalid persisted holdings"):
        apply(path, 1)
    assert path.read_bytes() == before


@pytest.mark.parametrize("proof", ["false", "true", "reconciled", 1, 0, None, [], {}])
def test_only_explicit_reconciliation_success_can_allow_entry(proof):
    result = evaluate_restored({"SYNTH": 0}, hour=16, minute=1,
                               previous_session="krx_regular", reconciled=proof)
    assert "broker_reconciliation_required" in result["blockers"]
    assert result["actions"] == []
    assert result["order_submission_enabled"] is False


@pytest.mark.parametrize("holdings", [None, [], {"": 3}, {" SYNTH": 3}, {"SYNTH ": 3}])
def test_unknown_or_ambiguous_restored_positions_are_not_treated_as_flat(holdings):
    result = evaluate_restored(holdings, hour=16, minute=1)
    assert result["blockers"] == ["restored_holdings_invalid"]
    assert result["actions"] == []
    assert result["order_submission_enabled"] is False
    if not isinstance(holdings, dict):
        assert result["retained_holdings"] is None


@pytest.mark.parametrize("code", ["", " SYNTH", "SYNTH ", None, False])
def test_recovered_fill_cannot_create_an_unidentified_position(tmp_path, code):
    path = tmp_path / "synthetic.db"
    create(path, {}, dict(code=code, side="BUY", qty=3, filled_qty=0))
    before = path.read_bytes()
    with pytest.raises(ValueError, match="Invalid persisted order identity"):
        apply(path, 1)
    assert path.read_bytes() == before


def test_partial_restart_then_verified_flat_transition_preserves_replay_semantics(tmp_path):
    path = tmp_path / "synthetic.db"
    create(path, {"SYNTH": 3},
           dict(code="SYNTH", side="SELL", qty=3, filled_qty=0))
    apply(path, 1)
    holdings, order = snapshot(path)
    assert holdings == {"SYNTH": 2} and order["filled_qty"] == 1

    pending = [{"order_id": "synthetic-original", "venue": "KRX"}]
    blocked = evaluate_restored(
        holdings, hour=16, minute=1, previous_session="krx_regular",
        reconciled=False, pending=pending,
    )
    assert blocked["retained_holdings"] == {"SYNTH": 2}
    assert blocked["actions"] == [
        {"kind": "cancel_intent", "order_id": "synthetic-original", "venue": "KRX"}
    ]
    assert "broker_reconciliation_required" in blocked["blockers"]
    assert "pending_orders_require_reconciliation" in blocked["blockers"]

    # Replaying a partial fill is not a cancel acknowledgement or a flat account.
    assert apply(path, 1) == (holdings, order)
    carried = evaluate_restored(holdings, hour=16, minute=1,
                                previous_session="krx_regular")
    assert "carry_exposure_requires_review" in carried["blockers"]
    assert carried["actions"] == []

    holdings, order = apply(path, 3)
    assert apply(path, 3) == (holdings, order)
    completed = evaluate_restored(holdings, hour=16, minute=1,
                                  previous_session="krx_regular")
    assert completed["blockers"] == []
    assert completed["actions"] == [{"kind": "entry_evaluation_only", "venue": "NXT"}]
    assert completed["order_submission_enabled"] is False


def test_missing_partial_fill_checkpoint_cannot_fabricate_flat_session_handoff(tmp_path):
    path = tmp_path/'synthetic.db'
    create(path, {'SYNTH': 2}, dict(code='SYNTH', side='SELL', qty=2, filled_qty=0))
    held, order = apply(path, 1)
    assert held == {'SYNTH': 1}
    del order['filled_qty']
    with sqlite3.connect(path) as db:
        db.execute('UPDATE rehearsal_state SET order_json=? WHERE id=1', (json.dumps(order),))
    before = path.read_bytes()

    # A repeat of cumulative=1 must not remove the final held share and then
    # report that the account is flat enough to enter another session.
    with pytest.raises(ValueError, match='Invalid persisted quantity'):
        apply(path, 1)
    assert path.read_bytes() == before
    restored, _ = snapshot(path)
    result = evaluate_restored(restored, hour=16, minute=1, previous_session='krx_regular')
    assert result['retained_holdings'] == {'SYNTH': 1}
    assert 'carry_exposure_requires_review' in result['blockers']
    assert result['actions'] == []
    assert result['order_submission_enabled'] is False
    assert result['rehearsal_only'] is True
