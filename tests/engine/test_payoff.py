import math

from engine.models import ExecutionLeg
from engine.payoff import pnl_at, summarize_payoff
from engine.types import ExecutionPriceType, InstrumentType, Side


def leg(leg_type, side, strike, price):
    return ExecutionLeg(
        leg_type=leg_type,
        side=side,
        strike=strike,
        contract_name=f"{strike}-{leg_type.value}",
        execution_price_type=ExecutionPriceType.ASK if side == Side.BUY else ExecutionPriceType.BID,
        execution_price=price,
        execution_volume=1.0,
    )


def test_long_call_bounded_profit_and_break_even():
    legs = [leg(InstrumentType.CALL, Side.BUY, 100, 0.05)]
    summary = summarize_payoff(legs)
    assert math.isclose(summary.max_profit, 0.95, rel_tol=1e-9)
    assert math.isclose(summary.max_loss, 0.05, rel_tol=1e-9)
    assert len(summary.break_evens) == 1
    assert math.isclose(summary.break_evens[0], 100 / 0.95, rel_tol=1e-6)


def test_short_put_unbounded_loss_as_price_crashes():
    legs = [leg(InstrumentType.PUT, Side.SELL, 100, 0.02)]
    summary = summarize_payoff(legs)
    assert math.isclose(summary.max_profit, 0.02, rel_tol=1e-9)
    assert summary.max_loss == "inf"
    # pnl keeps deteriorating as price falls toward zero
    assert pnl_at(legs, 10) < pnl_at(legs, 50) < pnl_at(legs, 100)


def test_bull_put_spread_has_unbounded_loss_under_coin_settlement():
    """Unlike a linear-settlement spread (max_loss = width - credit), the
    higher-strike short put dominates the lower-strike long put as S->0
    under Deribit's max(K-S,0)/S payoff - see engine/payoff.py."""
    legs = [
        leg(InstrumentType.PUT, Side.BUY, 90, 0.01),
        leg(InstrumentType.PUT, Side.SELL, 100, 0.03),
    ]
    summary = summarize_payoff(legs)
    assert math.isclose(summary.max_profit, 0.02, rel_tol=1e-9)
    assert summary.max_loss == "inf"


def test_bull_call_spread_bounded_both_sides_and_peaks_at_upper_strike():
    legs = [
        leg(InstrumentType.CALL, Side.BUY, 90, 0.08),
        leg(InstrumentType.CALL, Side.SELL, 100, 0.03),
    ]
    summary = summarize_payoff(legs)
    assert summary.max_profit != "inf"
    assert summary.max_loss != "inf"
    assert math.isclose(summary.max_loss, 0.05, rel_tol=1e-9)  # net debit, worst case both worthless
    # profit peaks exactly at the upper strike under inverse settlement
    assert math.isclose(pnl_at(legs, 100), summary.max_profit, rel_tol=1e-9)
    assert pnl_at(legs, 1_000_000) < pnl_at(legs, 100)


def test_iron_condor_unbounded_loss_driven_by_put_wing():
    legs = [
        leg(InstrumentType.PUT, Side.BUY, 80, 0.005),
        leg(InstrumentType.PUT, Side.SELL, 90, 0.015),
        leg(InstrumentType.CALL, Side.SELL, 110, 0.015),
        leg(InstrumentType.CALL, Side.BUY, 120, 0.005),
    ]
    summary = summarize_payoff(legs)
    assert math.isclose(summary.max_profit, 0.02, rel_tol=1e-9)
    assert summary.max_loss == "inf"


def test_empty_legs_returns_zero():
    summary = summarize_payoff([])
    assert summary.max_profit == 0.0
    assert summary.max_loss == 0.0
    assert summary.break_evens == []


def test_guaranteed_profit_combination_clamps_max_loss_to_zero():
    """A short call sold for more than the maximum possible payoff (bounded
    at 1 under coin settlement) can never lose money at any price - the
    computed 'loss' candidates all come back negative (i.e. profit), and
    summarize_payoff must clamp that to 0.0 rather than reporting a
    nonsensical negative max_loss."""
    legs = [leg(InstrumentType.CALL, Side.SELL, 100, 1.5)]  # premium > max possible payoff of 1.0
    summary = summarize_payoff(legs)
    assert summary.max_loss == 0.0
