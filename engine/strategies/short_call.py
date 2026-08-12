"""Naked short call: SELL CALL(K) for every strike.

Unlike a traditional dollar-settled short call (textbook "unlimited loss"),
Deribit's coin-settled payoff max(S-K,0)/S is bounded above by 1 as S->inf,
so max_loss here comes back as a finite number (~1 - premium), not "inf".
See engine/payoff.py for the derivation.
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
class ShortCallStrategy:
    type: ClassVar[StrategyType] = StrategyType.SHORT_CALL

    def find_opportunities(
        self, *, ctx: StrategyContext, expiry: DeribitOptionExpiryExtended, config: StrategyConfig
    ) -> List[Opportunity]:
        opportunities: List[Opportunity] = []
        for strike in expiry.strikes:
            try:
                leg = mk_option_leg(strike=strike, leg_type=InstrumentType.CALL, side=Side.SELL, config=config)
            except LegNotExecutable:
                continue
            opportunities.append(build_opportunity(strategy_type=self.type, legs=[leg], ctx=ctx, config=config))
        return opportunities
