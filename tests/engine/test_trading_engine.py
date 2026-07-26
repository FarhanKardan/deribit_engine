from datetime import datetime, timedelta, timezone

from engine.execution_gateway import ExecutionMode
from engine.portfolio import Position, PositionLeg
from engine.trading_engine import EngineConfig, TradingEngine


def make_engine(tmp_path):
    config = EngineConfig(
        currency="BTC",
        strategy_types=(),
        execution_mode=ExecutionMode.PAPER,
        state_path=str(tmp_path / "positions.json"),
    )
    return TradingEngine(config)


def test_is_past_expiry_true_for_past_date(tmp_path):
    engine = make_engine(tmp_path)
    yesterday = (datetime.now(timezone.utc).date() - timedelta(days=1)).strftime("%Y%m%d")
    assert engine._is_past_expiry(yesterday) is True


def test_is_past_expiry_false_for_future_date(tmp_path):
    engine = make_engine(tmp_path)
    next_year = (datetime.now(timezone.utc).date() + timedelta(days=365)).strftime("%Y%m%d")
    assert engine._is_past_expiry(next_year) is False


def test_is_past_expiry_handles_malformed_string(tmp_path):
    engine = make_engine(tmp_path)
    assert engine._is_past_expiry("not-a-date") is False


def test_reconcile_expired_position_closes_locally_with_unknown_pnl(tmp_path):
    engine = make_engine(tmp_path)
    leg = PositionLeg(
        leg_type="PUT", side="SELL", strike=60000, contract_name="BTC-1JAN20-60000-P", entry_price=0.02, volume=1.0
    )
    yesterday = (datetime.now(timezone.utc).date() - timedelta(days=1)).strftime("%Y%m%d")
    position = Position(
        position_id="expired1",
        strategy_type="SHORT_PUT",
        currency="BTC",
        expiry_yyyymmdd=yesterday,
        legs=[leg],
        opened_at="2020-01-01T00:00:00+00:00",
    )
    engine.store._positions["expired1"] = position

    engine._reconcile_expired_position(position)

    closed = engine.store.get_position("expired1")
    assert closed.status == "CLOSED"
    assert closed.close_reason == "EXPIRED_UNRECONCILED"
    assert closed.realized_pnl is None
    # must not still count toward open-position risk limits
    assert engine.store.open_position_count() == 0
