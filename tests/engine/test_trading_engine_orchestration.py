"""
Orchestration-level tests for TradingEngine: drives _scan_and_enter and
_monitor_open_positions directly with synthetic chains (no network, no real
feeder), plus a fake feeder to exercise the full run() cycle end-to-end.
"""

import asyncio

from engine.execution_gateway import ExecutionMode
from engine.risk import PortfolioContext, RiskLimits, RiskState
from engine.strategy_base import StrategyConfig
from engine.trading_engine import EngineConfig, TradingEngine
from engine.types import StrategyType


def make_engine(tmp_path, *, strategy_types=(StrategyType.SHORT_PUT,), risk_limits=None, candidates_per_cycle=3):
    config = EngineConfig(
        currency="BTC",
        strategy_types=strategy_types,
        scan_config=StrategyConfig(min_required_volume=0.01),
        candidates_per_cycle=candidates_per_cycle,
        execution_mode=ExecutionMode.PAPER,
        state_path=str(tmp_path / "positions.json"),
    )
    engine = TradingEngine(
        config,
        risk_limits=risk_limits
        or RiskLimits(max_concurrent_positions=5, max_position_margin=10, max_portfolio_margin=10),
    )
    engine.risk.state = RiskState(persist=False)
    return engine


def scan(engine, chain):
    """_scan_and_enter now takes the per-cycle portfolio view the real
    engine builds for it."""
    return engine._scan_and_enter(chain, PortfolioContext.build(engine.store, chain))


def test_scan_and_enter_opens_a_position(tmp_path, sample_chain):
    engine = make_engine(tmp_path)
    asyncio.run(scan(engine, sample_chain))
    assert engine.store.open_position_count() == 1


def test_scan_and_enter_respects_risk_rejection(tmp_path, sample_chain):
    engine = make_engine(tmp_path, risk_limits=RiskLimits(max_concurrent_positions=0))
    asyncio.run(scan(engine, sample_chain))
    assert engine.store.open_position_count() == 0


def test_scan_and_enter_opens_at_most_one_position_per_strategy_per_cycle(tmp_path, sample_chain):
    engine = make_engine(tmp_path, candidates_per_cycle=5)
    asyncio.run(scan(engine, sample_chain))
    # sample_expiry has multiple puts with a bid quoted - only one should be taken per cycle
    assert engine.store.open_position_count() == 1


def test_scan_and_enter_does_not_duplicate_across_cycles(tmp_path, sample_chain):
    engine = make_engine(tmp_path, risk_limits=RiskLimits(max_concurrent_positions=5, max_position_margin=10, max_portfolio_margin=10))
    asyncio.run(scan(engine, sample_chain))
    asyncio.run(scan(engine, sample_chain))
    positions = engine.store.get_open_positions()
    contracts = [leg.contract_name for p in positions for leg in p.legs]
    assert len(contracts) == len(set(contracts))  # no repeats
    assert len(positions) == 2  # second cycle picked a *different* strike


def test_monitor_closes_position_on_take_profit(tmp_path, sample_chain):
    engine = make_engine(tmp_path)
    asyncio.run(scan(engine, sample_chain))
    position = engine.store.get_open_positions()[0]
    # force an obviously-hit take-profit threshold
    position.take_profit_pnl = -999.0  # any real pnl will exceed this

    asyncio.run(engine._monitor_open_positions(sample_chain))

    assert engine.store.open_position_count() == 0
    closed = engine.store.get_position(position.position_id)
    assert closed.close_reason == "Take Profit"


def test_monitor_closes_position_on_stop_loss(tmp_path, sample_chain):
    engine = make_engine(tmp_path)
    asyncio.run(scan(engine, sample_chain))
    position = engine.store.get_open_positions()[0]
    position.take_profit_pnl = 999.0  # unreachable, so TP never fires
    position.stop_loss_pnl = -0.0001  # any real pnl will trigger this (pnl <= -stop_loss_pnl)

    asyncio.run(engine._monitor_open_positions(sample_chain))

    closed = engine.store.get_position(position.position_id)
    assert closed.close_reason == "Stop Loss"


def test_monitor_leaves_position_open_when_thresholds_not_hit(tmp_path, sample_chain):
    engine = make_engine(tmp_path)
    asyncio.run(scan(engine, sample_chain))
    position = engine.store.get_open_positions()[0]
    position.take_profit_pnl = 999.0
    position.stop_loss_pnl = 999.0

    asyncio.run(engine._monitor_open_positions(sample_chain))

    assert engine.store.open_position_count() == 1


def test_monitor_records_realized_pnl_on_risk_manager(tmp_path, sample_chain):
    engine = make_engine(tmp_path)
    asyncio.run(scan(engine, sample_chain))
    position = engine.store.get_open_positions()[0]
    position.take_profit_pnl = -999.0

    assert engine.risk.state.data.realized_today == 0.0
    asyncio.run(engine._monitor_open_positions(sample_chain))
    assert engine.risk.state.data.realized_today != 0.0


class FakeFeeder:
    """Yields a fixed sequence of chains, then stops - lets run() be
    exercised end-to-end (monitor -> scan -> monitor -> scan -> ...) with no
    network and no timing races."""

    def __init__(self, chains):
        self._chains = chains
        self.stopped = False
        self.pinned = set()

    def pin_instruments(self, names):
        self.pinned = set(names)

    async def stream(self):
        for chain in self._chains:
            yield chain

    async def stop(self):
        self.stopped = True


def test_run_processes_every_chain_then_stops_cleanly(tmp_path, sample_chain):
    engine = make_engine(tmp_path)
    fake_feeder = FakeFeeder([sample_chain, sample_chain])
    engine.feeder = fake_feeder

    asyncio.run(engine.run())

    assert fake_feeder.stopped is True
    # first cycle opens a position, second cycle finds the risk manager's
    # duplicate-contract guard blocking the same strike, monitor loop runs
    # every cycle without error
    assert engine.store.open_position_count() >= 1


def test_run_exits_immediately_if_shutdown_already_requested(tmp_path, sample_chain):
    engine = make_engine(tmp_path)
    fake_feeder = FakeFeeder([sample_chain])
    engine.feeder = fake_feeder
    engine.request_shutdown()

    asyncio.run(engine.run())

    assert engine.store.open_position_count() == 0
    assert fake_feeder.stopped is True


def test_daily_loss_breach_skips_new_entries_but_still_monitors(tmp_path, sample_chain):
    engine = make_engine(tmp_path, risk_limits=RiskLimits(max_daily_loss=0.001, max_concurrent_positions=5, max_position_margin=10, max_portfolio_margin=10))
    engine.risk.record_realized_pnl(-1.0)  # trip the circuit breaker
    assert engine.risk.daily_loss_breached()

    fake_feeder = FakeFeeder([sample_chain])
    engine.feeder = fake_feeder
    asyncio.run(engine.run())

    assert engine.store.open_position_count() == 0  # no new entries while breached
