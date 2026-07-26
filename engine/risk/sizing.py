"""
Risk-based position sizing.

Before this existed, a position's size was whatever `max_contracts` came
back from the scanner - which is just the shallowest leg's top-of-book
depth. That means the *market* decided the trade size: a deep book produced
a large position and a thin one produced a small position, with no reference
to how much capital was actually meant to be at risk. Observed live, that
opened an 8-contract short put purely because the bid happened to be 8 deep.

Sizing now runs the other way round: the per-trade margin budget decides how
many contracts to take, and available liquidity is only a ceiling on that.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Optional

from engine.risk.limits import RiskLimits


@dataclass(frozen=True)
class SizingDecision:
    contracts: float
    total_margin: float
    tradable: bool
    reason: str

    def __bool__(self) -> bool:
        return self.tradable


def _floor_to_step(value: float, step: float) -> float:
    if step <= 0:
        return value
    return round(math.floor(round(value / step, 9)) * step, 6)


def size_opportunity(
    opportunity,
    limits: RiskLimits,
    *,
    open_portfolio_margin: float = 0.0,
    contract_step: float = 0.1,
) -> SizingDecision:
    """Pick a contract count that fits the risk budget, the portfolio margin
    headroom, and the quoted liquidity - whichever binds first."""
    liquidity = opportunity.max_contracts or 0.0
    if liquidity <= 0:
        return SizingDecision(0.0, 0.0, False, "no quoted liquidity")

    # Capital committed per contract: margin for anything with a short leg,
    # otherwise the premium paid (a pure-long position needs no margin beyond
    # the debit, but that debit is still real capital at risk).
    per_contract = opportunity.margin_estimate or 0.0
    basis = "margin"
    if per_contract <= 0:
        per_contract = opportunity.net_debit or 0.0
        basis = "net debit"

    caps = [liquidity]
    reasons = ["liquidity"]

    if limits.max_contracts_per_trade is not None:
        caps.append(limits.max_contracts_per_trade)
        reasons.append("per-trade contract cap")

    if per_contract > 0:
        if limits.max_position_margin is not None:
            caps.append(limits.max_position_margin / per_contract)
            reasons.append(f"per-trade {basis} budget")
        if limits.max_portfolio_margin is not None:
            headroom = limits.max_portfolio_margin - open_portfolio_margin
            if headroom <= 0:
                return SizingDecision(0.0, 0.0, False, "no portfolio margin headroom left")
            caps.append(headroom / per_contract)
            reasons.append("portfolio margin headroom")

    raw = min(caps)
    binding = reasons[caps.index(raw)]
    contracts = _floor_to_step(raw, contract_step)

    if contracts < limits.min_contracts:
        return SizingDecision(
            0.0,
            0.0,
            False,
            f"{binding} allows only {raw:.4f} contracts, below the {limits.min_contracts} minimum",
        )

    return SizingDecision(
        contracts=contracts,
        total_margin=per_contract * contracts,
        tradable=True,
        reason=f"{contracts:g} contracts, bound by {binding}",
    )
