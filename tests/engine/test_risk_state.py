from datetime import datetime, timedelta, timezone

import pytest

from engine.risk.state import RiskState


def utc_days_ago(n: int) -> str:
    return (datetime.now(timezone.utc).date() - timedelta(days=n)).isoformat()


def test_records_realized_pnl_daily_and_cumulatively():
    state = RiskState(persist=False)
    state.record_realized_pnl(0.5)
    state.record_realized_pnl(-0.2)
    assert state.realized_today == pytest.approx(0.3)
    assert state.data.cumulative_realized == pytest.approx(0.3)


def test_daily_resets_but_cumulative_does_not():
    state = RiskState(persist=False)
    state.record_realized_pnl(0.5)
    state.data.pnl_date = utc_days_ago(1)

    assert state.realized_today == pytest.approx(0.0)
    assert state.data.cumulative_realized == pytest.approx(0.5)


def test_equity_peak_tracks_high_water_mark():
    state = RiskState(persist=False)
    state.record_realized_pnl(1.0)
    assert state.update_equity(0.0) == pytest.approx(0.0)  # peak set to 1.0
    assert state.data.peak_equity == pytest.approx(1.0)

    drawdown = state.update_equity(-0.4)  # equity 0.6 vs peak 1.0
    assert drawdown == pytest.approx(0.4)
    assert state.data.peak_equity == pytest.approx(1.0)  # peak does not fall back


def test_new_high_raises_the_peak_and_clears_drawdown():
    state = RiskState(persist=False)
    state.record_realized_pnl(1.0)
    state.update_equity(0.0)
    assert state.update_equity(2.0) == pytest.approx(0.0)
    assert state.data.peak_equity == pytest.approx(3.0)


def test_halt_is_idempotent_and_keeps_the_first_reason():
    state = RiskState(persist=False)
    state.halt("first reason")
    state.halt("second reason")
    assert state.is_halted
    assert state.data.halt_reason == "first reason"


def test_clear_halt_reports_whether_anything_was_cleared():
    state = RiskState(persist=False)
    assert state.clear_halt() is False  # nothing set
    state.halt("drawdown")
    assert state.clear_halt() is True
    assert not state.is_halted


def test_state_persists_across_instances(tmp_path):
    path = str(tmp_path / "risk_state.json")
    first = RiskState(path)
    first.record_realized_pnl(-0.75)
    first.update_equity(0.0)
    first.halt("max drawdown exceeded")

    second = RiskState(path)
    assert second.is_halted
    assert second.data.halt_reason == "max drawdown exceeded"
    assert second.data.cumulative_realized == pytest.approx(-0.75)


def test_halt_survives_restart_until_explicitly_cleared(tmp_path):
    """A breaker that forgets it tripped on restart is not a breaker - and a
    crash-restart loop is exactly when it matters most."""
    path = str(tmp_path / "risk_state.json")
    RiskState(path).halt("drawdown")

    assert RiskState(path).is_halted
    assert RiskState(path).is_halted  # still halted after another restart

    RiskState(path).clear_halt()
    assert not RiskState(path).is_halted


def test_corrupted_state_file_starts_fresh_instead_of_crashing(tmp_path):
    path = tmp_path / "risk_state.json"
    path.write_text("{not valid json")
    state = RiskState(str(path))
    assert not state.is_halted
    assert state.data.cumulative_realized == 0.0


def test_persist_disabled_writes_nothing(tmp_path):
    path = tmp_path / "risk_state.json"
    state = RiskState(str(path), persist=False)
    state.record_realized_pnl(1.0)
    state.halt("test")
    assert not path.exists()
