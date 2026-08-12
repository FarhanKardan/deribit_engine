"""
Fees, settlement regimes, and the implied-rate math behind the box spreads.

The through-line here is that a fee-blind or forward-priced engine does not
merely mis-report - it manufactures arbitrage that is not there. Both bugs
were observed live and both are pinned below.
"""

import pytest

from engine.fees import DEFAULT_SCHEDULE, FeeSchedule
from engine.financing import box_financing, implied_apy
from engine.settlement import (
    BTC_INVERSE,
    BTC_USDC,
    Market,
    Settlement,
    call_payoff,
    market_for,
    market_from_instrument,
    put_payoff,
)

SPOT = 64_500.0


# ---- settlement --------------------------------------------------------


def test_inverse_call_pays_in_coin():
    # 1 BTC of upside at S=80k on a 60k call = 20000/80000 = 0.25 BTC
    assert call_payoff(60_000, 80_000, Settlement.INVERSE) == pytest.approx(0.25)


def test_linear_call_pays_the_dollar_intrinsic():
    assert call_payoff(60_000, 80_000, Settlement.LINEAR) == pytest.approx(20_000)


def test_the_two_regimes_agree_once_converted_to_dollars():
    """Same economics, different denomination - the coin payoff times the
    settlement price is the dollar payoff."""
    inverse = call_payoff(60_000, 80_000, Settlement.INVERSE)
    linear = call_payoff(60_000, 80_000, Settlement.LINEAR)
    assert inverse * 80_000 == pytest.approx(linear)


def test_inverse_put_is_unbounded_as_the_coin_approaches_zero():
    """K/S - 1 grows without limit. This is the reason a short put has
    unbounded coin loss on Deribit where its linear equivalent caps at K."""
    assert put_payoff(60_000, 1.0, Settlement.INVERSE) > 10_000
    assert put_payoff(60_000, 0.0, Settlement.INVERSE) == float("inf")


def test_linear_put_is_capped_at_the_strike():
    assert put_payoff(60_000, 0.0, Settlement.LINEAR) == pytest.approx(60_000)


def test_out_of_the_money_pays_nothing_either_way():
    for s in (Settlement.INVERSE, Settlement.LINEAR):
        assert call_payoff(60_000, 50_000, s) == 0.0
        assert put_payoff(50_000, 60_000, s) == 0.0


# ---- market resolution -------------------------------------------------


def test_usdt_is_rejected_with_the_reason_and_the_alternative():
    """Deribit lists no USDT options at all - checked live, `currency=USDT,
    kind=option` is empty while USDC has 2624. Silently substituting would
    trade a market the user did not ask for, so this raises and names USDC."""
    with pytest.raises(ValueError, match="USDC"):
        market_for("BTC_USDT")


def test_unknown_market_raises_rather_than_guessing():
    with pytest.raises(ValueError, match="Unknown market"):
        market_for("DOGE_MOON")


def test_known_markets_resolve():
    assert market_for("BTC").settlement is Settlement.INVERSE
    assert market_for("btc_usdc").settlement is Settlement.LINEAR


def test_instrument_prefix_matches_deribit_naming():
    assert BTC_INVERSE.instrument_prefix == "BTC"
    assert BTC_USDC.instrument_prefix == "BTC_USDC"


def test_market_built_from_an_api_row_classifies_by_settlement_vs_base():
    linear = market_from_instrument(
        {"base_currency": "BTC", "settlement_currency": "USDC", "contract_size": 1.0,
         "min_trade_amount": 0.01, "tick_size": 5.0}
    )
    assert linear.settlement is Settlement.LINEAR
    inverse = market_from_instrument(
        {"base_currency": "BTC", "settlement_currency": "BTC", "contract_size": 1.0,
         "min_trade_amount": 0.1, "tick_size": 0.0001}
    )
    assert inverse.settlement is Settlement.INVERSE


# ---- fees --------------------------------------------------------------


def test_option_fee_is_the_flat_rate_on_a_normally_priced_option():
    fee = DEFAULT_SCHEDULE.option_fee(premium=0.02, market=BTC_INVERSE, index_price=SPOT)
    assert fee == pytest.approx(0.0003)


def test_option_fee_caps_at_an_eighth_of_a_cheap_premium():
    """Without the cap, a 0.0005-BTC far-OTM option would pay 60% of its own
    price in commission."""
    fee = DEFAULT_SCHEDULE.option_fee(premium=0.0005, market=BTC_INVERSE, index_price=SPOT)
    assert fee == pytest.approx(0.0005 * 0.125)


def test_inverse_and_linear_fees_are_the_same_money():
    """0.0003 means 0.03% of the underlying in both regimes; only the
    denomination differs. If these ever diverge in dollar terms, one of the
    two notional conversions is wrong."""
    inv = DEFAULT_SCHEDULE.option_fee(premium=0.02, market=BTC_INVERSE, index_price=SPOT)
    lin = DEFAULT_SCHEDULE.option_fee(premium=1300.0, market=BTC_USDC, index_price=SPOT)
    assert inv * SPOT == pytest.approx(lin, rel=1e-9)


