import pytest

from conftest import FIXTURE_EXPIRY
from engine.execution_gateway import ExecutionError, ExecutionGateway, ExecutionMode, LegFill
from engine.models import ExecutionLeg, Opportunity
from engine.portfolio import PositionLeg, PositionStore
from engine.types import ExecutionPriceType, InstrumentType, Side, StrategyType


def make_leg(strike, leg_type, side, price):
    return ExecutionLeg(
        leg_type=leg_type,
        side=side,
        strike=strike,
        contract_name=f"BTC-1JAN26-{strike}-{'C' if leg_type == InstrumentType.CALL else 'P'}",
        execution_price_type=ExecutionPriceType.ASK if side == Side.BUY else ExecutionPriceType.BID,
        execution_price=price,
        execution_volume=1.0,
    )


def make_opportunity(legs, net_credit=None, net_debit=None):
    return Opportunity(
        strategy_type=StrategyType.SHORT_PUT,
        currency="BTC",
        underlying_price=65000.0,
        max_profit=0.02,
        max_loss="inf",
        legs=legs,
        expiry_yyyymmdd=FIXTURE_EXPIRY,
        margin_estimate=0.1,
        net_credit=net_credit,
        net_debit=net_debit,
    )


class FakeExecutor:
    """Fails on the leg matching `fail_contract`, otherwise fills at the leg's quoted price."""

    def __init__(self, fail_contract=None):
        self.fail_contract = fail_contract
        self.calls = []

    def sell_option(self, instrument_name, amount, order_type="market"):
        self.calls.append(("sell", instrument_name, amount))
        if instrument_name == self.fail_contract:
            raise RuntimeError("simulated API failure")
        return {"order": {"order_id": f"SELL-{instrument_name}", "average_price": 0.02}}

    def buy_option(self, instrument_name, amount, order_type="market", price=None):
        self.calls.append(("buy", instrument_name, amount))
        if instrument_name == self.fail_contract:
            raise RuntimeError("simulated API failure")
        return {"order": {"order_id": f"BUY-{instrument_name}", "average_price": 0.02}}


class FakeExecutorClosePrices:
    """Every buy/sell closes at a fixed exit price, for deterministic realized-P&L checks."""

    def __init__(self, exit_price):
        self.exit_price = exit_price

    def sell_option(self, instrument_name, amount, order_type="market"):
        return {"order": {"order_id": f"S-{instrument_name}", "average_price": self.exit_price}}

    def buy_option(self, instrument_name, amount, order_type="market", price=None):
        return {"order": {"order_id": f"B-{instrument_name}", "average_price": self.exit_price}}


def test_live_mode_requires_confirm_live():
    with pytest.raises(ExecutionError):
        ExecutionGateway(mode=ExecutionMode.LIVE, confirm_live=False, executor=FakeExecutor())


def test_live_mode_requires_executor():
    with pytest.raises(ExecutionError):
        ExecutionGateway(mode=ExecutionMode.LIVE, confirm_live=True, executor=None)


def test_paper_mode_open_position_simulated(tmp_path):
    store = PositionStore(state_path=str(tmp_path / "positions.json"))
    gateway = ExecutionGateway(mode=ExecutionMode.PAPER)
    leg = make_leg(60000, InstrumentType.PUT, Side.SELL, 0.02)
    opp = make_opportunity([leg], net_credit=0.02)

    position = gateway.open_position(opp, store)
    assert position.legs[0].order_id.startswith("PAPER-")
    assert position.legs[0].entry_price == 0.02
    assert store.open_position_count() == 1


def test_paper_mode_close_uses_mark_to_market(tmp_path, sample_chain):
    store = PositionStore(state_path=str(tmp_path / "positions.json"))
    gateway = ExecutionGateway(mode=ExecutionMode.PAPER)
    leg = make_leg(65000, InstrumentType.PUT, Side.SELL, 0.030)
    opp = make_opportunity([leg], net_credit=0.030)
    position = gateway.open_position(opp, store)

    realized = gateway.close_position(position, store, reason="test", chain=sample_chain)
    # fixture strike 65000 puts_ask_coin=0.024 -> profit = 0.030 - 0.024
    assert realized == pytest.approx(0.006)
    assert store.open_position_count() == 0


def test_paper_close_without_chain_raises(tmp_path):
    store = PositionStore(state_path=str(tmp_path / "positions.json"))
    gateway = ExecutionGateway(mode=ExecutionMode.PAPER)
    leg = make_leg(60000, InstrumentType.PUT, Side.SELL, 0.02)
    opp = make_opportunity([leg], net_credit=0.02)
    position = gateway.open_position(opp, store)

    with pytest.raises(ExecutionError):
        gateway.close_position(position, store, reason="test")


