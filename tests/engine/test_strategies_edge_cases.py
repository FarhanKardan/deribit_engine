"""
Covers the LegNotExecutable/no-candidate branches in multi-leg strategies
that the happy-path fixture in conftest.py never exercises (every leg there
is cleanly quoted).
"""

from conftest import make_expiry, make_strike
from engine.strategies.iron_butterfly import IronButterflyStrategy, _choose_center_strike
from engine.strategies.iron_condor import IronCondorStrategy
from engine.strategies.short_straddle import ShortStraddleStrategy
from engine.strategies.short_strangle import ShortStrangleStrategy
from engine.strategies.straddle import StraddleStrategy
from engine.strategies.strangle import StrangleStrategy
from engine.strategy_base import StrategyConfig, StrategyContext


def ctx(underlying_price=65000.0):
    return StrategyContext(currency="BTC", expiry_yyyymmdd="20260101", remaining_days_to_expiry=30, underlying_price=underlying_price)


def test_straddle_skips_strike_with_crossed_call_book():
    # both legs "present" (names exist), but the call side is crossed -> LegNotExecutable -> skipped
    strike = make_strike(65000, call_bid=0.03, call_ask=0.02, put_bid=0.02, put_ask=0.025)
    expiry = make_expiry("20260101", [strike])
    opps = StraddleStrategy().find_opportunities(ctx=ctx(), expiry=expiry, config=StrategyConfig())
    assert opps == []


def test_short_straddle_skips_strike_with_crossed_put_book():
    strike = make_strike(65000, call_bid=0.02, call_ask=0.025, put_bid=0.03, put_ask=0.02)
    expiry = make_expiry("20260101", [strike])
    opps = ShortStraddleStrategy().find_opportunities(ctx=ctx(), expiry=expiry, config=StrategyConfig())
    assert opps == []


def test_strangle_skips_pair_with_crossed_leg():
    put_strike = make_strike(60000, put_bid=0.05, put_ask=0.02)  # crossed
    call_strike = make_strike(70000, call_bid=0.01, call_ask=0.012)
    expiry = make_expiry("20260101", [put_strike, call_strike])
    opps = StrangleStrategy().find_opportunities(ctx=ctx(), expiry=expiry, config=StrategyConfig())
    assert opps == []


def test_short_strangle_skips_pair_with_crossed_leg():
    put_strike = make_strike(60000, put_bid=0.02, put_ask=0.025)
    call_strike = make_strike(70000, call_bid=0.02, call_ask=0.01)  # crossed
    expiry = make_expiry("20260101", [put_strike, call_strike])
    opps = ShortStrangleStrategy().find_opportunities(ctx=ctx(), expiry=expiry, config=StrategyConfig())
    assert opps == []


def test_iron_condor_skips_quadruple_with_one_bad_leg():
    strikes = [
        make_strike(55000, put_bid=0.002, put_ask=0.003),
        make_strike(60000, put_bid=0.05, put_ask=0.02),  # crossed - breaks every quadruple using it
        make_strike(70000, call_bid=0.006, call_ask=0.008),
        make_strike(75000, call_bid=0.002, call_ask=0.003),
    ]
    expiry = make_expiry("20260101", strikes)
    opps = IronCondorStrategy().find_opportunities(ctx=ctx(), expiry=expiry, config=StrategyConfig())
    assert opps == []  # every combination touching the crossed strike is rejected


def test_choose_center_strike_returns_none_without_a_full_strike():
    strikes = [make_strike(60000, put_bid=0.01, put_ask=0.012), make_strike(70000, call_bid=0.01, call_ask=0.012)]
    assert _choose_center_strike(strikes, underlying_price=65000.0) is None


def test_iron_butterfly_returns_empty_when_no_center_strike_available():
    strikes = [make_strike(60000, put_bid=0.01, put_ask=0.012), make_strike(70000, call_bid=0.01, call_ask=0.012)]
    expiry = make_expiry("20260101", strikes)
    opps = IronButterflyStrategy().find_opportunities(ctx=ctx(), expiry=expiry, config=StrategyConfig())
    assert opps == []


def test_iron_butterfly_skips_wing_combo_with_bad_leg():
    strikes = [
        make_strike(60000, put_bid=0.05, put_ask=0.02),  # crossed lower wing
        make_strike(65000, call_bid=0.02, call_ask=0.025, put_bid=0.02, put_ask=0.025),  # valid center
        make_strike(70000, call_bid=0.01, call_ask=0.012),
    ]
    expiry = make_expiry("20260101", strikes)
    opps = IronButterflyStrategy().find_opportunities(ctx=ctx(), expiry=expiry, config=StrategyConfig())
    assert opps == []
