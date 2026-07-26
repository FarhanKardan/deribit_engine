"""
Reconciliation: does the local book match what the exchange says we hold?

The comparison is a pure function, so most of this exercises it directly.
The last section covers the engine wiring - in particular that PAPER bots
never reconcile, since they have no exchange positions and would otherwise
halt themselves the moment they opened anything.
"""

import asyncio
from datetime import datetime, timezone

import pytest

from engine.execution_gateway import ExecutionError, ExecutionMode
from engine.monitoring import AlertManager
from engine.monitoring.alerts import CollectingSink
from engine.portfolio import Position, PositionLeg
from engine.reconciliation import (
    Discrepancy,
    ExchangePosition,
    exchange_exposure,
    local_exposure,
    reconcile,
)
from engine.trading_engine import EngineConfig, TradingEngine


def make_position(position_id="p1", legs=None):
    return Position(
        position_id=position_id,
        strategy_type="SHORT_PUT",
        currency="BTC",
        expiry_yyyymmdd="20991231",
        legs=legs or [],
        opened_at=datetime.now(timezone.utc).isoformat(),
    )


def leg(contract_name, side, volume=1.0, strike=60000.0):
    return PositionLeg(
        leg_type="PUT",
        side=side,
        strike=strike,
        contract_name=contract_name,
        entry_price=0.02,
        volume=volume,
    )


def api_row(instrument_name, size):
    return {"instrument_name": instrument_name, "size": size, "kind": "option"}


# ---- exposure ----------------------------------------------------------


def test_local_exposure_signs_buys_positive_and_sells_negative():
    position = make_position(legs=[leg("BTC-A-P", "BUY", 2.0), leg("BTC-B-P", "SELL", 3.0)])
    assert local_exposure([position]) == {"BTC-A-P": 2.0, "BTC-B-P": -3.0}


def test_local_exposure_nets_the_same_instrument_across_positions():
    """The exchange reports one net size per instrument, so the local side has
    to be netted the same way or every overlapping position looks like a
    mismatch."""
    a = make_position("p1", [leg("BTC-A-P", "SELL", 2.0)])
    b = make_position("p2", [leg("BTC-A-P", "SELL", 1.0)])
    assert local_exposure([a, b]) == {"BTC-A-P": -3.0}


def test_local_exposure_drops_legs_that_net_to_flat():
    """A long and a short of the same contract is no exposure at all, and the
    exchange will not report it - so neither should we."""
    a = make_position("p1", [leg("BTC-A-P", "BUY", 1.0)])
    b = make_position("p2", [leg("BTC-A-P", "SELL", 1.0)])
    assert local_exposure([a, b]) == {}


def test_exchange_exposure_accepts_raw_api_rows():
    assert exchange_exposure([api_row("BTC-A-P", -3.0)]) == {"BTC-A-P": -3.0}


def test_exchange_exposure_accepts_typed_positions():
    assert exchange_exposure([ExchangePosition("BTC-A-P", -3.0)]) == {"BTC-A-P": -3.0}


def test_exchange_exposure_ignores_zero_size_rows():
    """Deribit keeps returning closed positions with size 0 for a while."""
    assert exchange_exposure([api_row("BTC-A-P", 0.0)]) == {}


def test_exchange_position_treats_missing_size_as_zero():
    assert ExchangePosition.from_api({"instrument_name": "BTC-A-P"}).size == 0.0


def test_signed_size_is_used_as_is_when_direction_agrees():
    row = {"instrument_name": "BTC-A-P", "size": -2.0, "direction": "sell"}
    assert ExchangePosition.from_api(row).size == -2.0


def test_direction_wins_when_it_contradicts_the_sign_of_size():
    """Deribit sends signed sizes for options today. If that ever changed, an
    unsigned size would make every short read as long - and reconciliation
    would confirm a wrong book instead of catching it. `direction` is
    unambiguous, so it decides."""
    row = {"instrument_name": "BTC-A-P", "size": 2.0, "direction": "sell"}
    assert ExchangePosition.from_api(row).size == -2.0


def test_a_long_reported_with_a_negative_size_is_corrected_too():
    row = {"instrument_name": "BTC-A-P", "size": -2.0, "direction": "buy"}
    assert ExchangePosition.from_api(row).size == 2.0


def test_missing_direction_leaves_the_signed_size_alone():
    row = {"instrument_name": "BTC-A-P", "size": -2.0}
    assert ExchangePosition.from_api(row).size == -2.0


