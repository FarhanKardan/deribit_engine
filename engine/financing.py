"""
Implied USD financing rates from option structures.

A box spread and a conversion are not directional trades and they are not
free money either. Both are ways of moving dollars through time:

  * a LONG box pays a fixed USD amount at expiry in exchange for a payment
    today - a zero-coupon bond, i.e. lending USD
  * a SHORT box takes money today against a fixed USD obligation at expiry -
    borrowing USD
  * a conversion (long underlying + long put + short call at one strike)
    likewise locks in a fixed USD amount, financed by the underlying leg

So the question "is this box profitable?" is malformed. The right question is
"what interest rate does it imply, and is that rate good?" - and the answer has
to be judged against prevailing USD rates, not against zero.

This distinction is not academic. Measured against the live BTC chain for the
25DEC26 expiry (1431 boxes, T=0.41y), asking only "does the payoff exceed the
debit?" marks 362 boxes profitable, and 210 still profitable after fees. Asking
for the implied rate instead shows the best of them yielding 2.4% APY - an
ordinary money-market return - and *none* above 15%. Every one of those 210
"arbitrages" was just money having time value. A box strategy that filters on
profit rather than on rate would trade all of them, pay eight legs of
commission for the privilege, and call the result alpha.

Rates are annualized and continuous-compounding-free (simple (1+r)^T
convention), which is precise enough for ranking and does not pretend to a
term structure the engine does not have.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

MIN_TENOR_YEARS = 1.0 / 365.0
"""Below about a day the annualization becomes explosive - a 0.01% edge over
two hours annualizes to a meaningless triple-digit rate - so anything shorter
is reported as un-annualizable rather than as a spectacular opportunity."""


@dataclass(frozen=True)
class FinancingTerms:
    """The cash-flow view of a rate-like structure, always in USD regardless
    of which currency the legs settle in, because a USD rate is the only way
    to compare an inverse structure with a linear one."""

    usd_today: float
    """Paid now (positive) or received now (negative)."""

    usd_at_expiry: float
    """Received at expiry (positive) or owed at expiry (negative)."""

    years: float
    implied_apy: Optional[float]
    """None when the tenor is too short to annualize meaningfully."""

    @property
    def is_lending(self) -> bool:
        return self.usd_today > 0

    def describe(self) -> str:
        side = "lend" if self.is_lending else "borrow"
        rate = "n/a" if self.implied_apy is None else f"{self.implied_apy:.2%}"
        return (
            f"{side} ${abs(self.usd_today):,.0f} for {self.years:.3f}y "
            f"-> ${abs(self.usd_at_expiry):,.0f} ({rate} APY)"
        )


def implied_apy(usd_today: float, usd_at_expiry: float, years: float) -> Optional[float]:
    """Annualized return on a single payment today for a single payment later.

    Returns None rather than a number when the inputs cannot express a rate:
    a non-positive tenor, or a non-positive amount on either side (which
    happens on inverted quotes and would otherwise produce a complex or
    infinite 'rate')."""
    if years < MIN_TENOR_YEARS:
        return None
    if usd_today <= 0 or usd_at_expiry <= 0:
        return None
    return (usd_at_expiry / usd_today) ** (1.0 / years) - 1.0


def box_financing(
    *,
    net_premium_settlement_ccy: float,
    strike_width: float,
    years: float,
    spot: float,
    is_inverse: bool,
    fees_settlement_ccy: float = 0.0,
) -> FinancingTerms:
    """Cash flows of a box spread, in USD.

    `net_premium_settlement_ccy` is positive for a debit (long box) and
    negative for a credit (short box), per contract, in whatever the legs
    settle in. `strike_width` is K2 - K1, which is what the box pays at expiry
    - and it pays that in USD under BOTH settlement regimes. That is the
    subtle part:

        linear  : the box pays (K2-K1) USDC, straightforwardly
        inverse : the box pays (K2-K1)/S_T coin, whose USD value is exactly
                  (K2-K1) whatever S_T turns out to be

    So the inverse box is not risk-free in coin - its coin payoff moves
    inversely with the settlement price - but it *is* risk-free in dollars.
    That is precisely why it works as a USD financing instrument, and why
    quoting its return in coin would be meaningless.

    Fees are added to the cost of lending and subtracted from the proceeds of
    borrowing, so the rate returned is the one actually achievable."""
    # Fees always work against you, and the same addition expresses it on both
    # sides: a positive debit gets larger, a negative credit gets smaller.
    net = net_premium_settlement_ccy + fees_settlement_ccy

    usd_now = net * spot if is_inverse else net
    usd_later = strike_width

    if usd_now > 0:
        # Long box: pay now, receive the width at expiry - lending.
        return FinancingTerms(usd_now, usd_later, years, implied_apy(usd_now, usd_later, years))

    # Short box: receive now, owe the width at expiry - borrowing. The rate is
    # computed on the same (pay, receive) convention so it stays comparable.
    received = -usd_now
    return FinancingTerms(usd_now, -usd_later, years, implied_apy(received, usd_later, years))


def conversion_financing(
    *,
    net_option_premium: float,
    strike: float,
    underlying_price: float,
    years: float,
    spot: float,
    is_inverse: bool,
    fees_settlement_ccy: float = 0.0,
) -> FinancingTerms:
    """Cash flows of a conversion: long underlying + long put(K) + short call(K).

    Whatever the underlying does, the put/call pair converts it to exactly K
    at expiry - above K the short call is exercised away, below K the long put
    delivers. So the position is worth K USD at expiry, and costs the
    underlying's price plus the net option premium today.

    A reversal is the mirror (short underlying + short put + long call): it
    raises cash today against an obligation of K at expiry, i.e. borrowing."""
    cost_now = underlying_price + (net_option_premium * spot if is_inverse else net_option_premium)
    fee_usd = fees_settlement_ccy * spot if is_inverse else fees_settlement_ccy
    usd_now = cost_now + fee_usd
    return FinancingTerms(usd_now, strike, years, implied_apy(usd_now, strike, years))
