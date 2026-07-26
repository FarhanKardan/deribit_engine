import os

from conftest import FIXTURE_EXPIRY
from engine.models import ExecutionLeg, Opportunity
from engine.portfolio import Position, PositionLeg, PositionStore
from engine.types import ExecutionPriceType, InstrumentType, Side, StrategyType


def make_opportunity(net_credit=0.02, net_debit=None):
    leg = ExecutionLeg(
        leg_type=InstrumentType.PUT,
        side=Side.SELL,
        strike=60000,
        contract_name="BTC-1JAN26-60000-P",
        execution_price_type=ExecutionPriceType.BID,
        execution_price=0.02,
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
        margin_estimate=0.1,
        net_credit=net_credit,
        net_debit=net_debit,
    )


def test_open_and_close_position(tmp_path):
    store = PositionStore(state_path=str(tmp_path / "positions.json"))
    opp = make_opportunity()
    position_leg = PositionLeg(
        leg_type="PUT", side="SELL", strike=60000, contract_name="BTC-1JAN26-60000-P", entry_price=0.02, volume=1.0
    )
    position = store.open_position(opp, [position_leg], take_profit_pct=0.6, stop_loss_multiplier=2.0)

    assert store.open_position_count() == 1
    assert store.total_open_margin() == 0.1
    assert position.take_profit_pnl == 0.02 * 0.6
    assert position.stop_loss_pnl == 0.02 * 2.0

    store.close_position(position.position_id, realized_pnl=0.01, reason="Take Profit")
    assert store.open_position_count() == 0
    closed = store.get_position(position.position_id)
    assert closed.status == "CLOSED"
    assert closed.realized_pnl == 0.01


def test_state_persists_across_store_instances(tmp_path):
    path = str(tmp_path / "positions.json")
    store1 = PositionStore(state_path=path)
    opp = make_opportunity()
    position_leg = PositionLeg(
        leg_type="PUT", side="SELL", strike=60000, contract_name="BTC-1JAN26-60000-P", entry_price=0.02, volume=1.0
    )
    position = store1.open_position(opp, [position_leg])

    assert os.path.exists(path)
    store2 = PositionStore(state_path=path)
    assert store2.open_position_count() == 1
    reloaded = store2.get_position(position.position_id)
    assert reloaded.legs[0].contract_name == "BTC-1JAN26-60000-P"


def test_mark_to_market_short_put(sample_chain):
    position_leg = PositionLeg(
        leg_type="PUT", side="SELL", strike=65000, contract_name="TEST-65000-P", entry_price=0.030, volume=1.0
    )
    position = Position(
        position_id="test1",
        strategy_type="SHORT_PUT",
        currency="BTC",
        expiry_yyyymmdd=FIXTURE_EXPIRY,
        legs=[position_leg],
        opened_at="2026-01-01T00:00:00+00:00",
    )
    # fixture strike 65000 has puts_ask_coin=0.024; sold at 0.030, buy back at 0.024 -> profit 0.006
    pnl = position.mark_to_market(sample_chain)
    assert pnl == 0.030 - 0.024


def test_mark_to_market_returns_none_for_missing_strike(sample_chain):
    position_leg = PositionLeg(
        leg_type="PUT", side="SELL", strike=99999, contract_name="TEST-99999-P", entry_price=0.01, volume=1.0
    )
    position = Position(
        position_id="test2",
        strategy_type="SHORT_PUT",
        currency="BTC",
        expiry_yyyymmdd=FIXTURE_EXPIRY,
        legs=[position_leg],
        opened_at="2026-01-01T00:00:00+00:00",
    )
    assert position.mark_to_market(sample_chain) is None


def test_mark_to_market_returns_none_for_missing_expiry(sample_chain):
    position_leg = PositionLeg(
        leg_type="PUT", side="SELL", strike=65000, contract_name="TEST-65000-P", entry_price=0.01, volume=1.0
    )
    position = Position(
        position_id="test3",
        strategy_type="SHORT_PUT",
        currency="BTC",
        expiry_yyyymmdd="20991231",  # not in sample_chain
        legs=[position_leg],
        opened_at="2026-01-01T00:00:00+00:00",
    )
    assert position.mark_to_market(sample_chain) is None


def test_mark_to_market_long_leg_returns_none_without_bid(sample_expiry):
    """A BUY leg closes by selling at the current bid - if that side has no
    quote, mark-to-market must report 'unknown', not silently compute a
    wrong number by falling back to some other price."""
    from conftest import make_chain, make_expiry, make_strike

    position_leg = PositionLeg(
        leg_type="CALL", side="BUY", strike=65000, contract_name="TEST-65000-C", entry_price=0.02, volume=1.0
    )
    position = Position(
        position_id="test4",
        strategy_type="LONG_CALL",
        currency="BTC",
        expiry_yyyymmdd=FIXTURE_EXPIRY,
        legs=[position_leg],
        opened_at="2026-01-01T00:00:00+00:00",
    )
    strike = make_strike(65000, call_ask=0.021)  # no call_bid quoted
    chain = make_chain("BTC", 65000.0, [make_expiry(FIXTURE_EXPIRY, [strike])])
    assert position.mark_to_market(chain) is None


def test_open_position_sets_take_profit_for_debit_strategy(tmp_path):
    store = PositionStore(state_path=str(tmp_path / "positions.json"))
    opp = make_opportunity(net_credit=None, net_debit=0.05)
    position_leg = PositionLeg(
        leg_type="CALL", side="BUY", strike=60000, contract_name="X", entry_price=0.05, volume=1.0
    )

    position = store.open_position(opp, [position_leg], take_profit_pct=0.5)

    assert position.take_profit_pnl == 0.05 * 0.5


def test_close_unknown_position_returns_none(tmp_path):
    store = PositionStore(state_path=str(tmp_path / "positions.json"))
    assert store.close_position("does-not-exist", realized_pnl=0.0, reason="test") is None


def test_load_recovers_from_corrupted_state_file(tmp_path):
    path = tmp_path / "positions.json"
    path.write_text("{not valid json")
    store = PositionStore(state_path=str(path))  # must not raise
    assert store.open_position_count() == 0
