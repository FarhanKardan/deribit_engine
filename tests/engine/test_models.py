from engine.strategy_base import StrategyConfig, StrategyContext, build_opportunity, mk_option_leg
from engine.types import InstrumentType, Side, StrategyType


def make_ctx(underlying_price=65000.0):
    return StrategyContext(
        currency="BTC", expiry_yyyymmdd="20260101", remaining_days_to_expiry=30, underlying_price=underlying_price
    )


def test_percent_fields_use_margin_for_credit_strategy(sample_expiry):
    ctx = make_ctx()
    config = StrategyConfig(min_required_volume=0.01)
    strike = next(s for s in sample_expiry.strikes if s.strike == 65000)
    leg = mk_option_leg(strike=strike, leg_type=InstrumentType.PUT, side=Side.SELL, config=config)
    opp = build_opportunity(strategy_type=StrategyType.SHORT_PUT, legs=[leg], ctx=ctx)

    assert opp.margin_estimate is not None
    assert opp.max_profit_percent is not None
    assert opp.max_profit_percent == (opp.max_profit / opp.margin_estimate) * 100


def test_percent_fields_fall_back_to_net_debit_for_pure_long_strategy(sample_expiry):
    ctx = make_ctx()
    config = StrategyConfig(min_required_volume=0.01)
    strike = next(s for s in sample_expiry.strikes if s.strike == 68000)
    leg = mk_option_leg(strike=strike, leg_type=InstrumentType.CALL, side=Side.BUY, config=config)
    opp = build_opportunity(strategy_type=StrategyType.LONG_CALL, legs=[leg], ctx=ctx)

    # a pure-BUY leg needs no margin beyond the premium already paid, which
    # is a real value (0.0) - not "unknown". Percent fields must still fall
    # back to net_debit as the capital base, since margin_estimate is falsy.
    assert opp.margin_estimate == 0.0
    assert opp.net_debit is not None
    assert opp.max_profit_percent is not None
    assert opp.max_loss_percent == 100.0  # max_loss == net_debit for a long option