# ---- reconcile ---------------------------------------------------------


def test_matching_book_is_clean():
    position = make_position(legs=[leg("BTC-A-P", "SELL", 2.0)])
    report = reconcile([position], [api_row("BTC-A-P", -2.0)])
    assert report.is_clean
    assert report.findings == []
    assert report.local_instruments == 1
    assert report.exchange_instruments == 1


def test_two_empty_books_are_clean():
    assert reconcile([], []).is_clean


def test_orphan_when_the_exchange_holds_something_we_do_not_know_about():
    report = reconcile([], [api_row("BTC-A-P", -2.0)])
    assert not report.is_clean
    (finding,) = report.findings
    assert finding.kind == Discrepancy.ORPHAN
    assert finding.instrument_name == "BTC-A-P"
    assert finding.local_size == 0.0
    assert finding.exchange_size == -2.0


def test_missing_when_we_expect_a_position_the_exchange_does_not_have():
    position = make_position(legs=[leg("BTC-A-P", "SELL", 2.0)])
    report = reconcile([position], [])
    (finding,) = report.findings
    assert finding.kind == Discrepancy.MISSING
    assert finding.local_size == -2.0
    assert finding.exchange_size == 0.0


def test_size_mismatch_when_both_hold_it_but_disagree():
    """The partial-fill case: we recorded the order, only part of it filled."""
    position = make_position(legs=[leg("BTC-A-P", "SELL", 5.0)])
    report = reconcile([position], [api_row("BTC-A-P", -2.0)])
    (finding,) = report.findings
    assert finding.kind == Discrepancy.SIZE_MISMATCH
    assert finding.local_size == -5.0
    assert finding.exchange_size == -2.0


def test_opposite_sign_at_the_same_size_is_a_mismatch_not_a_match():
    """Long 2 and short 2 are not the same book. Comparing magnitudes rather
    than signed sizes would call this clean and miss a fully inverted
    position."""
    position = make_position(legs=[leg("BTC-A-P", "BUY", 2.0)])
    report = reconcile([position], [api_row("BTC-A-P", -2.0)])
    (finding,) = report.findings
    assert finding.kind == Discrepancy.SIZE_MISMATCH


def test_float_noise_below_tolerance_does_not_trip_a_finding():
    """0.1 + 0.2 != 0.3 in binary floating point. That must not halt trading."""
    position = make_position(legs=[leg("BTC-A-P", "SELL", 0.1), leg("BTC-A-P", "SELL", 0.2)])
    report = reconcile([position], [api_row("BTC-A-P", -0.3)])
    assert report.is_clean


def test_findings_cover_every_instrument_in_either_book():
    position = make_position(legs=[leg("BTC-MISSING-P", "SELL", 1.0)])
    report = reconcile([position], [api_row("BTC-ORPHAN-P", -1.0)])
    assert {f.kind for f in report.findings} == {Discrepancy.MISSING, Discrepancy.ORPHAN}


def test_report_serialises_for_the_dashboard():
    report = reconcile([], [api_row("BTC-A-P", -2.0)])
    payload = report.as_dict()
    assert payload["is_clean"] is False
    assert payload["findings"][0]["kind"] == Discrepancy.ORPHAN
    assert "BTC-A-P" in payload["findings"][0]["detail"]
    assert payload["checked_at"]


def test_clean_summary_names_the_number_checked():
    position = make_position(legs=[leg("BTC-A-P", "SELL", 2.0)])
    assert "1 instrument" in reconcile([position], [api_row("BTC-A-P", -2.0)]).summary()


# ---- engine wiring -----------------------------------------------------


class StubExecutor:
    def __init__(self, rows=None, error=None):
        self.rows = rows or []
        self.error = error
        self.calls = []

    def get_positions(self, currency="BTC"):
        self.calls.append(currency)
        if self.error:
            raise self.error
        return self.rows


def make_engine(tmp_path, mode=ExecutionMode.PAPER, executor=None, **kwargs):
    config = EngineConfig(
        currency="BTC",
        strategy_types=(),
        execution_mode=mode,
        confirm_live=mode is ExecutionMode.LIVE,
        state_path=str(tmp_path / "positions.json"),
        risk_state_path=str(tmp_path / "risk.json"),
        **kwargs,
    )
    engine = TradingEngine(config, executor=executor, alerts=AlertManager([CollectingSink()]))
    return engine


