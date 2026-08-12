"""Bull put spread (credit): BUY PUT(K1) + SELL PUT(K2), K1 < K2.

Coin-settlement note: the short leg sits at the *higher* strike, and under
Deribit's max(K-S,0)/S payoff the higher-strike leg dominates as S->0. So
unlike a linear-settlement credit put spread (fixed max_loss = width -
credit), this one's max_loss comes back as "inf" - the short put's coin
liability can outrun the long put's protection without bound in a severe
crash. See engine/payoff.py for the general derivation.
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
class BullPutSpreadStrategy:
    type: ClassVar[StrategyType] = StrategyType.BULL_PUT_SPREAD

    def find_opportunities(
        self, *, ctx: StrategyContext, expiry: DeribitOptionExpiryExtended, config: StrategyConfig
    ) -> List[Opportunity]:
        opportunities: List[Opportunity] = []
        for lower, higher in iter_strike_pairs(expiry, ctx.underlying_price, config.max_strikes_per_side):
            try:
                long_leg = mk_option_leg(strike=lower, leg_type=InstrumentType.PUT, side=Side.BUY, config=config)
                short_leg = mk_option_leg(strike=higher, leg_type=InstrumentType.PUT, side=Side.SELL, config=config)
            except LegNotExecutable:
                continue
            opportunities.append(
                build_opportunity(strategy_type=self.type, legs=[long_leg, short_leg], ctx=ctx, config=config)
            )
        return opportunities
