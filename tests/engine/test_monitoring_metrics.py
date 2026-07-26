import pytest

from conftest import FIXTURE_EXPIRY
from engine.models import ExecutionLeg, Opportunity
from engine.monitoring.metrics import MetricsCollector
from engine.portfolio import PositionLeg, PositionStore
from engine.risk import PortfolioContext, RiskState
from engine.types import ExecutionPriceType, InstrumentType, Side, StrategyType


def make_opportunity(strategy=StrategyType.SHORT_PUT, strike=65000, margin=0.1):
    leg = ExecutionLeg(
        leg_type=InstrumentType.PUT,
        side=Side.SELL,
        strike=strike,
        contract_name=f"TEST-{strike}-P",
        execution_price_type=ExecutionPriceType.BID,
        execution_price=0.030,
        execution_volume=1.0,
    )
    return Opportunity(
        strategy_type=strategy,
        currency="BTC",
        underlying_price=65000.0,
        max_profit=0.02,
        max_loss="inf",
        legs=[leg],
        expiry_yyyymmdd=FIXTURE_EXPIRY,
        margin_estimate=margin,
        net_credit=0.030,
    )


def position_leg(strike=65000, volume=1.0, entry=0.030):
    return PositionLeg(
        leg_type="PUT", side="SELL", strike=strike, contract_name=f"TEST-{strike}-P", entry_price=entry, volume=volume
    )


def store_with(tmp_path):
    return PositionStore(state_path=str(tmp_path / "positions.json"))


def test_performance_is_empty_on_a_fresh_store(tmp_path):
    stats = MetricsCollector(store_with(tmp_path)).performance()
    assert stats.closed == 0
    assert stats.win_rate is None


def test_performance_splits_wins_and_losses(tmp_path):
    store = store_with(tmp_path)
    collector = MetricsCollector(store)

    for pnl in (0.02, 0.01, -0.03):
        pos = store.open_position(make_opportunity(), [position_leg()])
        store.close_position(pos.position_id, realized_pnl=pnl, reason="test")

    stats = collector.performance()
    assert stats.closed == 3
    assert stats.wins == 2 and stats.losses == 1
    assert stats.win_rate == pytest.approx(2 / 3)
    assert stats.total_realized == pytest.approx(0.0)
    assert stats.best == pytest.approx(0.02)
    assert stats.worst == pytest.approx(-0.03)


def test_unreconciled_closes_are_excluded_from_the_win_rate(tmp_path):
    """An expiry Deribit settled on its own has an unknown P&L. Counting it
    either way would quietly bias the win rate."""
    store = store_with(tmp_path)
    collector = MetricsCollector(store)

    won = store.open_position(make_opportunity(), [position_leg()])
    store.close_position(won.position_id, realized_pnl=0.02, reason="Take Profit")
    unknown = store.open_position(make_opportunity(strike=62000), [position_leg(62000)])
    store.close_position(unknown.position_id, realized_pnl=None, reason="EXPIRED_UNRECONCILED")

    stats = collector.performance()
    assert stats.closed == 2
    assert stats.unreconciled == 1
    assert stats.wins == 1 and stats.losses == 0
    assert stats.win_rate == pytest.approx(1.0)  # computed over decided trades only


def test_snapshot_reports_current_book(tmp_path, sample_chain):
    store = store_with(tmp_path)
    store.open_position(make_opportunity(), [position_leg()])

    portfolio = PortfolioContext.build(store, sample_chain)
    snapshot = MetricsCollector(store).snapshot(sample_chain, portfolio, RiskState(persist=False))

    assert snapshot.currency == "BTC"
    assert snapshot.open_positions == 1
    assert snapshot.underlying_price == 65000.0
    # sold at 0.030, current ask 0.024 -> +0.006 per contract on 1 contract
    assert snapshot.unrealized_pnl == pytest.approx(0.006)
    assert "SHORT_PUT" in snapshot.per_strategy
    assert snapshot.per_strategy["SHORT_PUT"]["count"] == 1


def test_snapshot_scales_unrealized_by_position_size(tmp_path, sample_chain):
    """A 5-contract position must not report the same P&L as a 1-contract
    one - portfolio aggregates are the whole reason mark-to-market gets
    scaled."""
    store = store_with(tmp_path)
    store.open_position(make_opportunity(), [position_leg(volume=5.0)])

    portfolio = PortfolioContext.build(store, sample_chain)
    snapshot = MetricsCollector(store).snapshot(sample_chain, portfolio, RiskState(persist=False))
    assert snapshot.unrealized_pnl == pytest.approx(0.006 * 5)


def test_snapshot_tracks_equity_and_drawdown(tmp_path, sample_chain):
    store = store_with(tmp_path)
    state = RiskState(persist=False)
    state.record_realized_pnl(1.0)
    state.update_equity(0.0)  # peak 1.0

    portfolio = PortfolioContext.build(store, sample_chain)
    snapshot = MetricsCollector(store).snapshot(sample_chain, portfolio, state)
    assert snapshot.cumulative_realized == pytest.approx(1.0)
    assert snapshot.equity == pytest.approx(1.0)
    assert snapshot.drawdown == pytest.approx(0.0)


def test_snapshot_counts_unpriced_positions(tmp_path, sample_chain):
    store = store_with(tmp_path)
    store.open_position(make_opportunity(strike=99999), [position_leg(strike=99999)])

    portfolio = PortfolioContext.build(store, sample_chain)
    snapshot = MetricsCollector(store).snapshot(sample_chain, portfolio, RiskState(persist=False))
    assert snapshot.positions_unpriced == 1


def test_format_line_is_a_single_readable_line(tmp_path, sample_chain):
    store = store_with(tmp_path)
    store.open_position(make_opportunity(), [position_leg()])
    portfolio = PortfolioContext.build(store, sample_chain)
    line = MetricsCollector(store).snapshot(sample_chain, portfolio, RiskState(persist=False)).format_line()

    assert "\n" not in line
    assert "BTC@65,000" in line
    assert "pos=1" in line
    assert "delta=" in line


def test_snapshot_serializes_cleanly(tmp_path, sample_chain):
    store = store_with(tmp_path)
    portfolio = PortfolioContext.build(store, sample_chain)
    d = MetricsCollector(store).snapshot(sample_chain, portfolio, RiskState(persist=False)).as_dict()

    assert set(["timestamp", "greeks", "performance", "equity", "drawdown"]).issubset(d)
    assert isinstance(d["greeks"], dict)
