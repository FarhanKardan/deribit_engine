"""Long straddle: BUY CALL(K) + BUY PUT(K) at the same strike, for every
strike that has both a call and a put quoted.

Coin-settlement note: max profit is unbounded on the downside (put leg,
S->0) and bounded on the upside (call leg, S->inf) - so overall max_profit
comes back "inf", driven entirely by the crash scenario, while max_loss is
the net debit paid (both legs expire worthless only exactly at S=K).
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
class StraddleStrategy:
    type: ClassVar[StrategyType] = StrategyType.STRADDLE

    def find_opportunities(
        self, *, ctx: StrategyContext, expiry: DeribitOptionExpiryExtended, config: StrategyConfig
    ) -> List[Opportunity]:
        opportunities: List[Opportunity] = []
        for strike in expiry.strikes:
            if not (strike.calls_contract_name and strike.puts_contract_name):
                continue
            try:
                call_leg = mk_option_leg(strike=strike, leg_type=InstrumentType.CALL, side=Side.BUY, config=config)
                put_leg = mk_option_leg(strike=strike, leg_type=InstrumentType.PUT, side=Side.BUY, config=config)
            except LegNotExecutable:
                continue
            opportunities.append(
                build_opportunity(strategy_type=self.type, legs=[call_leg, put_leg], ctx=ctx, config=config)
            )
        return opportunities
