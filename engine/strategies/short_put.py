"""Cash-secured short put: SELL PUT(K) for every strike in the expiry slice.

Coin-settlement note (see engine/payoff.py): max_loss is genuinely unbounded
("inf") as the settlement price approaches zero, not the traditional
"K - premium" - Deribit's put payoff is max(K-S,0)/S, which diverges as
S->0. Rank/filter on risk_reward or margin_estimate, not a false sense of
"defined max loss".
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
class ShortPutStrategy:
    type: ClassVar[StrategyType] = StrategyType.SHORT_PUT

    def find_opportunities(
        self, *, ctx: StrategyContext, expiry: DeribitOptionExpiryExtended, config: StrategyConfig
    ) -> List[Opportunity]:
        opportunities: List[Opportunity] = []
        for strike in expiry.strikes:
            try:
                leg = mk_option_leg(strike=strike, leg_type=InstrumentType.PUT, side=Side.SELL, config=config)
            except LegNotExecutable:
                continue
            opportunities.append(build_opportunity(strategy_type=self.type, legs=[leg], ctx=ctx, config=config))
        return opportunities
