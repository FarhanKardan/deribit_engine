"""Long call: BUY CALL(K) for every strike.

Coin-settlement note: max profit is bounded (approaches 1 - premium as
S->inf, per max(S-K,0)/S), not the traditional "unlimited upside" - a
Deribit inverse call's coin-denominated gain saturates because the payoff
is normalized by the settlement price itself.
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
    mk_option_leg,
)
from engine.types import InstrumentType, Side, StrategyType

from Data_Feeder.deribit_chain_models import DeribitOptionExpiryExtended


@dataclass(frozen=True)
class LongCallStrategy:
    type: ClassVar[StrategyType] = StrategyType.LONG_CALL

    def find_opportunities(
        self, *, ctx: StrategyContext, expiry: DeribitOptionExpiryExtended, config: StrategyConfig
    ) -> List[Opportunity]:
        opportunities: List[Opportunity] = []
        for strike in expiry.strikes:
            try:
                leg = mk_option_leg(strike=strike, leg_type=InstrumentType.CALL, side=Side.BUY, config=config)
            except LegNotExecutable:
                continue
            opportunities.append(build_opportunity(strategy_type=self.type, legs=[leg], ctx=ctx, config=config))
        return opportunities
