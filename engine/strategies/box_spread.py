"""Box spreads: a synthetic USD bond built from four options.

    LONG BOX  = BUY CALL(K1) + SELL CALL(K2) + BUY PUT(K2) + SELL PUT(K1)
    SHORT BOX = the exact mirror

with K1 < K2 and all four legs on the same expiry. The call pair is a bull
call spread, the put pair a bear put spread; together they pay (K2 - K1)
dollars at expiry no matter where the underlying finishes.

WHY THIS IS A RATE TRADE, NOT AN ARBITRAGE
------------------------------------------
Because the payoff is fixed and in the future, a box is a zero-coupon bond:
pay a debit today, collect the width at expiry. Its return is therefore an
interest rate, and "profitable" only means "the rate is positive" - which it
almost always is, because money has time value.

Measured on the live BTC 25DEC26 chain (1431 boxes, T=0.41y): filtering on
"payoff exceeds debit" flags 362 of them, and 210 survive fees. Filtering on
implied rate instead shows the best yielding 2.4% APY and none above 15%. All
210 were time value, not edge. So this strategy filters on `min_lend_apy` /
`max_borrow_apy` and never on profit.

SETTLEMENT
----------
Under linear (USDC) settlement the box pays (K2-K1) USDC - an ordinary bond.
Under inverse settlement it pays (K2-K1)/S_T coin, which is the same fixed
*dollar* amount delivered in coin. The inverse box is thus risk-free in USD
and deliberately not risk-free in coin, which is exactly what makes it a USD
financing instrument. engine/financing.py handles both.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import ClassVar, List, Optional

from engine.fees import legs_round_trip_fee
from engine.financing import box_financing
from engine.models import Opportunity
from engine.payoff import net_premium
from engine.strategy_base import (
    LegNotExecutable,
    StrategyConfig,
    StrategyContext,
    build_opportunity,
    iter_strike_pairs,
    mk_option_leg,
)
from engine.types import InstrumentType, Side, StrategyType

from Data_Feeder.deribit_chain_models import DeribitOptionExpiryExtended


def _years(ctx: StrategyContext, config: StrategyConfig) -> Optional[float]:
    if ctx.remaining_days_to_expiry is None:
        return None
    return ctx.remaining_days_to_expiry / float(config.day_count)


@dataclass(frozen=True)
class _BoxBase:
    """Shared construction; the two directions differ only in leg sides and
    in which end of the rate they want."""

    def _legs(self, low, high, config: StrategyConfig, *, long_box: bool):
        # A long box buys the low call and the high put, and sells their
        # counterparts. Reversing every side gives the short box.
        buy, sell = (Side.BUY, Side.SELL) if long_box else (Side.SELL, Side.BUY)
        return [
            mk_option_leg(strike=low, leg_type=InstrumentType.CALL, side=buy, config=config),
            mk_option_leg(strike=high, leg_type=InstrumentType.CALL, side=sell, config=config),
            mk_option_leg(strike=high, leg_type=InstrumentType.PUT, side=buy, config=config),
            mk_option_leg(strike=low, leg_type=InstrumentType.PUT, side=sell, config=config),
        ]

    def _scan(
        self,
        *,
        ctx: StrategyContext,
        expiry: DeribitOptionExpiryExtended,
        config: StrategyConfig,
        long_box: bool,
        strategy_type: StrategyType,
    ) -> List[Opportunity]:
        years = _years(ctx, config)
        if not years:
            return []

        out: List[Opportunity] = []
        for low, high in iter_strike_pairs(expiry, ctx.underlying_price, config.max_strikes_per_side):
            width = high.strike - low.strike
            if width <= 0:
                continue
            try:
                legs = self._legs(low, high, config, long_box=long_box)
            except LegNotExecutable:
                continue

            fees = legs_round_trip_fee(
                legs,
                market=config.market,
                index_price=ctx.underlying_price,
                contracts=1.0,
                schedule=config.fee_schedule,
            )
            terms = box_financing(
                net_premium_settlement_ccy=net_premium(legs),
                strike_width=width,
                years=years,
                # Spot, not the forward: this converts a credit received
                # TODAY into dollars. Using the forward inflates it by the
                # cost of carry and flatters the rate - measured live, that
                # turned a +101% borrow into an apparent -5% free lunch.
                spot=ctx.spot,
                is_inverse=config.market.is_inverse,
                fees_settlement_ccy=fees,
            )
            if terms.implied_apy is None:
                continue

            # The whole point of the strategy: lend only when paid enough,
            # borrow only when it is cheap enough.
            if long_box:
                if not terms.is_lending or terms.implied_apy < config.min_lend_apy:
                    continue
            else:
                if terms.is_lending or terms.implied_apy > config.max_borrow_apy:
                    continue

            out.append(
                build_opportunity(
                    strategy_type=strategy_type,
                    legs=legs,
                    ctx=ctx,
                    config=config,
                    implied_apy=terms.implied_apy,
                )
            )
        return out


@dataclass(frozen=True)
class LongBoxStrategy(_BoxBase):
    """Lend USD: pay a debit now, collect (K2-K1) at expiry."""

    type: ClassVar[StrategyType] = StrategyType.LONG_BOX

    def find_opportunities(
        self, *, ctx: StrategyContext, expiry: DeribitOptionExpiryExtended, config: StrategyConfig
    ) -> List[Opportunity]:
        return self._scan(
            ctx=ctx, expiry=expiry, config=config, long_box=True, strategy_type=self.type
        )


@dataclass(frozen=True)
class ShortBoxStrategy(_BoxBase):
    """Borrow USD: take a credit now against owing (K2-K1) at expiry.

    Worth being clear-eyed about the risk asymmetry here. A long box's worst
    case is that the loan is repaid; a short box is a liability, and closing
    it early means crossing four spreads at whatever the book offers then.
    Deribit also margins the short legs, so an adverse move can force it shut
    at a bad price - which is why the entry bar (`max_borrow_apy`) should sit
    meaningfully below what the cash is actually worth elsewhere."""

    type: ClassVar[StrategyType] = StrategyType.SHORT_BOX

    def find_opportunities(
        self, *, ctx: StrategyContext, expiry: DeribitOptionExpiryExtended, config: StrategyConfig
    ) -> List[Opportunity]:
        return self._scan(
            ctx=ctx, expiry=expiry, config=config, long_box=False, strategy_type=self.type
        )
