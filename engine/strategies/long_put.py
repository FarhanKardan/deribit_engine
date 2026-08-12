"""Long put: BUY PUT(K) for every strike.

Coin-settlement note: max profit is genuinely unbounded ("inf") as S->0,
mirroring short_put's unbounded loss on the other side of the same trade -
per max(K-S,0)/S, a crash toward zero makes the payoff diverge.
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
class LongPutStrategy:
    type: ClassVar[StrategyType] = StrategyType.LONG_PUT

    def find_opportunities(
        self, *, ctx: StrategyContext, expiry: DeribitOptionExpiryExtended, config: StrategyConfig
    ) -> List[Opportunity]:
        opportunities: List[Opportunity] = []
        for strike in expiry.strikes:
            try:
                leg = mk_option_leg(strike=strike, leg_type=InstrumentType.PUT, side=Side.BUY, config=config)
            except LegNotExecutable:
                continue
            opportunities.append(build_opportunity(strategy_type=self.type, legs=[leg], ctx=ctx, config=config))
        return opportunities
