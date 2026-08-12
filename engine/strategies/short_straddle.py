"""Short straddle: SELL CALL(K) + SELL PUT(K) at the same strike.

Coin-settlement note: max_loss is unbounded ("inf") - the short put leg
alone already carries unbounded downside as S->0 (see short_put.py), and
adding a short call on top only adds bounded upside-side risk. Max profit
is the net credit received, realized only exactly at S=K.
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
class ShortStraddleStrategy:
    type: ClassVar[StrategyType] = StrategyType.SHORT_STRADDLE

    def find_opportunities(
        self, *, ctx: StrategyContext, expiry: DeribitOptionExpiryExtended, config: StrategyConfig
    ) -> List[Opportunity]:
        opportunities: List[Opportunity] = []
        for strike in expiry.strikes:
            if not (strike.calls_contract_name and strike.puts_contract_name):
                continue
            try:
                call_leg = mk_option_leg(strike=strike, leg_type=InstrumentType.CALL, side=Side.SELL, config=config)
                put_leg = mk_option_leg(strike=strike, leg_type=InstrumentType.PUT, side=Side.SELL, config=config)
            except LegNotExecutable:
                continue
            opportunities.append(
                build_opportunity(strategy_type=self.type, legs=[call_leg, put_leg], ctx=ctx, config=config)
            )
        return opportunities