def alert_codes(engine):
    return engine.alerts.sinks[0].codes()


def test_paper_mode_never_reconciles(tmp_path):
    """A paper bot has local positions and no exchange positions by
    construction. Reconciling it would report every position as MISSING and
    halt the bot on its first trade."""
    executor = StubExecutor([])
    engine = make_engine(tmp_path, mode=ExecutionMode.PAPER, executor=executor)
    engine.store._positions["p1"] = make_position(legs=[leg("BTC-A-P", "SELL", 1.0)])

    assert asyncio.run(engine.reconcile_positions()) is None
    assert engine.last_reconciliation is None
    assert not engine.risk.is_halted
    # A usable executor is deliberately supplied: the skip has to come from
    # the mode check, not from there being nothing to ask.
    assert executor.calls == []


def test_live_mode_is_structurally_impossible_without_an_executor(tmp_path):
    """Reconciliation needs an executor to ask the exchange. It never has to
    handle the executor-less LIVE case because the gateway refuses to be
    built that way in the first place."""
    with pytest.raises(ExecutionError):
        make_engine(tmp_path, mode=ExecutionMode.LIVE, executor=None)


def test_live_clean_book_records_the_report_and_keeps_trading(tmp_path):
    executor = StubExecutor([api_row("BTC-A-P", -1.0)])
    engine = make_engine(tmp_path, mode=ExecutionMode.LIVE, executor=executor)
    engine.store._positions["p1"] = make_position(legs=[leg("BTC-A-P", "SELL", 1.0)])

    report = asyncio.run(engine.reconcile_positions())

    assert report.is_clean
    assert engine.last_reconciliation is report
    assert not engine.risk.is_halted
    assert executor.calls == ["BTC"]


def test_an_orphan_position_halts_the_engine(tmp_path):
    """Unknown exposure on the exchange is the worst case - no risk limit can
    see it, so the engine must stop opening anything new until a human has
    looked."""
    executor = StubExecutor([api_row("BTC-ORPHAN-P", -3.0)])
    engine = make_engine(tmp_path, mode=ExecutionMode.LIVE, executor=executor)

    report = asyncio.run(engine.reconcile_positions())

    assert not report.is_clean
    assert engine.risk.is_halted
    assert "reconciliation" in engine.risk.state.data.halt_reason


def test_a_mismatch_raises_a_critical_alert(tmp_path):
    executor = StubExecutor([api_row("BTC-ORPHAN-P", -3.0)])
    engine = make_engine(tmp_path, mode=ExecutionMode.LIVE, executor=executor)

    asyncio.run(engine.reconcile_positions())

    assert "reconcile.mismatch" in alert_codes(engine)


def test_halting_can_be_turned_off(tmp_path):
    """Some operators would rather be told than stopped. The finding is still
    reported either way."""
    executor = StubExecutor([api_row("BTC-ORPHAN-P", -3.0)])
    engine = make_engine(
        tmp_path,
        mode=ExecutionMode.LIVE,
        executor=executor,
        halt_on_reconcile_mismatch=False,
    )

    report = asyncio.run(engine.reconcile_positions())

    assert not report.is_clean
    assert not engine.risk.is_halted


def test_a_failed_position_fetch_does_not_halt_the_engine(tmp_path):
    """A transient REST failure means we could not check, not that the book is
    wrong. Halting on it would take a healthy engine down every time Deribit
    hiccuped."""
    executor = StubExecutor(error=RuntimeError("connection reset"))
    engine = make_engine(tmp_path, mode=ExecutionMode.LIVE, executor=executor)

    assert asyncio.run(engine.reconcile_positions()) is None
    assert not engine.risk.is_halted
    assert "reconcile.unavailable" in alert_codes(engine)


def test_periodic_check_respects_the_interval(tmp_path):
    executor = StubExecutor([])
    engine = make_engine(
        tmp_path, mode=ExecutionMode.LIVE, executor=executor, reconcile_interval_sec=300.0
    )

    asyncio.run(engine._maybe_reconcile())  # first call: due immediately
    asyncio.run(engine._maybe_reconcile())  # second: inside the interval, skipped

    assert len(executor.calls) == 1


def test_periodic_check_can_be_disabled(tmp_path):
    executor = StubExecutor([])
    engine = make_engine(
        tmp_path, mode=ExecutionMode.LIVE, executor=executor, reconcile_interval_sec=0
    )

    asyncio.run(engine._maybe_reconcile())

    assert executor.calls == []
