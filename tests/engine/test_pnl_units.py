"""
The P&L unit convention: every money figure the engine carries around is a
position TOTAL, not a per-contract rate.

These tests exist because the distinction is invisible at 1 contract - which
is the size every other test in this suite happens to use - and only shows up
as a silently late circuit breaker once a position is bigger than that. Each
test below is written so that it would still pass under a per-contract
convention if it used 1 contract, and fails under one because it does not.
"""

import asyncio
import json

import pytest

from conftest import FIXTURE_EXPIRY
from engine.execution_gateway import ExecutionGateway, ExecutionMode
from engine.models import ExecutionLeg, Opportunity
from engine.monitoring.metrics import MetricsCollector
from engine.portfolio import PositionLeg, PositionStore
from engine.risk import RiskLimits, RiskState
from engine.strategy_base import StrategyConfig
from engine.trading_engine import EngineConfig, TradingEngine
from engine.types import ExecutionPriceType, InstrumentType, Side, StrategyType

# sample_chain quotes the 65000 put at bid 0.020 / ask 0.024, so a short put
# entered at `entry` is worth (entry - 0.024) per contract to close.
STRIKE = 65000
CLOSING_ASK = 0.024


def make_opportunity(*, net_credit=0.030, net_debit=None, margin=0.1, fees=0.0):
    leg = ExecutionLeg(
        leg_type=InstrumentType.PUT,
        side=Side.SELL,
        strike=STRIKE,
        contract_name=f"TEST-{STRIKE}-P",
        execution_price_type=ExecutionPriceType.BID,
        execution_price=0.030,
        execution_volume=1.0,
    )
    return Opportunity(
        strategy_type=StrategyType.SHORT_PUT,
        currency="BTC",
        underlying_price=65000.0,
        max_profit=0.02,
        max_loss="inf",
        legs=[leg],
        expiry_yyyymmdd=FIXTURE_EXPIRY,
        margin_estimate=margin,
        fees_estimate=fees,
        net_credit=net_credit,
        net_debit=net_debit,
    )


def open_short_put(store, *, contracts, entry=0.030, net_credit=0.030, fees=0.0, **thresholds):
    """A short put of `contracts` size, entered at `entry` per contract."""
    leg = PositionLeg(
        leg_type="PUT",
        side="SELL",
        strike=STRIKE,
        contract_name=f"TEST-{STRIKE}-P",
        entry_price=entry,
        volume=contracts,
    )
    return store.open_position(make_opportunity(net_credit=net_credit, fees=fees), [leg], **thresholds)


def store_at(tmp_path):
    return PositionStore(state_path=str(tmp_path / "positions.json"))


# ---- the core distinction ----------------------------------------------


def test_mark_to_market_is_per_contract_while_unrealized_pnl_is_the_total(tmp_path, sample_chain):
    store = store_at(tmp_path)
    position = open_short_put(store, contracts=5.0, entry=0.030)

    assert position.mark_to_market(sample_chain) == pytest.approx(0.006)
    assert position.unrealized_pnl(sample_chain) == pytest.approx(0.030)


def test_paper_close_records_the_position_total(tmp_path, sample_chain):
    store = store_at(tmp_path)
    position = open_short_put(store, contracts=5.0, entry=0.030)
    gateway = ExecutionGateway(mode=ExecutionMode.PAPER)

    realized = gateway.close_position(position, store, reason="Take Profit", chain=sample_chain)

    assert realized == pytest.approx(0.030)  # 0.006 x 5, not 0.006
    assert store.get_position(position.position_id).realized_pnl == pytest.approx(0.030)


def test_fees_are_netted_against_realized_pnl_as_a_total(tmp_path, sample_chain):
    """The fee is quoted per contract but owed on every contract - netting the
    per-contract figure against a total P&L would under-charge a 5-lot by 4x."""
    store = store_at(tmp_path)
    position = open_short_put(store, contracts=5.0, entry=0.030, fees=0.001)

    assert position.fees_per_contract == pytest.approx(0.001)
    assert position.fees_total == pytest.approx(0.005)

    ExecutionGateway(mode=ExecutionMode.PAPER).close_position(
        position, store, reason="Take Profit", chain=sample_chain
    )
    # gross 0.030, less 0.005 of round-trip commission
    assert store.get_position(position.position_id).realized_pnl == pytest.approx(0.025)


