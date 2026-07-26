import pytest

from engine.strategies import ALL_STRATEGY_CLASSES
from engine.strategy_base import StrategyConfig, StrategyContext
from engine.strategies.bull_call_spread import BullCallSpreadStrategy
from engine.strategies.bull_put_spread import BullPutSpreadStrategy
from engine.strategies.iron_butterfly import IronButterflyStrategy
from engine.strategies.iron_condor import IronCondorStrategy
from engine.strategies.short_put import ShortPutStrategy
from engine.strategies.straddle import StraddleStrategy
from engine.strategies.strangle import StrangleStrategy
from engine.types import InstrumentType, Side, StrategyType


def make_ctx(underlying_price=65000.0):
    return StrategyContext(
        currency="BTC", expiry_yyyymmdd="20260101", remaining_days_to_expiry=30, underlying_price=underlying_price
    )


def test_every_registered_strategy_runs_without_error(sample_expiry):
    ctx = make_ctx()
    config = StrategyConfig(min_required_volume=0.01)
    for cls in ALL_STRATEGY_CLASSES:
        strategy = cls()
        opportunities = strategy.find_opportunities(ctx=ctx, expiry=sample_expiry, config=config)
        assert isinstance(opportunities, list)
        for opp in opportunities:
            assert opp.strategy_type == strategy.type
            assert opp.legs, f"{cls.__name__} produced an opportunity with no legs"


def test_short_put_sells_a_put_at_every_strike(sample_expiry):
    ctx = make_ctx()
    config = StrategyConfig(min_required_volume=0.01)
    opps = ShortPutStrategy().find_opportunities(ctx=ctx, expiry=sample_expiry, config=config)
    put_strikes_with_bid = {s.strike for s in sample_expiry.strikes if s.puts_bid_coin}
    assert {o.legs[0].strike for o in opps} == put_strikes_with_bid
    for opp in opps:
        assert opp.legs[0].side == Side.SELL
        assert opp.legs[0].leg_type == InstrumentType.PUT
        assert opp.net_credit == opp.legs[0].execution_price


def test_bull_call_spread_orders_legs_correctly(sample_expiry):
    ctx = make_ctx()
    config = StrategyConfig(min_required_volume=0.01)
    opps = BullCallSpreadStrategy().find_opportunities(ctx=ctx, expiry=sample_expiry, config=config)
    assert opps
    for opp in opps:
        long_leg, short_leg = opp.legs
        assert long_leg.side == Side.BUY and short_leg.side == Side.SELL
        assert long_leg.strike < short_leg.strike
        assert opp.net_debit is not None and opp.net_credit is None


def test_bull_put_spread_is_a_credit_strategy(sample_expiry):
    ctx = make_ctx()
    config = StrategyConfig(min_required_volume=0.01)
    opps = BullPutSpreadStrategy().find_opportunities(ctx=ctx, expiry=sample_expiry, config=config)
    assert opps
    for opp in opps:
        assert opp.net_credit is not None and opp.net_debit is None
        assert opp.max_loss == "inf"  # see test_payoff.py for why


def test_straddle_requires_both_call_and_put_at_strike(sample_expiry):
    ctx = make_ctx()
    config = StrategyConfig(min_required_volume=0.01)
    opps = StraddleStrategy().find_opportunities(ctx=ctx, expiry=sample_expiry, config=config)
    # only strike 65000 in the fixture has both a call and a put quoted
    assert len(opps) == 1
    assert opps[0].strike_prices == [65000.0]


def test_strangle_requires_put_below_and_call_above_spot(sample_expiry):
    ctx = make_ctx(underlying_price=65000.0)
    config = StrategyConfig(min_required_volume=0.01)
    opps = StrangleStrategy().find_opportunities(ctx=ctx, expiry=sample_expiry, config=config)
    for opp in opps:
        put_leg, call_leg = opp.legs
        assert put_leg.strike < 65000.0 < call_leg.strike


def test_iron_condor_requires_four_ordered_strikes_around_spot(sample_expiry):
    ctx = make_ctx()
    config = StrategyConfig(min_required_volume=0.01)
    opps = IronCondorStrategy().find_opportunities(ctx=ctx, expiry=sample_expiry, config=config)
    assert opps
    for opp in opps:
        k1, k2, k3, k4 = [leg.strike for leg in opp.legs]
        assert k1 < k2 < ctx.underlying_price < k3 < k4


def test_iron_butterfly_centers_on_nearest_strike_to_spot(sample_expiry):
    ctx = make_ctx(underlying_price=65100.0)  # nearest strike in fixture is 65000
    config = StrategyConfig(min_required_volume=0.01)
    opps = IronButterflyStrategy().find_opportunities(ctx=ctx, expiry=sample_expiry, config=config)
    assert opps
    for opp in opps:
        _, short_put, short_call, _ = opp.legs
        assert short_put.strike == short_call.strike == 65000.0


def test_min_required_volume_filters_out_illiquid_legs(sample_expiry):
    ctx = make_ctx()
    strict_config = StrategyConfig(min_required_volume=100.0)  # fixture legs only have size=1.0
    opps = ShortPutStrategy().find_opportunities(ctx=ctx, expiry=sample_expiry, config=strict_config)
    assert opps == []
