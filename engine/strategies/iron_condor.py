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
    LegNotExecutable,
    StrategyConfig,
    StrategyContext,
    build_opportunity,
    mk_option_leg,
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

        for i, k1 in enumerate(put_strikes):
            for k2 in put_strikes[i + 1 :]:
                for j, k3 in enumerate(call_strikes):
                    for k4 in call_strikes[j + 1 :]:
                        try:
                            long_put = mk_option_leg(strike=k1, leg_type=InstrumentType.PUT, side=Side.BUY, config=config)
                            short_put = mk_option_leg(strike=k2, leg_type=InstrumentType.PUT, side=Side.SELL, config=config)
                            short_call = mk_option_leg(strike=k3, leg_type=InstrumentType.CALL, side=Side.SELL, config=config)
                            long_call = mk_option_leg(strike=k4, leg_type=InstrumentType.CALL, side=Side.BUY, config=config)
                        except LegNotExecutable:
                            continue
                        opportunities.append(
                            build_opportunity(
                                strategy_type=self.type,
                                legs=[long_put, short_put, short_call, long_call],
                                ctx=ctx,
                            )
                        )
        return opportunities
