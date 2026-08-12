"""
Box spreads.

The tests that matter most here are the negative ones. A box is a bond, so a
strategy that filters on profit rather than on rate will find "arbitrage"
everywhere - 210 of them on the live BTC chain - and every one of those is a
guaranteed small loss once eight legs of commission are paid.
"""

import pytest

from engine.strategies import LongBoxStrategy, ShortBoxStrategy
from engine.strategy_base import StrategyConfig, StrategyContext
from engine.types import StrategyType

from conftest import FIXTURE_DTE, FIXTURE_EXPIRY, make_expiry, make_strike

SPOT = 64_000.0
K1, K2 = 60_000.0, 70_000.0
WIDTH = K2 - K1


def build_expiry(*, c1_bid, c1_ask, c2_bid, c2_ask, p1_bid, p1_ask, p2_bid, p2_ask, size=5.0):
    return make_expiry(
        FIXTURE_EXPIRY,
        [
            make_strike(K1, call_bid=c1_bid, call_ask=c1_ask, put_bid=p1_bid, put_ask=p1_ask, size=size),
            make_strike(K2, call_bid=c2_bid, call_ask=c2_ask, put_bid=p2_bid, put_ask=p2_ask, size=size),
        ]
    )


def ctx(spot=SPOT, dte=FIXTURE_DTE):
    # forward slightly above spot, as it is in reality
    return StrategyContext("BTC", FIXTURE_EXPIRY, dte, spot * 1.01, spot)


def cfg(**kw):
    base = {"max_strikes_per_side": None, "min_required_volume": 0.1}
    base.update(kw)
    return StrategyConfig(**base)


SOLD = 0.001
"""Quote for the two legs a long box sells. Non-zero and comfortably inside
the spread guards - a bid equal to its ask reads as a crossed book, which
mk_option_leg rejects as bad data."""


def quotes_for_net_premium(debit_coin: float):
    """Quotes whose long box costs exactly `debit_coin` per contract.

    A long box pays the ask on the two legs it buys and receives the bid on
    the two it sells, so:  debit = 2*bought_ask - 2*SOLD  =>  ask = debit/2 + SOLD.
    Each bid sits just under its ask so no leg looks crossed or too wide."""
    bought = debit_coin / 2 + SOLD
    return {
        "c1_bid": bought * 0.98, "c1_ask": bought,      # BUY call K1  -> pays ask
        "c2_bid": SOLD, "c2_ask": SOLD * 1.02,          # SELL call K2 -> gets bid
        "p2_bid": bought * 0.98, "p2_ask": bought,      # BUY put K2
        "p1_bid": SOLD, "p1_ask": SOLD * 1.02,          # SELL put K1
    }


def quotes_for_short_box_credit(credit_coin: float):
    """Quotes whose SHORT box receives exactly `credit_coin` per contract.

    The short box sells the low call and high put (taking their bids) and buys
    the other two (paying their asks), so the sides are mirrored relative to
    quotes_for_net_premium."""
    sold = credit_coin / 2 + SOLD
    return {
        "c1_bid": sold, "c1_ask": sold * 1.02,          # SELL call K1 -> gets bid
        "c2_bid": SOLD * 0.98, "c2_ask": SOLD,          # BUY call K2  -> pays ask
        "p2_bid": sold, "p2_ask": sold * 1.02,          # SELL put K2
        "p1_bid": SOLD * 0.98, "p1_ask": SOLD,          # BUY put K1
    }


def box_priced_to_yield(target_apy: float, years: float, spot: float = SPOT):
    """Quotes whose long box implies exactly `target_apy` BEFORE commission.

    Solving backwards from the rate keeps the tests honest about what is being
    asserted, rather than hand-tuning premiums until something passes. The rate
    the strategy reports will be lower, because it is net of fees - see
    test_commission_is_a_large_drag_on_a_short_dated_box for how much."""
    usd_cost = WIDTH / ((1 + target_apy) ** years)
    return quotes_for_net_premium(usd_cost / spot)


def net_apy(quotes, *, short=False, context=None):
    """The rate the strategy actually computes for these quotes, fees included.

    Tests assert against bars either side of this rather than against a
    hardcoded number, so they stay meaningful if the fee schedule changes."""
    strat = ShortBoxStrategy() if short else LongBoxStrategy()
    permissive = cfg(min_lend_apy=-10.0, max_borrow_apy=10.0)
    found = strat.find_opportunities(
        ctx=context or ctx(), expiry=build_expiry(**quotes), config=permissive
    )
    return found[0].implied_apy if found else None


# ---- long box (lending) ------------------------------------------------


def test_a_richly_yielding_box_is_found():
    quotes = box_priced_to_yield(0.30, FIXTURE_DTE / 365)
    found = LongBoxStrategy().find_opportunities(
        ctx=ctx(), expiry=build_expiry(**quotes), config=cfg(min_lend_apy=0.06)
    )
    assert len(found) == 1
    assert found[0].strategy_type is StrategyType.LONG_BOX
    assert found[0].implied_apy > 0.06


def test_commission_is_a_large_drag_on_a_short_dated_box():
    """Eight legs of commission against a 30-day tenor is not a rounding
    error: a box priced to yield 30% gross reports about 14% net. The shorter
    the tenor the worse it gets, because the same flat fee is annualized over
    less time - which is exactly why fees belong inside the rate calculation
    rather than as an afterthought."""
    gross = 0.30
    net = net_apy(box_priced_to_yield(gross, FIXTURE_DTE / 365))
    assert net < gross / 2


