"""
A snapshot of everything the risk gate needs to know about the current book.

Built once per cycle and reused across every candidate. That matters for
more than speed: evaluating ten candidates against ten slightly different
views of the portfolio (because positions closed midway through the loop)
is how inconsistent limit decisions happen. One snapshot, one consistent
answer.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from typing import Dict, FrozenSet

from engine.risk.greeks import PortfolioGreeks, compute_portfolio_greeks


@dataclass(frozen=True)
class PortfolioContext:
    open_position_count: int = 0
    total_margin: float = 0.0
    open_contract_names: FrozenSet[str] = frozenset()
    positions_per_expiry: Dict[str, int] = field(default_factory=dict)
    greeks: PortfolioGreeks = field(default_factory=PortfolioGreeks)
    unrealized_pnl: float = 0.0
    positions_unpriced: int = 0
    """Open positions whose legs are no longer quoted, so their mark and
    greeks could not be computed. Reported rather than silently treated as
    zero - see PortfolioGreeks.legs_unpriced."""

    @classmethod
    def build(cls, store, chain) -> "PortfolioContext":
        positions = store.get_open_positions()

        unrealized = 0.0
        unpriced = 0
        for position in positions:
            pnl = position.unrealized_pnl(chain)
            if pnl is None:
                unpriced += 1
            else:
                unrealized += pnl

        return cls(
            open_position_count=len(positions),
            total_margin=sum(p.margin_estimate or 0.0 for p in positions),
            open_contract_names=frozenset(leg.contract_name for p in positions for leg in p.legs),
            positions_per_expiry=dict(Counter(p.expiry_yyyymmdd for p in positions)),
            greeks=compute_portfolio_greeks(positions, chain),
            unrealized_pnl=unrealized,
            positions_unpriced=unpriced,
        )
