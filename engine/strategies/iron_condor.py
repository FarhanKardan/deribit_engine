"""Iron condor (credit): BUY PUT(K1) + SELL PUT(K2) + SELL CALL(K3) + BUY CALL(K4),
requiring K1 < K2 < underlying < K3 < K4.

Coin-settlement note: max_loss is unbounded ("inf") - same root cause as
bull_put_spread.py (the short put at K2 sits above the long put at K1, so
its coin liability dominates as S->0). The call wing (K3/K4) never
contributes unbounded risk on its own.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import ClassVar, List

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

from Data_Feeder.deribit_chain_models import DeribitOptionExpiryExtended


@dataclass(frozen=True)
class IronCondorStrategy:
    type: ClassVar[StrategyType] = StrategyType.IRON_CONDOR

    def find_opportunities(
        self, *, ctx: StrategyContext, expiry: DeribitOptionExpiryExtended, config: StrategyConfig
    ) -> List[Opportunity]:
        opportunities: List[Opportunity] = []
        put_candidates = [s for s in expiry.strikes if s.strike < ctx.underlying_price and s.puts_contract_name]
        call_candidates = [s for s in expiry.strikes if s.strike > ctx.underlying_price and s.calls_contract_name]
        put_strikes = nearest_strikes(put_candidates, ctx.underlying_price, config.max_strikes_per_side)
        call_strikes = nearest_strikes(call_candidates, ctx.underlying_price, config.max_strikes_per_side)

        legs_for = LegCache(config)
        wing = config.max_wing_strikes

        for i, k1 in enumerate(put_strikes):
            # Bounding the wing keeps this O(n^2 * w^2) instead of O(n^4), and
            # keeps the candidate set to condors that are comparable with each
            # other rather than a spread of wildly different risk profiles.
            put_hi = len(put_strikes) if wing is None else min(i + 1 + wing, len(put_strikes))
            for k2 in put_strikes[i + 1 : put_hi]:
                for j, k3 in enumerate(call_strikes):
                    call_hi = len(call_strikes) if wing is None else min(j + 1 + wing, len(call_strikes))
                    for k4 in call_strikes[j + 1 : call_hi]:
                        try:
                            long_put = legs_for.get(k1, InstrumentType.PUT, Side.BUY)
                            short_put = legs_for.get(k2, InstrumentType.PUT, Side.SELL)
                            short_call = legs_for.get(k3, InstrumentType.CALL, Side.SELL)
                            long_call = legs_for.get(k4, InstrumentType.CALL, Side.BUY)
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
