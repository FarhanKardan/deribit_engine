"""Short strangle: SELL PUT(Kp) + SELL CALL(Kc), requiring Kp < underlying < Kc.

Coin-settlement note: max_loss is unbounded ("inf"), driven by the short
put leg exactly as in short_put.py/short_straddle.py.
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
class ShortStrangleStrategy:
    type: ClassVar[StrategyType] = StrategyType.SHORT_STRANGLE

    def find_opportunities(
        self, *, ctx: StrategyContext, expiry: DeribitOptionExpiryExtended, config: StrategyConfig
    ) -> List[Opportunity]:
        opportunities: List[Opportunity] = []
        put_candidates = [s for s in expiry.strikes if s.strike < ctx.underlying_price and s.puts_contract_name]
        call_candidates = [s for s in expiry.strikes if s.strike > ctx.underlying_price and s.calls_contract_name]
        puts = nearest_strikes(put_candidates, ctx.underlying_price, config.max_strikes_per_side)
        calls = nearest_strikes(call_candidates, ctx.underlying_price, config.max_strikes_per_side)

        for put_strike in puts:
            for call_strike in calls:
                try:
                    put_leg = mk_option_leg(strike=put_strike, leg_type=InstrumentType.PUT, side=Side.SELL, config=config)
                    call_leg = mk_option_leg(strike=call_strike, leg_type=InstrumentType.CALL, side=Side.SELL, config=config)
                except LegNotExecutable:
                    continue
                opportunities.append(
                    build_opportunity(strategy_type=self.type, legs=[put_leg, call_leg], ctx=ctx, config=config)
                )
        return opportunities
