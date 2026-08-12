"""Iron butterfly (credit): BUY PUT(K1) + SELL PUT(K2) + SELL CALL(K2) + BUY CALL(K3),
center strike K2 chosen closest to the underlying price (ties broken toward
the higher strike), requiring K1 < K2 < K3.

Coin-settlement note: same unbounded max_loss ("inf") as iron_condor.py,
driven by the short put at the center strike K2 dominating the long put at
the lower wing K1 as S->0.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import ClassVar, List, Optional

from engine.models import Opportunity
from engine.strategy_base import (
    LegCache,
    LegNotExecutable,
    StrategyConfig,
    StrategyContext,
    build_opportunity,
    nearest_strikes,
)
from engine.types import InstrumentType, Side, StrategyType

from Data_Feeder.deribit_chain_models import DeribitOptionExpiryExtended, DeribitOptionStrikeExtended


def _choose_center_strike(strikes, underlying_price: float) -> Optional["DeribitOptionStrikeExtended"]:
    candidates = [s for s in strikes if s.calls_contract_name and s.puts_contract_name]
    if not candidates:
        return None
    return min(candidates, key=lambda s: (abs(s.strike - underlying_price), -s.strike))


@dataclass(frozen=True)
class IronButterflyStrategy:
    type: ClassVar[StrategyType] = StrategyType.IRON_BUTTERFLY

    def find_opportunities(
        self, *, ctx: StrategyContext, expiry: DeribitOptionExpiryExtended, config: StrategyConfig
    ) -> List[Opportunity]:
        opportunities: List[Opportunity] = []
        center = _choose_center_strike(expiry.strikes, ctx.underlying_price)
        if center is None:
            return opportunities

        lower_candidates = [s for s in expiry.strikes if s.strike < center.strike and s.puts_contract_name]
        upper_candidates = [s for s in expiry.strikes if s.strike > center.strike and s.calls_contract_name]
        lower_wings = nearest_strikes(lower_candidates, ctx.underlying_price, config.max_strikes_per_side)
        upper_wings = nearest_strikes(upper_candidates, ctx.underlying_price, config.max_strikes_per_side)

        legs_for = LegCache(config)
        # The body is the same two legs for every butterfly here, so caching
        # turns them from 2 x len(lower) x len(upper) constructions into 2.
        for k1 in lower_wings:
            for k3 in upper_wings:
                try:
                    long_put = legs_for.get(k1, InstrumentType.PUT, Side.BUY)
                    short_put = legs_for.get(center, InstrumentType.PUT, Side.SELL)
                    short_call = legs_for.get(center, InstrumentType.CALL, Side.SELL)
                    long_call = legs_for.get(k3, InstrumentType.CALL, Side.BUY)
                except LegNotExecutable:
                    continue
                opportunities.append(
                    build_opportunity(
                        strategy_type=self.type,
                        legs=[long_put, short_put, short_call, long_call],
                        ctx=ctx,
                        config=config,
                    )
                )
        return opportunities