# ---- exit thresholds move with the P&L ---------------------------------


def test_exit_thresholds_are_scaled_to_totals_at_open(tmp_path):
    store = store_at(tmp_path)
    position = open_short_put(
        store, contracts=5.0, net_credit=0.030, take_profit_pct=0.5, stop_loss_multiplier=2.0
    )

    assert position.take_profit_pnl == pytest.approx(0.030 * 0.5 * 5)
    assert position.stop_loss_pnl == pytest.approx(0.030 * 2.0 * 5)


@pytest.mark.parametrize("contracts", [1.0, 5.0, 0.2])
@pytest.mark.parametrize(
    "entry, expected_close",
    [
        (0.040, True),  # +0.016/contract against a +0.015/contract target
        (0.036, False),  # +0.012/contract - short of it
    ],
)
def test_take_profit_fires_at_the_same_market_level_regardless_of_size(
    tmp_path, sample_chain, contracts, entry, expected_close
):
    """Thresholds and P&L are both totals, so they scale together and the
    trigger *price* is size-independent. Scaling one without the other is the
    silent failure this pins: the exit would start firing at a different
    market level for every position size."""
    store = store_at(tmp_path)
    position = open_short_put(
        store, contracts=contracts, entry=entry, net_credit=0.030, take_profit_pct=0.5
    )

    should_close, reason = TradingEngine._should_close(position, position.unrealized_pnl(sample_chain))

    assert should_close is expected_close
    assert reason == ("Take Profit" if expected_close else None)


# ---- the daily-loss breaker --------------------------------------------


def make_engine(tmp_path, *, max_daily_loss):
    config = EngineConfig(
        currency="BTC",
        strategy_types=(StrategyType.SHORT_PUT,),
        scan_config=StrategyConfig(min_required_volume=0.01),
        execution_mode=ExecutionMode.PAPER,
        state_path=str(tmp_path / "positions.json"),
    )
    engine = TradingEngine(
        config,
        risk_limits=RiskLimits(
            max_daily_loss=max_daily_loss,
            max_drawdown=None,
            max_concurrent_positions=5,
            max_position_margin=10,
            max_portfolio_margin=10,
        ),
    )
    engine.risk.state = RiskState(persist=False)
    return engine


@pytest.mark.parametrize(
    "contracts, expected_realized, expected_breach",
    [
        # Entered at 0.010, now 0.024 to buy back: -0.014 per contract.
        (5.0, -0.070, True),  # total loss clears the 0.05 limit
        (1.0, -0.014, False),  # the same market, one contract - it does not
    ],
)
def test_daily_loss_breaker_trips_on_the_position_total(
    tmp_path, sample_chain, contracts, expected_realized, expected_breach
):
    """The whole point of the convention. Under a per-contract convention both
    rows record -0.014 and neither breaches, so a 5-lot bleeding 0.07 coin
    keeps trading against a 0.05 coin daily limit."""
    engine = make_engine(tmp_path, max_daily_loss=0.05)
    open_short_put(
        engine.store, contracts=contracts, entry=0.010, net_credit=0.010, stop_loss_multiplier=1.0
    )

    asyncio.run(engine._monitor_open_positions(sample_chain))

    assert engine.store.open_position_count() == 0  # the stop-loss fired
    assert engine.risk.state.realized_today == pytest.approx(expected_realized)
    assert engine.risk.daily_loss_breached() is expected_breach


def test_fees_count_against_the_daily_loss_breaker(tmp_path, sample_chain):
    """The gateway returns P&L gross of commission; what the breaker must see
    is the net figure the book recorded, or fees never constrain trading."""
    engine = make_engine(tmp_path, max_daily_loss=0.05)
    open_short_put(
        engine.store,
        contracts=5.0,
        entry=0.010,
        net_credit=0.010,
        fees=0.002,
        stop_loss_multiplier=1.0,
    )

    asyncio.run(engine._monitor_open_positions(sample_chain))

    # -0.070 of market loss, plus 0.010 of round-trip commission on 5 contracts
    assert engine.risk.state.realized_today == pytest.approx(-0.080)


