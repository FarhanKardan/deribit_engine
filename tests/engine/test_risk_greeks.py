import pytest

from conftest import FIXTURE_EXPIRY, make_chain, make_expiry, make_strike
from engine.portfolio import Position, PositionLeg
from engine.risk.greeks import compute_portfolio_greeks, opportunity_greeks


def position(*legs, expiry=None):
    return Position(
        position_id="p",
        strategy_type="TEST",
        currency="BTC",
        expiry_yyyymmdd=expiry or FIXTURE_EXPIRY,
        legs=list(legs),
        opened_at="2026-01-01T00:00:00+00:00",
    )


def leg(leg_type, side, strike, volume=1.0):
    return PositionLeg(
        leg_type=leg_type, side=side, strike=strike, contract_name=f"{strike}-{leg_type}", entry_price=0.02, volume=volume
    )


def chain_with(strike_price, **greek_kwargs):
    strike = make_strike(strike_price, call_bid=0.02, call_ask=0.025, put_bid=0.02, put_ask=0.025, **greek_kwargs)
    return make_chain("BTC", 65000.0, [make_expiry(FIXTURE_EXPIRY, [strike])])


def test_short_put_contributes_positive_delta():
    """Selling a put is a bullish position, so a negative leg delta has to
    aggregate to positive portfolio delta - getting this sign backwards
    would invert the meaning of every exposure limit."""
    chain = chain_with(60000, put_delta=-0.15)
    greeks = compute_portfolio_greeks([position(leg("PUT", "SELL", 60000))], chain)
    assert greeks.delta == pytest.approx(0.15)


def test_long_put_contributes_negative_delta():
    chain = chain_with(60000, put_delta=-0.15)
    greeks = compute_portfolio_greeks([position(leg("PUT", "BUY", 60000))], chain)
    assert greeks.delta == pytest.approx(-0.15)


def test_delta_scales_with_contract_count():
    chain = chain_with(60000, put_delta=-0.20)
    greeks = compute_portfolio_greeks([position(leg("PUT", "SELL", 60000, volume=3.0))], chain)
    assert greeks.delta == pytest.approx(0.60)


def test_opposing_legs_net_off():
    chain = chain_with(65000, call_delta=0.50, put_delta=-0.50)
    combined = position(leg("CALL", "BUY", 65000), leg("PUT", "BUY", 65000))
    greeks = compute_portfolio_greeks([combined], chain)
    assert greeks.delta == pytest.approx(0.0)
    assert greeks.legs_priced == 2


def test_greeks_across_multiple_positions_accumulate():
    chain = chain_with(60000, put_delta=-0.10)
    positions = [position(leg("PUT", "SELL", 60000)) for _ in range(4)]
    greeks = compute_portfolio_greeks(positions, chain)
    assert greeks.delta == pytest.approx(0.40)


def test_unquoted_strike_counts_as_unpriced_not_zero():
    """A leg the chain no longer quotes is genuinely unknown exposure.
    Silently scoring it as flat would make a stale book look risk-free."""
    chain = chain_with(60000, put_delta=-0.15)
    greeks = compute_portfolio_greeks([position(leg("PUT", "SELL", 99999))], chain)
    assert greeks.legs_unpriced == 1
    assert greeks.legs_priced == 0
    assert greeks.is_complete is False


def test_missing_expiry_counts_as_unpriced():
    chain = chain_with(60000, put_delta=-0.15)
    greeks = compute_portfolio_greeks([position(leg("PUT", "SELL", 60000), expiry="20991231")], chain)
    assert greeks.legs_unpriced == 1


def test_leg_with_no_delta_quoted_is_unpriced():
    chain = chain_with(60000)  # no greeks on the strike at all
    greeks = compute_portfolio_greeks([position(leg("PUT", "SELL", 60000))], chain)
    assert greeks.legs_unpriced == 1


def test_empty_book_is_flat_and_complete():
    greeks = compute_portfolio_greeks([], chain_with(60000, put_delta=-0.1))
    assert greeks.delta == 0.0
    assert greeks.is_complete is True


def test_opportunity_greeks_scale_with_size(sample_expiry):
    from engine.strategy_base import StrategyConfig, StrategyContext, build_opportunity, mk_option_leg
    from engine.types import InstrumentType, Side, StrategyType

    ctx = StrategyContext(
        currency="BTC", expiry_yyyymmdd=FIXTURE_EXPIRY, remaining_days_to_expiry=30, underlying_price=65000.0
    )
    strike = next(s for s in sample_expiry.strikes if s.strike == 62000)
    option_leg = mk_option_leg(
        strike=strike, leg_type=InstrumentType.PUT, side=Side.SELL, config=StrategyConfig(min_required_volume=0.01)
    )
    opp = build_opportunity(strategy_type=StrategyType.SHORT_PUT, legs=[option_leg], ctx=ctx)

    one = opportunity_greeks(opp, contracts=1.0)
    three = opportunity_greeks(opp, contracts=3.0)
    assert three.delta == pytest.approx(one.delta * 3)
    assert one.delta > 0  # short put -> long delta


def test_greeks_as_dict_rounds():
    from engine.risk.greeks import PortfolioGreeks

    d = PortfolioGreeks(delta=0.123456789, vega=1.23456789).as_dict()
    assert d["delta"] == 0.123457
    assert d["legs_unpriced"] == 0
