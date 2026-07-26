from engine.margin import leg_margin_estimate, opportunity_margin_estimate
from engine.models import ExecutionLeg
from engine.types import ExecutionPriceType, InstrumentType, Side


def leg(leg_type, side, strike, price):
    return ExecutionLeg(
        leg_type=leg_type,
        side=side,
        strike=strike,
        contract_name="X",
        execution_price_type=ExecutionPriceType.ASK if side == Side.BUY else ExecutionPriceType.BID,
        execution_price=price,
        execution_volume=1.0,
    )


def test_long_leg_requires_no_margin():
    long_leg = leg(InstrumentType.CALL, Side.BUY, 70000, 0.01)
    assert leg_margin_estimate(long_leg, underlying_price=65000) == 0.0


def test_short_leg_margin_floors_at_min_pct():
    deep_otm_put = leg(InstrumentType.PUT, Side.SELL, 10000, 0.0001)
    margin = leg_margin_estimate(deep_otm_put, underlying_price=65000)
    assert margin > 0.0001  # premium plus at least the min margin floor


def test_opportunity_margin_sums_short_legs_only():
    legs = [
        leg(InstrumentType.PUT, Side.BUY, 60000, 0.01),
        leg(InstrumentType.PUT, Side.SELL, 65000, 0.02),
    ]
    total = opportunity_margin_estimate(legs, underlying_price=65000)
    assert total == leg_margin_estimate(legs[1], underlying_price=65000)
