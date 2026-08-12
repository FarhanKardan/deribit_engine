"""
Deribit trading fees.

Until this module existed the engine costed every trade at zero, which is
survivable for directional strategies - a short put's edge is far larger than
its commission - and fatal for arbitrage ones. A box spread's entire profit is
the gap between its price and its discounted payoff, typically a handful of
basis points. Four legs of commission is comfortably larger than that gap, so
a fee-blind engine will report a steady stream of "free money" that is really
a small guaranteed loss, and will trade it repeatedly.

The rates below come from the instrument metadata Deribit itself returns
(`maker_commission` / `taker_commission` on public/get_instruments, verified
live: 0.0003 for both BTC and BTC_USDC options, 0.0005 for futures), and the
caps come from Deribit's published fee schedule.

The unifying idea, which makes one formula work for both settlement regimes:

    the commission is a fraction of the UNDERLYING's value, not of the premium

0.0003 means "0.03% of one unit of the underlying". Under inverse settlement
one contract covers 1 BTC, so that is 0.0003 BTC. Under linear settlement the
same 0.03% of a $66,000 index is $19.80 USDC. Same rate, same economics,
different denomination - so the code computes a notional and applies the rate
to it.

The cap is the other half: Deribit never charges more than 12.5% of the
option's own price. That matters most on cheap far-OTM options, where the flat
rate would otherwise exceed the premium being paid.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

from engine.settlement import Market

OPTION_COMMISSION_RATE = 0.0003
"""Fraction of underlying notional, per option contract. Deribit charges the
same maker and taker rate on options; verified against live instrument
metadata for both BTC (inverse) and BTC_USDC (linear)."""

OPTION_FEE_CAP_FRACTION = 0.125
"""Commission is never more than 12.5% of the option's own price."""

DELIVERY_COMMISSION_RATE = 0.00015
"""Charged when an in-the-money option is settled at expiry rather than
closed beforehand. Half the trade rate, same 12.5% cap."""

FUTURES_COMMISSION_RATE = 0.0005
"""Fraction of notional, per futures contract (taker). Verified live on
BTC-PERPETUAL and the dated BTC futures."""


@dataclass(frozen=True)
class FeeSchedule:
    """Rates in one place so a different fee tier - Deribit discounts by
    volume, and market makers can be negative - is a constructor argument
    rather than an edit to the formulas."""

    option_rate: float = OPTION_COMMISSION_RATE
    option_cap_fraction: float = OPTION_FEE_CAP_FRACTION
    delivery_rate: float = DELIVERY_COMMISSION_RATE
    futures_rate: float = FUTURES_COMMISSION_RATE

    def option_fee(
        self,
        *,
        premium: float,
        market: Market,
        index_price: float,
        contracts: float = 1.0,
    ) -> float:
        """Commission for trading `contracts` of one option, in the market's
        settlement currency.

        `premium` is the per-contract price in that same currency: coin for
        inverse markets, USDC for linear ones."""
        if contracts <= 0:
            return 0.0
        notional = self._notional_per_contract(market, index_price)
        flat = self.option_rate * notional
        cap = self.option_cap_fraction * abs(premium) * market.contract_size
        return min(flat, cap) * contracts

    def delivery_fee(
        self,
        *,
        premium: float,
        market: Market,
        index_price: float,
        contracts: float = 1.0,
    ) -> float:
        """Cost of letting an ITM option settle at expiry instead of closing
        it. Out-of-the-money options expire worthless and free, so callers
        should only apply this to legs that finish in the money."""
        if contracts <= 0:
            return 0.0
        notional = self._notional_per_contract(market, index_price)
        flat = self.delivery_rate * notional
        cap = self.option_cap_fraction * abs(premium) * market.contract_size
        return min(flat, cap) * contracts

    def futures_fee(
        self,
        *,
        market: Market,
        index_price: float,
        futures_contract_size: float,
        contracts: float = 1.0,
    ) -> float:
        """Commission for trading `contracts` of a future, in the market's
        settlement currency. There is no premium to cap against, so this is
        the flat rate on notional.

        `futures_contract_size` must be passed rather than taken from the
        Market, because futures and options measure it in DIFFERENT UNITS and
        conflating them is a four-orders-of-magnitude error:

            BTC-PERPETUAL       contract_size 10.0    = 10 USD   (quote USD)
            BTC_USDC-PERPETUAL  contract_size 0.0001  = 0.0001 BTC
            BTC-28JUL26-57000-C contract_size 1.0     = 1 BTC

        An inverse future is a USD-denominated contract settled in coin, so
        its size is dollars; a linear future is a coin-denominated contract
        settled in USDC, so its size is coin. Both verified live."""
        if contracts <= 0:
            return 0.0
        notional = self._futures_notional_per_contract(market, index_price, futures_contract_size)
        return self.futures_rate * notional * contracts

    @staticmethod
    def _notional_per_contract(market: Market, index_price: float) -> float:
        """Value of one OPTION contract's underlying, in the settlement
        currency.

        Inverse: one contract covers `contract_size` coin and we are already
        denominated in coin, so the notional is just the contract size - the
        index price cancels out. Linear: one contract covers `contract_size`
        coin worth `contract_size * index` in USDC."""
        if market.is_inverse:
            return market.contract_size
        return market.contract_size * max(index_price, 0.0)

    @staticmethod
    def _futures_notional_per_contract(
        market: Market, index_price: float, futures_contract_size: float
    ) -> float:
        """Value of one FUTURES contract's underlying, in the settlement
        currency. See futures_fee for why the size cannot be reused from the
        option market."""
        if market.is_inverse:
            # size is USD; converting to coin needs the index in the denominator
            if index_price <= 0:
                return 0.0
            return futures_contract_size / index_price
        # size is coin; converting to USDC needs the index in the numerator
        return futures_contract_size * max(index_price, 0.0)


DEFAULT_SCHEDULE = FeeSchedule()


def round_trip_option_fee(
    *,
    premium: float,
    market: Market,
    index_price: float,
    contracts: float = 1.0,
    schedule: FeeSchedule = DEFAULT_SCHEDULE,
) -> float:
    """Open plus close. Positions are costed on the assumption they will be
    traded out of rather than left to settle, because that is what the engine
    does - take-profit and stop-loss both close early. Anything held to expiry
    pays `delivery_fee` on its ITM legs instead of the second half of this."""
    one_way = schedule.option_fee(
        premium=premium, market=market, index_price=index_price, contracts=contracts
    )
    return one_way * 2.0


def legs_round_trip_fee(
    legs: Iterable,
    *,
    market: Market,
    index_price: float,
    contracts: float = 1.0,
    schedule: FeeSchedule = DEFAULT_SCHEDULE,
) -> float:
    """Total open+close commission across every leg of a strategy.

    This is the number that decides whether a multi-leg arbitrage is real. A
    four-leg box pays it eight times over its life, which on BTC is roughly
    0.0024 coin per contract - against a typical box edge measured in tenths
    of a percent of the spread width."""
    total = 0.0
    for leg in legs:
        total += round_trip_option_fee(
            premium=leg.execution_price,
            market=market,
            index_price=index_price,
            contracts=contracts,
            schedule=schedule,
        )
    return total
