"""Bear call spread (credit): SELL CALL(K1) + BUY CALL(K2), K1 < K2.

Coin-settlement note: call payoffs (max(S-K,0)/S) are bounded in [0,1) and
both legs contribute 0 as S->0, so this spread's risk is always bounded on
both sides - unlike the put-spread pair, there's no "inf" surprise here.
As with bull_call_spread, the profit peaks at K1 (not a flat plateau) and
decays as S grows further past K2. See engine/payoff.py.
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
class BearCallSpreadStrategy:
    type: ClassVar[StrategyType] = StrategyType.BEAR_CALL_SPREAD

    def find_opportunities(
        self, *, ctx: StrategyContext, expiry: DeribitOptionExpiryExtended, config: StrategyConfig
    ) -> List[Opportunity]:
        opportunities: List[Opportunity] = []
        for lower, higher in iter_strike_pairs(expiry, ctx.underlying_price, config.max_strikes_per_side):
            try:
                short_leg = mk_option_leg(strike=lower, leg_type=InstrumentType.CALL, side=Side.SELL, config=config)
                long_leg = mk_option_leg(strike=higher, leg_type=InstrumentType.CALL, side=Side.BUY, config=config)
            except LegNotExecutable:
                continue
            opportunities.append(
                build_opportunity(strategy_type=self.type, legs=[short_leg, long_leg], ctx=ctx, config=config)
            )
        return opportunities