def test_a_box_yielding_below_the_bar_is_skipped():
    """The live case: the best real box on BTC implies about 2.4% APY, and a
    6% bar must decline it however 'profitable' it looks."""
    quotes = box_priced_to_yield(0.024, FIXTURE_DTE / 365)
    assert LongBoxStrategy().find_opportunities(
        ctx=ctx(), expiry=build_expiry(**quotes), config=cfg(min_lend_apy=0.06)
    ) == []


def test_the_bar_is_what_decides_and_nothing_else():
    """One set of quotes, two thresholds either side of the rate they imply.
    Taken together with the test above, this pins that the filter is the rate
    and not some proxy for it."""
    quotes = box_priced_to_yield(0.30, FIXTURE_DTE / 365)
    rate = net_apy(quotes)

    above = LongBoxStrategy().find_opportunities(
        ctx=ctx(), expiry=build_expiry(**quotes), config=cfg(min_lend_apy=rate + 0.01)
    )
    below = LongBoxStrategy().find_opportunities(
        ctx=ctx(), expiry=build_expiry(**quotes), config=cfg(min_lend_apy=rate - 0.01)
    )
    assert above == []
    assert len(below) == 1


def test_a_box_costing_more_than_it_pays_is_never_lending():
    """Paying $11,000 for a $10,000 payoff is a guaranteed loss, not a low
    yield - it must be rejected at any threshold, including zero."""
    expiry = build_expiry(**quotes_for_net_premium(11_000.0 / SPOT))
    assert LongBoxStrategy().find_opportunities(ctx=ctx(), expiry=expiry, config=cfg(min_lend_apy=0.0)) == []


def test_fees_can_push_a_marginal_box_below_the_bar():
    """A box yielding fractionally over the threshold gross should fail net.
    This is the whole reason fees are in the strategy rather than bolted on
    afterwards."""
    years = FIXTURE_DTE / 365
    expiry = build_expiry(**box_priced_to_yield(0.0605, years))
    found = LongBoxStrategy().find_opportunities(ctx=ctx(), expiry=expiry, config=cfg(min_lend_apy=0.06))
    assert found == [], "commission should have taken this under the bar"


# ---- short box (borrowing) ---------------------------------------------


def test_cheap_borrowing_is_found():
    """Receive nearly the full width now against owing the width later."""
    quotes = quotes_for_short_box_credit((WIDTH * 0.995) / SPOT)
    rate = net_apy(quotes, short=True)
    found = ShortBoxStrategy().find_opportunities(
        ctx=ctx(), expiry=build_expiry(**quotes), config=cfg(max_borrow_apy=rate + 0.01)
    )
    assert len(found) == 1
    assert found[0].strategy_type is StrategyType.SHORT_BOX


def test_expensive_borrowing_is_skipped():
    # receive only 80% of what you will owe
    expiry = build_expiry(**quotes_for_short_box_credit((WIDTH * 0.80) / SPOT))
    assert ShortBoxStrategy().find_opportunities(ctx=ctx(), expiry=expiry, config=cfg(max_borrow_apy=0.10)) == []


# ---- structure ---------------------------------------------------------


def test_the_four_legs_are_the_textbook_box():
    years = FIXTURE_DTE / 365
    expiry = build_expiry(**box_priced_to_yield(0.30, years))
    (opp,) = LongBoxStrategy().find_opportunities(ctx=ctx(), expiry=expiry, config=cfg(min_lend_apy=0.06))
    shape = {(leg.leg_type.value, leg.side.value, leg.strike) for leg in opp.legs}
    assert shape == {
        ("CALL", "BUY", K1), ("CALL", "SELL", K2),
        ("PUT", "BUY", K2), ("PUT", "SELL", K1),
    }


def test_short_box_is_the_exact_mirror():
    quotes = quotes_for_short_box_credit((WIDTH * 0.995) / SPOT)
    (opp,) = ShortBoxStrategy().find_opportunities(
        ctx=ctx(), expiry=build_expiry(**quotes),
        config=cfg(max_borrow_apy=net_apy(quotes, short=True) + 0.01),
    )
    shape = {(leg.leg_type.value, leg.side.value, leg.strike) for leg in opp.legs}
    assert shape == {
        ("CALL", "SELL", K1), ("CALL", "BUY", K2),
        ("PUT", "SELL", K2), ("PUT", "BUY", K1),
    }


def test_every_opportunity_carries_its_fee_and_settlement():
    years = FIXTURE_DTE / 365
    expiry = build_expiry(**box_priced_to_yield(0.30, years))
    (opp,) = LongBoxStrategy().find_opportunities(ctx=ctx(), expiry=expiry, config=cfg(min_lend_apy=0.06))
    assert opp.fees_estimate > 0
    assert opp.settlement == "INVERSE"
    assert opp.settlement_currency == "BTC"


def test_an_expiry_with_no_tenor_yields_nothing():
    """Annualizing over zero days is a division by zero dressed as an
    opportunity."""
    years_expiry = build_expiry(**box_priced_to_yield(0.30, FIXTURE_DTE / 365))
    assert LongBoxStrategy().find_opportunities(
        ctx=ctx(dte=0), expiry=years_expiry, config=cfg(min_lend_apy=0.06)
    ) == []


def test_a_missing_leg_disqualifies_the_box():
    expiry = make_expiry(FIXTURE_EXPIRY, [
        make_strike(K1, call_bid=0.05, call_ask=0.05, put_bid=0.0001, put_ask=0.0001, size=5.0),
        make_strike(K2, call_bid=0.0001, call_ask=0.0001, size=5.0),   # no put quotes
    ])
    assert LongBoxStrategy().find_opportunities(ctx=ctx(), expiry=expiry, config=cfg(min_lend_apy=0.0)) == []