def test_live_mode_rolls_back_partial_fill_on_failure(tmp_path):
    store = PositionStore(state_path=str(tmp_path / "positions.json"))
    long_leg = make_leg(60000, InstrumentType.PUT, Side.BUY, 0.01)
    short_leg = make_leg(70000, InstrumentType.CALL, Side.SELL, 0.02)  # this one "fails"
    fake = FakeExecutor(fail_contract=short_leg.contract_name)
    gateway = ExecutionGateway(mode=ExecutionMode.LIVE, confirm_live=True, executor=fake)
    opp = make_opportunity([long_leg, short_leg], net_debit=-0.01)

    with pytest.raises(ExecutionError):
        gateway.open_position(opp, store)

    assert store.open_position_count() == 0
    # first leg was bought, then failure on the second leg should trigger a
    # rollback sell of the first leg
    actions = [c[0] for c in fake.calls]
    assert actions[0] == "buy"  # opened long_leg
    assert "sell" in actions  # rollback of long_leg (sell to close a BUY)


def test_live_open_position_success_records_real_fill_prices(tmp_path):
    store = PositionStore(state_path=str(tmp_path / "positions.json"))
    leg = make_leg(60000, InstrumentType.PUT, Side.SELL, 0.02)  # quoted price
    fake = FakeExecutor()  # always succeeds, fills at 0.02 too
    gateway = ExecutionGateway(mode=ExecutionMode.LIVE, confirm_live=True, executor=fake)
    opp = make_opportunity([leg], net_credit=0.02)

    position = gateway.open_position(opp, store)

    assert position.legs[0].order_id == f"SELL-{leg.contract_name}"
    assert position.legs[0].entry_price == 0.02
    assert store.open_position_count() == 1


def test_live_close_position_success_computes_realized_pnl(tmp_path):
    store = PositionStore(state_path=str(tmp_path / "positions.json"))
    position_leg = PositionLeg(
        leg_type="PUT", side="SELL", strike=60000, contract_name="BTC-1JAN26-60000-P", entry_price=0.03, volume=1.0
    )
    opp = make_opportunity(
        [make_leg(60000, InstrumentType.PUT, Side.SELL, 0.03)], net_credit=0.03
    )
    position = store.open_position(opp, [position_leg])

    fake = FakeExecutorClosePrices(exit_price=0.01)  # buy back cheaper than sold -> profit
    gateway = ExecutionGateway(mode=ExecutionMode.LIVE, confirm_live=True, executor=fake)

    realized = gateway.close_position(position, store, reason="Take Profit")

    assert realized == pytest.approx(0.02)  # sold 0.03, bought back 0.01
    closed = store.get_position(position.position_id)
    assert closed.status == "CLOSED"
    assert closed.realized_pnl == pytest.approx(0.02)


def test_live_close_position_partial_failure_raises_and_does_not_mark_closed(tmp_path):
    store = PositionStore(state_path=str(tmp_path / "positions.json"))
    leg1 = PositionLeg(leg_type="PUT", side="SELL", strike=60000, contract_name="LEG1", entry_price=0.02, volume=1.0)
    leg2 = PositionLeg(leg_type="CALL", side="SELL", strike=70000, contract_name="LEG2", entry_price=0.01, volume=1.0)
    opp = make_opportunity(
        [make_leg(60000, InstrumentType.PUT, Side.SELL, 0.02), make_leg(70000, InstrumentType.CALL, Side.SELL, 0.01)],
        net_credit=0.03,
    )
    position = store.open_position(opp, [leg1, leg2])

    fake = FakeExecutor(fail_contract="LEG2")
    gateway = ExecutionGateway(mode=ExecutionMode.LIVE, confirm_live=True, executor=fake)

    with pytest.raises(ExecutionError, match="only partially closed"):
        gateway.close_position(position, store, reason="test")

    # position must NOT be silently marked closed when only some legs closed
    still_open = store.get_position(position.position_id)
    assert still_open.status == "OPEN"


def test_unwind_leg_paper_mode_does_not_call_executor():
    gateway = ExecutionGateway(mode=ExecutionMode.PAPER)
    leg = make_leg(60000, InstrumentType.PUT, Side.SELL, 0.02)
    fill = LegFill(leg=leg, fill_price=0.02, order_id="PAPER-x")
    gateway._unwind_leg(fill)  # must not raise / must not touch a (nonexistent) executor


def test_close_leg_falls_back_from_average_price_to_price_to_entry():
    class ExecutorNoAveragePrice:
        def buy_option(self, instrument_name, amount, order_type="market", price=None):
            return {"order": {"price": 0.015}}  # no average_price key

    gateway = ExecutionGateway(mode=ExecutionMode.LIVE, confirm_live=True, executor=ExecutorNoAveragePrice())
    leg = PositionLeg(leg_type="PUT", side="SELL", strike=60000, contract_name="X", entry_price=0.03, volume=1.0)
    assert gateway._close_leg(leg) == 0.015

    class ExecutorEmptyOrder:
        def buy_option(self, instrument_name, amount, order_type="market", price=None):
            return {"order": {}}

    gateway2 = ExecutionGateway(mode=ExecutionMode.LIVE, confirm_live=True, executor=ExecutorEmptyOrder())
    assert gateway2._close_leg(leg) == 0.03  # falls all the way back to entry_price
