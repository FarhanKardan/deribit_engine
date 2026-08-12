"""Bull call spread (debit): BUY CALL(K1) + SELL CALL(K2), K1 < K2.

Coin-settlement note: unlike a linear-settlement spread whose profit
plateaus at "width - debit" for every price above K2 forever, a Deribit
inverse call spread's coin profit actually peaks exactly AT K2 and decays
back down (even going negative again far above K2) as S grows further,
because the /S normalization shrinks the fixed-width payoff in relative
terms. engine/payoff.py evaluates the exact max/min accordingly.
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
class BullCallSpreadStrategy:
    type: ClassVar[StrategyType] = StrategyType.BULL_CALL_SPREAD

    def find_opportunities(
        self, *, ctx: StrategyContext, expiry: DeribitOptionExpiryExtended, config: StrategyConfig
    ) -> List[Opportunity]:
        opportunities: List[Opportunity] = []
        for lower, higher in iter_strike_pairs(expiry, ctx.underlying_price, config.max_strikes_per_side):
            try:
                long_leg = mk_option_leg(strike=lower, leg_type=InstrumentType.CALL, side=Side.BUY, config=config)
                short_leg = mk_option_leg(strike=higher, leg_type=InstrumentType.CALL, side=Side.SELL, config=config)
            except LegNotExecutable:
                continue
            opportunities.append(
                build_opportunity(strategy_type=self.type, legs=[long_leg, short_leg], ctx=ctx, config=config)
            )
        return opportunities
