"""
The entry-time risk gate.

One question, asked once per candidate: given everything currently open, is
it safe to add this - and if so, at what size? Position-level *exit* rules
(take-profit, stop-loss) deliberately live elsewhere, on Position in
engine/portfolio.py; mixing "should I open this" with "should I close that"
in one class is how risk logic turns into a ball of mud.

Checks run cheapest-and-most-decisive first, so a halted engine or a
breached daily loss short-circuits before anything computes greeks.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, Tuple

from engine.risk.context import PortfolioContext
from engine.risk.greeks import opportunity_greeks
from engine.risk.limits import RiskLimits
from engine.risk.sizing import SizingDecision, size_opportunity
from engine.risk.state import RiskState
from engine.types import is_inf
from logger import get_logger


@dataclass(frozen=True)
class RiskDecision:
    approved: bool
    reason: str
    sizing: Optional[SizingDecision] = None

    def __bool__(self) -> bool:
        return self.approved


class RiskManager:
    def __init__(
        self,
        limits: Optional[RiskLimits] = None,
        *,
        state: Optional[RiskState] = None,
        state_path: Optional[str] = None,
        persist_state: bool = True,
    ):
        self.limits = limits or RiskLimits()
        self.logger = get_logger("risk_manager")
        if state is not None:
            self.state = state
        elif state_path is not None:
            self.state = RiskState(state_path, persist=persist_state)
        else:
            self.state = RiskState(persist=persist_state)

    # ---- portfolio-level checks (per cycle) ----------------------------

    def record_realized_pnl(self, pnl_coin: float) -> None:
        self.state.record_realized_pnl(pnl_coin)

    def daily_loss_breached(self) -> bool:
        if self.limits.max_daily_loss is None:
            return False
        return self.state.realized_today <= -abs(self.limits.max_daily_loss)

    @property
    def is_halted(self) -> bool:
        return self.state.is_halted

    def check_drawdown(self, unrealized_pnl: float) -> Tuple[bool, float]:
        """Update the equity peak and halt if the peak-to-trough decline has
        blown through the limit. Returns (breached, current_drawdown)."""
        drawdown = self.state.update_equity(unrealized_pnl)
        if self.limits.max_drawdown is None:
            return False, drawdown
        if drawdown >= abs(self.limits.max_drawdown):
            self.state.halt(f"max drawdown exceeded ({drawdown:.6f} >= {self.limits.max_drawdown})")
            return True, drawdown
        return False, drawdown

    # ---- candidate assessment ------------------------------------------

    def assess(self, opportunity, portfolio: PortfolioContext) -> RiskDecision:
        blocked = self._blocking_reason(opportunity, portfolio)
        if blocked is not None:
            return RiskDecision(False, blocked)

        sizing = size_opportunity(
            opportunity, self.limits, open_portfolio_margin=portfolio.total_margin
        )
        if not sizing.tradable:
            return RiskDecision(False, f"not sizable: {sizing.reason}", sizing)

        greek_block = self._greek_reason(opportunity, portfolio, sizing.contracts)
        if greek_block is not None:
            return RiskDecision(False, greek_block, sizing)

        return RiskDecision(True, sizing.reason, sizing)

    def _blocking_reason(self, opportunity, portfolio: PortfolioContext) -> Optional[str]:
        if self.state.is_halted:
            return f"engine is halted: {self.state.data.halt_reason}"

        if self.daily_loss_breached():
            return f"daily loss circuit breaker tripped (realized {self.state.realized_today:.6f})"

        if portfolio.open_position_count >= self.limits.max_concurrent_positions:
            return f"max concurrent positions reached ({self.limits.max_concurrent_positions})"

        overlap = {leg.contract_name for leg in opportunity.legs} & portfolio.open_contract_names
        if overlap:
            return f"already holding {sorted(overlap)}"

        if self.limits.require_fresh_underlying and not (opportunity.underlying_price or 0) > 0:
            return "no usable underlying price"

        dte = opportunity.remaining_days_to_expiry
        if dte is not None:
            if self.limits.min_dte is not None and dte < self.limits.min_dte:
                return f"{dte} DTE is below the {self.limits.min_dte}-day minimum"
            if self.limits.max_dte is not None and dte > self.limits.max_dte:
                return f"{dte} DTE exceeds the {self.limits.max_dte}-day maximum"

        if self.limits.max_positions_per_expiry is not None:
            held = portfolio.positions_per_expiry.get(opportunity.expiry_yyyymmdd, 0)
            if held >= self.limits.max_positions_per_expiry:
                return (
                    f"already holding {held} position(s) expiring {opportunity.expiry_yyyymmdd}, "
                    f"at the {self.limits.max_positions_per_expiry} per-expiry cap"
                )

        if self.limits.reject_unbounded_loss and is_inf(opportunity.max_loss):
            return "unbounded max_loss rejected by policy (reject_unbounded_loss=True)"

        if self.limits.min_risk_reward is not None:
            rr = opportunity.risk_reward
            # An unbounded or undefined risk/reward is not penalised here -
            # that is reject_unbounded_loss's job. Conflating the two would
            # reject nearly every credit strategy on Deribit.
            if rr is not None and not is_inf(rr) and rr < self.limits.min_risk_reward:
                return f"risk_reward {rr:.4f} below the {self.limits.min_risk_reward} minimum"

        return None

    def _greek_reason(self, opportunity, portfolio: PortfolioContext, contracts: float) -> Optional[str]:
        added = opportunity_greeks(opportunity, contracts)
        checks = (
            ("delta", self.limits.max_portfolio_delta, portfolio.greeks.delta, added.delta),
            ("vega", self.limits.max_portfolio_vega, portfolio.greeks.vega, added.vega),
            ("gamma", self.limits.max_portfolio_gamma, portfolio.greeks.gamma, added.gamma),
            ("theta", self.limits.max_portfolio_theta, portfolio.greeks.theta, added.theta),
        )
        for name, cap, current, delta_added in checks:
            if cap is None:
                continue
            projected = current + delta_added
            if abs(projected) > abs(cap):
                return (
                    f"projected portfolio {name} {projected:+.4f} would exceed the "
                    f"{cap} cap (currently {current:+.4f})"
                )
        return None
