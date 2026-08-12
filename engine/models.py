"""
Opportunity / ExecutionLeg schema - the output contract of every strategy.

Mirrors solon_stratgey_framework/solon_strategy/models.py's Opportunity +
ExecutionLeg pydantic models. Key adaptations for Deribit vs. TSETMC:

  * contract_size = 1.0 (Deribit: 1 option contract = 1 unit of BTC/ETH,
    fractional amounts allowed) instead of TSETMC's fixed 1000x multiplier.
  * execution_price/execution_volume are in the underlying coin, not Rial.
  * legs carry iv/delta (Deribit provides them on every ticker; TSETMC's
    generic_reader schema has no greeks fields at all).
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import List, Optional

from pydantic import BaseModel, Field

from engine.types import (
    ExecutionPriceType,
    InstrumentType,
    Moneyness,
    NumberOrInf,
    Side,
    StrategyType,
)


class ExecutionLeg(BaseModel):
    leg_type: InstrumentType
    side: Side
    strike: float
    contract_name: str
    execution_price_type: ExecutionPriceType
    execution_price: float  # in underlying coin (BTC/ETH)
    execution_volume: float  # Deribit contracts are fractional
    iv: Optional[float] = None
    delta: Optional[float] = None


class Opportunity(BaseModel):
    strategy_type: StrategyType
    timestamp: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    currency: str
    underlying_price: float

    max_profit: NumberOrInf
    max_profit_percent: Optional[NumberOrInf] = None
    max_loss: NumberOrInf
    max_loss_percent: Optional[NumberOrInf] = None

    net_debit: Optional[float] = None
    net_credit: Optional[float] = None

    legs: List[ExecutionLeg] = Field(default_factory=list)
    contract_names: List[str] = Field(default_factory=list)
    strike_prices: List[float] = Field(default_factory=list)

    break_even: Optional[float] = None
    break_even_lower: Optional[float] = None
    break_even_upper: Optional[float] = None

    max_contracts: Optional[float] = None
    margin_estimate: Optional[float] = None
    risk_reward: Optional[NumberOrInf] = None
    moneyness: Optional[Moneyness] = None

    fees_estimate: float = 0.0
    """Round-trip commission for one contract, in the settlement currency.
    0.0 rather than None for the same reason margin_estimate is: apply_filters
    rejects None outright, so a missing value would silently exclude the
    opportunity from any fee-based rule."""

    settlement: str = "INVERSE"
    settlement_currency: str = "BTC"
    """What max_profit/max_loss/fees are denominated in. Without this a
    linear opportunity's 1300-USDC premium and an inverse one's 0.02-BTC
    premium are indistinguishable numbers on the same dashboard."""

    implied_apy: Optional[float] = None
    """Set only by the rate structures (box, conversion). For those, this and
    not max_profit is the number that decides whether to trade."""

    expiry_yyyymmdd: str
    remaining_days_to_expiry: Optional[int] = None

    def model_post_init(self, __context) -> None:
        if not self.contract_names:
            self.contract_names = [leg.contract_name for leg in self.legs]
        if not self.strike_prices:
            self.strike_prices = sorted({leg.strike for leg in self.legs})

        # Capital base for "yield" ranking: margin for credit strategies (the
        # capital actually tied up), net_debit for pure-debit strategies
        # (margin_estimate is 0/None when every leg is BUY - see
        # engine/margin.py) - same split solon_stratgey_framework's ytm.py
        # uses between margin-based and net_debit-based capital bases.
        capital_base = self.margin_estimate or self.net_debit
        if capital_base:
            if self.max_profit_percent is None:
                self.max_profit_percent = (
                    "inf" if self.max_profit == "inf" else (float(self.max_profit) / capital_base) * 100
                )
            if self.max_loss_percent is None:
                self.max_loss_percent = (
                    "inf" if self.max_loss == "inf" else (float(self.max_loss) / capital_base) * 100
                )
