import pytest

from conftest import make_strike
from engine.strategy_base import LegNotExecutable, StrategyConfig, mk_option_leg, nearest_strikes
from engine.types import InstrumentType, Side


def test_crossed_book_is_rejected():
    """bid >= ask never happens on a real order book - it's bad/stale data,
    and must not be silently treated as executable."""
    strike = make_strike(65000, put_bid=0.030, put_ask=0.025)  # crossed: bid > ask
    config = StrategyConfig(min_required_volume=0.01, max_bid_ask_spread_pct=None)
    with pytest.raises(LegNotExecutable, match="crossed"):
        mk_option_leg(strike=strike, leg_type=InstrumentType.PUT, side=Side.SELL, config=config)


def test_locked_book_is_rejected():
    strike = make_strike(65000, put_bid=0.025, put_ask=0.025)  # locked: bid == ask
    config = StrategyConfig(min_required_volume=0.01, max_bid_ask_spread_pct=None)
    with pytest.raises(LegNotExecutable, match="crossed"):
        mk_option_leg(strike=strike, leg_type=InstrumentType.PUT, side=Side.SELL, config=config)


def test_wide_spread_rejected_when_configured():
    strike = make_strike(65000, put_bid=0.010, put_ask=0.030)  # 100% of mid
    config = StrategyConfig(min_required_volume=0.01, max_bid_ask_spread_pct=0.5)
    with pytest.raises(LegNotExecutable, match="spread too wide"):
        mk_option_leg(strike=strike, leg_type=InstrumentType.PUT, side=Side.SELL, config=config)


def test_wide_spread_allowed_when_check_disabled():
    strike = make_strike(65000, put_bid=0.010, put_ask=0.030)
    config = StrategyConfig(min_required_volume=0.01, max_bid_ask_spread_pct=None)
    leg = mk_option_leg(strike=strike, leg_type=InstrumentType.PUT, side=Side.SELL, config=config)
    assert leg.execution_price == 0.010


def test_nearest_strikes_bounds_and_orders_by_distance():
    strikes = [make_strike(k) for k in (50000, 60000, 65000, 70000, 90000)]
    nearest = nearest_strikes(strikes, underlying_price=64000, limit=3)
    assert [s.strike for s in nearest] == [60000, 65000, 70000]  # closest 3, re-sorted ascending


def test_nearest_strikes_no_limit_returns_all_sorted():
    strikes = [make_strike(k) for k in (70000, 50000, 65000)]
    result = nearest_strikes(strikes, underlying_price=60000, limit=None)
    assert [s.strike for s in result] == [50000, 65000, 70000]


def test_no_liquidity_raises():
    strike = make_strike(65000, put_bid=0.02, put_ask=0.025)
    strike.puts_bid_amount = 0  # priced but zero size
    config = StrategyConfig(min_required_volume=0.01)
    with pytest.raises(LegNotExecutable, match="liquidity"):
        mk_option_leg(strike=strike, leg_type=InstrumentType.PUT, side=Side.SELL, config=config)


def test_volume_below_minimum_raises():
    strike = make_strike(65000, put_bid=0.02, put_ask=0.025, size=0.05)
    config = StrategyConfig(min_required_volume=1.0)
    with pytest.raises(LegNotExecutable, match="min_required_volume"):
        mk_option_leg(strike=strike, leg_type=InstrumentType.PUT, side=Side.SELL, config=config)


def test_missing_contract_raises():
    strike = make_strike(65000)  # neither side quoted at all
    config = StrategyConfig(min_required_volume=0.01)
    with pytest.raises(LegNotExecutable, match="No .* contract"):
        mk_option_leg(strike=strike, leg_type=InstrumentType.PUT, side=Side.SELL, config=config)


def test_missing_price_on_requested_side_raises():
    # contract exists (ask quoted) but the SELL side (bid) has no price
    strike = make_strike(65000, put_ask=0.03)
    config = StrategyConfig(min_required_volume=0.01)
    with pytest.raises(LegNotExecutable, match="No usable"):
        mk_option_leg(strike=strike, leg_type=InstrumentType.PUT, side=Side.SELL, config=config)


def test_spread_too_wide_direct_edge_cases():
    from engine.strategy_base import _spread_too_wide

    assert _spread_too_wide(None, 0.03, 0.5) is False  # missing bid
    assert _spread_too_wide(0.02, 0.03, None) is False  # check disabled
    assert _spread_too_wide(0.0, 0.03, 0.5) is False  # non-positive bid
    assert _spread_too_wide(0.02, 0.03, 0.5) is False  # (0.03-0.02)/0.025 = 40% < 50%
    assert _spread_too_wide(0.01, 0.03, 0.5) is True  # (0.03-0.01)/0.02 = 100% >= 50%