def test_fees_scale_with_contract_count():
    one = DEFAULT_SCHEDULE.option_fee(premium=0.02, market=BTC_INVERSE, index_price=SPOT)
    ten = DEFAULT_SCHEDULE.option_fee(premium=0.02, market=BTC_INVERSE, index_price=SPOT, contracts=10)
    assert ten == pytest.approx(one * 10)


def test_zero_or_negative_size_costs_nothing():
    assert DEFAULT_SCHEDULE.option_fee(premium=0.02, market=BTC_INVERSE, index_price=SPOT, contracts=0) == 0.0


def test_delivery_fee_is_half_the_trade_rate():
    trade = DEFAULT_SCHEDULE.option_fee(premium=0.02, market=BTC_INVERSE, index_price=SPOT)
    delivery = DEFAULT_SCHEDULE.delivery_fee(premium=0.02, market=BTC_INVERSE, index_price=SPOT)
    assert delivery == pytest.approx(trade / 2)


def test_futures_contract_size_units_differ_between_regimes():
    """The trap this guards: an inverse future's contract_size is DOLLARS
    (BTC-PERPETUAL = $10) while a linear future's is COIN
    (BTC_USDC-PERPETUAL = 0.0001 BTC). Treating either as the other is a
    four-orders-of-magnitude fee error. Both should come to 0.05% of the
    contract's actual dollar notional."""
    inverse_fee_coin = DEFAULT_SCHEDULE.futures_fee(
        market=BTC_INVERSE, index_price=SPOT, futures_contract_size=10.0
    )
    assert inverse_fee_coin * SPOT == pytest.approx(0.0005 * 10.0)

    linear_fee_usdc = DEFAULT_SCHEDULE.futures_fee(
        market=BTC_USDC, index_price=SPOT, futures_contract_size=0.0001
    )
    assert linear_fee_usdc == pytest.approx(0.0005 * 0.0001 * SPOT)


def test_a_custom_schedule_overrides_the_rates():
    maker_rebate = FeeSchedule(option_rate=0.0)
    assert maker_rebate.option_fee(premium=0.02, market=BTC_INVERSE, index_price=SPOT) == 0.0


# ---- implied rate ------------------------------------------------------


def test_implied_apy_of_a_doubling_over_one_year():
    assert implied_apy(100, 200, 1.0) == pytest.approx(1.0)


def test_implied_apy_annualizes_a_partial_year():
    # 1% over a quarter compounds to a bit over 4%
    assert implied_apy(100, 101, 0.25) == pytest.approx(1.01 ** 4 - 1)


def test_sub_daily_tenors_are_not_annualized():
    """A tenth of a percent over an hour annualizes to a meaningless number;
    reporting None is honest, reporting 6000% would rank it top of the book."""
    assert implied_apy(100, 100.1, 1 / 8760) is None


def test_impossible_cash_flows_have_no_rate():
    assert implied_apy(0, 100, 1.0) is None
    assert implied_apy(100, -5, 1.0) is None


# ---- box financing -----------------------------------------------------


def _long_box(width=10_000.0, debit=0.15, years=0.5, spot=SPOT, fees=0.0, inverse=True):
    return box_financing(
        net_premium_settlement_ccy=debit, strike_width=width, years=years,
        spot=spot, is_inverse=inverse, fees_settlement_ccy=fees,
    )


def test_a_long_box_is_lending():
    assert _long_box().is_lending


def test_a_short_box_is_borrowing():
    terms = box_financing(
        net_premium_settlement_ccy=-0.15, strike_width=10_000.0, years=0.5,
        spot=SPOT, is_inverse=True,
    )
    assert not terms.is_lending


def test_inverse_box_converts_the_coin_debit_at_spot():
    terms = _long_box(debit=0.15, spot=SPOT)
    assert terms.usd_today == pytest.approx(0.15 * SPOT)
    assert terms.usd_at_expiry == pytest.approx(10_000.0)


def test_linear_box_needs_no_conversion():
    terms = _long_box(debit=9_500.0, inverse=False)
    assert terms.usd_today == pytest.approx(9_500.0)


def test_fees_lower_the_lending_rate():
    """Commission raises what you pay for the same fixed payoff, so the yield
    must fall. Four legs round-tripped is 8 x 0.0003 = 0.0024 coin."""
    clean = _long_box(fees=0.0)
    costed = _long_box(fees=0.0024)
    assert costed.implied_apy < clean.implied_apy


def test_fees_raise_the_borrowing_rate():
    """Symmetrically: commission shrinks the credit received against the same
    fixed obligation, so borrowing gets more expensive."""
    clean = box_financing(net_premium_settlement_ccy=-0.15, strike_width=10_000.0,
                          years=0.5, spot=SPOT, is_inverse=True)
    costed = box_financing(net_premium_settlement_ccy=-0.15, strike_width=10_000.0,
                           years=0.5, spot=SPOT, is_inverse=True, fees_settlement_ccy=0.0024)
    assert costed.implied_apy > clean.implied_apy


