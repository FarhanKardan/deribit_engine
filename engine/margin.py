"""
Simplified, conservative margin ESTIMATE for ranking/sizing purposes only.

This is not a reimplementation of Deribit's actual portfolio margin engine
(which is cross-margined, correlation-aware, and changes over time) - it is a
per-leg SPAN-style approximation in the same spirit as
solon_stratgey_framework/solon_strategy/margin.py's calculate_sell_leg_margin,
adapted to coin-denominated Deribit pricing. Before sizing a real position,
confirm actual required margin via Deribit's private/get_account_summary.

Formula (per 1 short contract, expressed in the underlying coin):
    otm_pct   = out-of-the-money distance as a fraction of spot
    margin    = premium + max(INITIAL_MARGIN_PCT - otm_pct, MIN_MARGIN_PCT)

Long legs require no margin beyond the premium already paid (max loss on a
long option is the premium, which is already reflected in net_debit).
"""

from __future__ import annotations

from typing import List

from engine.models import ExecutionLeg
from engine.types import InstrumentType, Side

INITIAL_MARGIN_PCT = 0.15
MIN_MARGIN_PCT = 0.075


def _otm_fraction(leg: ExecutionLeg, underlying_price: float) -> float:
    if underlying_price <= 0:
        return 0.0
    if leg.leg_type == InstrumentType.CALL:
        otm = max(leg.strike - underlying_price, 0.0)
    else:
        otm = max(underlying_price - leg.strike, 0.0)
    return otm / underlying_price


def leg_margin_estimate(leg: ExecutionLeg, underlying_price: float) -> float:
    if leg.side == Side.BUY:
        return 0.0  # risk is already captured by the premium paid (net_debit)
    otm_pct = _otm_fraction(leg, underlying_price)
    return leg.execution_price + max(INITIAL_MARGIN_PCT - otm_pct, MIN_MARGIN_PCT)


def opportunity_margin_estimate(legs: List[ExecutionLeg], underlying_price: float) -> float:
    return sum(leg_margin_estimate(leg, underlying_price) for leg in legs)
