"""Synthetic protection cycles remain observable without reopening entries."""
from datetime import timedelta
from unittest.mock import MagicMock

import pytest

import main as main_mod
from test_bot import FakeClient, make_bot, uptrend_bars
from test_capital_guard import policy


def capture_bot_log(bot, monkeypatch, caplog):
    # setup_logging deliberately disables parent propagation. Capture this
    # logger directly and restore it after the test, independent of suite order.
    monkeypatch.setattr(bot.log, "handlers", [caplog.handler])
    monkeypatch.setattr(bot.log, "propagate", False)


@pytest.mark.parametrize("persistent_capital_halt", [False, True])
def test_protection_cycle_emits_throttled_heartbeat_after_liquidation(
        tmp_path, monkeypatch, caplog, persistent_capital_halt):
    client = FakeClient(uptrend_bars())
    bot, rec, clock = make_bot(
        tmp_path, client,
        capital_protection=policy() if persistent_capital_halt else {})
    capture_bot_log(bot, monkeypatch, caplog)
    day = clock().strftime("%Y%m%d")
    if persistent_capital_halt:
        rec.set_meta(bot.risk.capital.HALT, "Synthetic historical drawdown halt")
    else:
        rec.set_kill_switch(day, "Synthetic daily loss halt")
    events = []
    liquidate = bot._liquidate_all
    heartbeat = bot._heartbeat

    def observed_liquidation(*args, **kwargs):
        liquidate(*args, **kwargs)
        events.append("liquidation_check_complete")

    def observed_heartbeat(*args, **kwargs):
        assert events[-1] == "liquidation_check_complete"
        events.append("heartbeat")
        heartbeat(*args, **kwargs)

    bot._liquidate_all = observed_liquidation
    bot._heartbeat = observed_heartbeat
    bot._scan_entries = MagicMock(side_effect=AssertionError("Entries must remain blocked"))
    bot._manage_positions = MagicMock(side_effect=AssertionError("Keep the existing liquidation path"))
    mono = [10_000.0]
    monkeypatch.setattr(main_mod._time, "monotonic", lambda: mono[0])
    try:
        with caplog.at_level("INFO", logger=bot.log.name):
            assert bot.run_once(clock()) is True
            assert bot.run_once(clock()) is True
            mono[0] += bot.HEARTBEAT_SEC
            clock.t += timedelta(seconds=bot.HEARTBEAT_SEC)
            assert bot.run_once(clock()) is True
        lines = [r.getMessage() for r in caplog.records if "[상태 정상]" in r.getMessage()]
        assert len(lines) == 2
        assert all("손실 보호 중" in line and "신규 매수 차단" in line for line in lines)
        assert all("매수 탐색 중" not in line and "청산 완료" not in line for line in lines)
        assert events == ["liquidation_check_complete", "heartbeat"] * 3
        bot._scan_entries.assert_not_called()
        bot._manage_positions.assert_not_called()
        assert client.placed == []
        assert rec.get_daily_state(day)["kill_switch"]
        if persistent_capital_halt:
            assert rec.get_meta(bot.risk.capital.HALT)
    finally:
        rec.close()


@pytest.mark.parametrize("failing_step", ["risk_check", "liquidation"])
def test_failed_protection_cycle_does_not_emit_success_heartbeat(tmp_path, monkeypatch, caplog, failing_step):
    bot, rec, clock = make_bot(tmp_path, FakeClient(uptrend_bars()))
    capture_bot_log(bot, monkeypatch, caplog)
    rec.set_kill_switch(clock().strftime("%Y%m%d"), "Synthetic halt")
    failure = RuntimeError("Synthetic protection failure")
    if failing_step == "risk_check":
        bot.risk.check_daily_loss = MagicMock(side_effect=failure)
    else:
        bot._liquidate_all = MagicMock(side_effect=failure)
    bot._heartbeat = MagicMock(side_effect=AssertionError("Failed cycle cannot claim heartbeat"))
    bot._scan_entries = MagicMock(side_effect=AssertionError("Entries must remain blocked"))
    try:
        with caplog.at_level("INFO", logger=bot.log.name), pytest.raises(RuntimeError, match="Synthetic protection failure"):
            bot.run_once(clock())
        bot._heartbeat.assert_not_called()
        bot._scan_entries.assert_not_called()
        assert not [r for r in caplog.records if "[상태 정상]" in r.getMessage()]
    finally:
        rec.close()