def test_using_a_forward_instead_of_spot_flatters_a_short_box_into_fake_arbitrage():
    """The live bug, pinned.

    A short box on BTC-14AUG26 55000/72000 received 0.2539 coin against a
    $17,000 obligation. Valued at spot ($64,553) that is $16,390 in for
    $17,000 out - expensive borrowing. Valued at the chain's stale far-dated
    forward ($67,126) the same credit looks like $17,043 in for $17,000 out:
    a negative borrow rate, i.e. being paid to take money. The engine found 23
    of these and would have traded them."""
    credit, width, years = -0.2539, 17_000.0, 19 / 365

    at_spot = box_financing(net_premium_settlement_ccy=credit, strike_width=width,
                            years=years, spot=64_553.0, is_inverse=True)
    at_forward = box_financing(net_premium_settlement_ccy=credit, strike_width=width,
                               years=years, spot=67_126.0, is_inverse=True)

    assert at_spot.implied_apy > 0.5, "borrowing at spot is genuinely expensive"
    assert at_forward.implied_apy < 0, "the forward makes it look like free money"


def test_describe_reads_as_a_sentence():
    assert "lend" in _long_box().describe()


# ---- payoff under both regimes -----------------------------------------

from engine.models import ExecutionLeg          # noqa: E402
from engine.payoff import pnl_at, summarize_payoff  # noqa: E402
from engine.types import ExecutionPriceType, InstrumentType, Side  # noqa: E402


def leg(kind, side, strike, price):
    return ExecutionLeg(
        leg_type=kind, side=side, strike=strike, contract_name=f"X-{strike}-{kind.value[0]}",
        execution_price_type=ExecutionPriceType.BID, execution_price=price, execution_volume=1.0,
    )


def test_inverse_short_put_loss_is_unbounded():
    """The defining hazard of coin settlement, and the reason the linear and
    inverse books cannot share one payoff formula."""
    s = summarize_payoff([leg(InstrumentType.PUT, Side.SELL, 60_000, 0.02)], Settlement.INVERSE)
    assert s.max_loss == "inf"


def test_linear_short_put_loss_is_capped_at_strike_minus_premium():
    s = summarize_payoff([leg(InstrumentType.PUT, Side.SELL, 60_000, 1_300.0)], Settlement.LINEAR)
    assert s.max_loss == pytest.approx(58_700.0)
    assert s.max_profit == pytest.approx(1_300.0)


def test_inverse_long_call_profit_is_bounded_by_one_coin():
    """max(S-K,0)/S tends to 1 however far the coin runs - you cannot make
    more than one coin per contract."""
    s = summarize_payoff([leg(InstrumentType.CALL, Side.BUY, 60_000, 0.02)], Settlement.INVERSE)
    assert s.max_profit == pytest.approx(0.98)


def test_linear_long_call_profit_is_unbounded():
    s = summarize_payoff([leg(InstrumentType.CALL, Side.BUY, 60_000, 1_300.0)], Settlement.LINEAR)
    assert s.max_profit == "inf"


def _linear_box(k1=60_000, k2=70_000):
    return [
        leg(InstrumentType.CALL, Side.BUY, k1, 5_000.0),
        leg(InstrumentType.CALL, Side.SELL, k2, 1_000.0),
        leg(InstrumentType.PUT, Side.BUY, k2, 7_000.0),
        leg(InstrumentType.PUT, Side.SELL, k1, 1_500.0),
    ]


@pytest.mark.parametrize("settle_price", [1.0, 40_000, 65_000, 90_000, 500_000])
def test_a_linear_box_pays_the_strike_width_at_every_price(settle_price):
    """The property that makes a box a bond. If this ever varies with the
    settlement price, the payoff engine is not modelling linear settlement."""
    debit = 5_000 - 1_000 + 7_000 - 1_500
    assert pnl_at(_linear_box(), settle_price, Settlement.LINEAR) + debit == pytest.approx(10_000.0)


def test_an_inverse_box_pays_the_width_in_dollars_not_in_coin():
    """Same structure, different regime: the coin payoff falls as the coin
    appreciates, and it is the DOLLAR value that stays pinned at the width."""
    box = _linear_box()
    debit = 5_000 - 1_000 + 7_000 - 1_500
    coin_at_50k = pnl_at(box, 50_000, Settlement.INVERSE) + debit
    coin_at_100k = pnl_at(box, 100_000, Settlement.INVERSE) + debit

    assert coin_at_50k != pytest.approx(coin_at_100k), "coin payoff must vary"
    assert coin_at_50k * 50_000 == pytest.approx(coin_at_100k * 100_000), "dollar payoff must not"


def test_linear_break_even_is_solved_in_the_right_variable():
    """Inverse P&L is affine in 1/S, linear P&L is affine in S. Solving in the
    wrong variable finds roots that do not exist and misses ones that do."""
    s = summarize_payoff([leg(InstrumentType.CALL, Side.BUY, 60_000, 1_300.0)], Settlement.LINEAR)
    assert s.break_evens == [pytest.approx(61_300.0)]