# ---- reporting consumers -----------------------------------------------


def test_performance_stats_report_position_totals(tmp_path, sample_chain):
    """PerformanceStats.total_realized has to share units with
    RiskState.cumulative_realized - the dashboard shows them side by side."""
    store = store_at(tmp_path)
    position = open_short_put(store, contracts=5.0, entry=0.030)
    ExecutionGateway(mode=ExecutionMode.PAPER).close_position(
        position, store, reason="Take Profit", chain=sample_chain
    )

    stats = MetricsCollector(store).performance()

    assert stats.wins == 1
    assert stats.total_realized == pytest.approx(0.030)
    assert stats.best == pytest.approx(0.030)
    assert stats.avg_win == pytest.approx(0.030)


def test_realized_and_unrealized_share_units_across_the_book(tmp_path, sample_chain):
    """Equity adds cumulative realized to portfolio unrealized, so a mismatch
    in convention between the two makes every equity and drawdown figure a
    blend of incompatible units."""
    engine = make_engine(tmp_path, max_daily_loss=None)
    open_short_put(engine.store, contracts=5.0, entry=0.040, net_credit=0.030, take_profit_pct=0.5)
    open_short_put(engine.store, contracts=4.0, entry=0.030)  # left open, +0.006/contract

    asyncio.run(engine._monitor_open_positions(sample_chain))

    snapshot = engine.status_snapshot(sample_chain)
    assert snapshot.cumulative_realized == pytest.approx(0.080)  # 0.016 x 5, closed on TP
    assert snapshot.unrealized_pnl == pytest.approx(0.024)  # 0.006 x 4, still open
    assert snapshot.equity == pytest.approx(0.104)
    assert snapshot.performance.total_realized == pytest.approx(snapshot.cumulative_realized)


# ---- persisted state ----------------------------------------------------


def test_v1_state_is_migrated_from_per_contract_to_totals(tmp_path):
    """A state file written before the convention change stores per-contract
    thresholds. Reading them as totals would stop a 5-lot out at a fifth of
    its intended loss, so they get rescaled on load."""
    path = tmp_path / "positions.json"
    path.write_text(
        json.dumps(
            {
                "counter": 1,  # note: no schema_version, i.e. v1
                "positions": {
                    "P1": {
                        "position_id": "P1",
                        "strategy_type": "SHORT_PUT",
                        "currency": "BTC",
                        "expiry_yyyymmdd": FIXTURE_EXPIRY,
                        "opened_at": "2026-01-01T00:00:00+00:00",
                        "legs": [
                            {
                                "leg_type": "PUT",
                                "side": "SELL",
                                "strike": STRIKE,
                                "contract_name": f"TEST-{STRIKE}-P",
                                "entry_price": 0.030,
                                "volume": 5.0,
                                "order_id": None,
                            }
                        ],
                        "take_profit_pnl": 0.015,
                        "stop_loss_pnl": 0.060,
                        "realized_pnl": 0.006,
                    }
                },
            }
        )
    )

    position = PositionStore(state_path=str(path)).get_position("P1")

    assert position.take_profit_pnl == pytest.approx(0.075)
    assert position.stop_loss_pnl == pytest.approx(0.300)
    assert position.realized_pnl == pytest.approx(0.030)


def test_migration_is_not_applied_twice(tmp_path):
    """The migrated state is rewritten with the new schema version, so the
    next load must leave it alone rather than scaling it by 5 again."""
    path = tmp_path / "positions.json"
    store = PositionStore(state_path=str(path))
    position = open_short_put(store, contracts=5.0, net_credit=0.030, take_profit_pct=0.5)
    expected = position.take_profit_pnl

    reloaded = PositionStore(state_path=str(path)).get_position(position.position_id)
    assert reloaded.take_profit_pnl == pytest.approx(expected)

    twice = PositionStore(state_path=str(path)).get_position(position.position_id)
    assert twice.take_profit_pnl == pytest.approx(expected)
