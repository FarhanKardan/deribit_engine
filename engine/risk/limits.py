"""
The full set of risk limits, in one place.

Every value is a hard ceiling checked before a position is opened. `None`
disables an individual check - that is a deliberate choice for limits whose
units are provider-defined (see the greeks note below), not an oversight.

All coin-denominated values (margin, loss, drawdown) are in the underlying
coin - BTC for BTC options, ETH for ETH options - because that is how
Deribit denominates option premiums, margin, and settlement.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True)
class RiskLimits:
    # ---- position count & concentration -------------------------------
    max_concurrent_positions: int = 10
    max_positions_per_expiry: Optional[int] = 5
    """Stops the whole book from piling into a single expiry date, where one
    adverse move at settlement hits every position simultaneously."""

    # ---- capital ------------------------------------------------------
    max_position_margin: Optional[float] = 0.5
    """Coin, per trade. Also the sizing budget: engine/risk/sizing.py picks
    the contract count that fits inside this, rather than taking whatever
    size the order book happens to offer."""

    max_portfolio_margin: Optional[float] = 3.0
    """Coin, summed across every open position."""

    # ---- loss control -------------------------------------------------
    max_daily_loss: Optional[float] = 1.0
    """Coin of *realized* loss in one UTC day; halts new entries until the
    day rolls over."""

    max_drawdown: Optional[float] = 2.0
    """Coin of peak-to-trough decline in total equity (realized + unrealized).
    Unlike max_daily_loss this catches a book that is bleeding on open
    positions without having closed anything. Trips a persistent halt -
    see engine/risk/state.py."""

    # ---- exposure (greeks) --------------------------------------------
    max_portfolio_delta: Optional[float] = 5.0
    """Absolute net delta across the book, in coin-equivalent units.

    Delta is the one greek whose scale is unambiguous here: Deribit reports
    it on the standard [-1, +1] convention (verified against live data - a
    deep-ITM call reads ~0.9999, a deep-ITM put ~-0.9890), so summing
    signed delta x contracts gives 'how many coin of directional exposure
    am I actually carrying'. Ten short puts at +0.15 delta each is +1.5
    coin long - which is exactly the kind of quiet accumulation this cap
    exists to stop."""

    max_portfolio_vega: Optional[float] = None
    max_portfolio_gamma: Optional[float] = None
    max_portfolio_theta: Optional[float] = None
    """Default to None (off) on purpose. Deribit reports vega/gamma/theta in
    its own units, which this engine does not independently verify the way
    it does delta. They are still aggregated and reported by the monitoring
    layer - useful as relative magnitudes to watch - but turning one into a
    hard rejection means committing to a unit interpretation, so that stays
    an explicit opt-in rather than a default."""

    # ---- contract selection -------------------------------------------
    min_dte: Optional[int] = 1
    """Days to expiry. Excludes same-day expiries, where a position can gap
    through its stop straight into settlement with no chance to react."""

    max_dte: Optional[int] = 365

    min_contracts: float = 0.1
    """Deribit's minimum tradable option size. A trade sized below this by
    the risk budget is rejected outright rather than rounded up past it."""

    max_contracts_per_trade: Optional[float] = 5.0

    # ---- quality ------------------------------------------------------
    min_risk_reward: Optional[float] = None
    reject_unbounded_loss: bool = False
    """Off by default: under Deribit's coin settlement most credit strategies
    carry a genuinely unbounded nominal max loss (see engine/payoff.py), so
    rejecting on that alone would rule out nearly the whole strategy set.
    Desks size those by margin-at-risk instead, which is what the margin and
    delta caps above actually do."""

    require_fresh_underlying: bool = True
