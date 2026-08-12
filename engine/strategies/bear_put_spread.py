"""Bear put spread (debit): SELL PUT(K1) + BUY PUT(K2), K1 < K2.

Coin-settlement note: the long leg sits at the *higher* strike here, and
under Deribit's max(K-S,0)/S payoff, whichever leg has the higher strike
dominates as S->0 (its K/S term grows faster). So unlike a linear-settlement
bear put spread (fixed max_profit = width - debit), this one's max_profit
comes back as "inf" - the long put's coin value can outrun the short put's
liability without bound in a severe crash. max_loss stays bounded near
net_debit. See engine/payoff.py for the general derivation.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import ClassVar, List

from engine.models import Opportunity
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


@dataclass(frozen=True)
class BearPutSpreadStrategy:
    type: ClassVar[StrategyType] = StrategyType.BEAR_PUT_SPREAD

    def find_opportunities(
        self, *, ctx: StrategyContext, expiry: DeribitOptionExpiryExtended, config: StrategyConfig
    ) -> List[Opportunity]:
        opportunities: List[Opportunity] = []
        for lower, higher in iter_strike_pairs(expiry, ctx.underlying_price, config.max_strikes_per_side):
            try:
                short_leg = mk_option_leg(strike=lower, leg_type=InstrumentType.PUT, side=Side.SELL, config=config)
                long_leg = mk_option_leg(strike=higher, leg_type=InstrumentType.PUT, side=Side.BUY, config=config)
            except LegNotExecutable:
                continue
            opportunities.append(
                build_opportunity(strategy_type=self.type, legs=[short_leg, long_leg], ctx=ctx, config=config)
            )
        return opportunities
