"""
Portfolio metrics: what the book looks like right now, and how it has done.

Everything here is derived on demand from the position store and the current
chain rather than accumulated in counters. That is deliberate - counters
drift the moment a process restarts or a position is closed out of band,
whereas a derivation from persisted state is always consistent with what the
engine actually holds.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Dict, List, Optional

from engine.risk.context import PortfolioContext
from engine.risk.greeks import PortfolioGreeks


@dataclass(frozen=True)
class PerformanceStats:
    closed: int = 0
    wins: int = 0
    losses: int = 0
    unreconciled: int = 0
    """Closed with an unknown P&L - expired positions Deribit settled on its
    own (see TradingEngine._reconcile_expired_position). Counted separately
    so they never quietly inflate or deflate the win rate."""
    total_realized: float = 0.0
    avg_win: Optional[float] = None
    avg_loss: Optional[float] = None
    best: Optional[float] = None
    worst: Optional[float] = None
    """Every figure here is in coin and is a position TOTAL net of commission,
    the same units as RiskState.cumulative_realized - so `total_realized` and
    the cumulative realized on a snapshot are directly comparable. See the
    Position docstring for the convention."""

    @property
    def win_rate(self) -> Optional[float]:
        decided = self.wins + self.losses
        return None if decided == 0 else self.wins / decided

    def as_dict(self) -> dict:
        return {
            "closed": self.closed,
            "wins": self.wins,
            "losses": self.losses,
            "unreconciled": self.unreconciled,
            "win_rate": None if self.win_rate is None else round(self.win_rate, 4),
            "total_realized": round(self.total_realized, 6),
            "avg_win": None if self.avg_win is None else round(self.avg_win, 6),
            "avg_loss": None if self.avg_loss is None else round(self.avg_loss, 6),
            "best": None if self.best is None else round(self.best, 6),
            "worst": None if self.worst is None else round(self.worst, 6),
        }


@dataclass(frozen=True)
class PortfolioSnapshot:
    timestamp: str
    currency: str
    underlying_price: Optional[float]

    open_positions: int
    total_margin: float
    positions_unpriced: int

    unrealized_pnl: float
    realized_today: float
    cumulative_realized: float
    equity: float
    peak_equity: float
    drawdown: float

    greeks: PortfolioGreeks
    per_strategy: Dict[str, dict] = field(default_factory=dict)
    per_expiry: Dict[str, int] = field(default_factory=dict)
    performance: PerformanceStats = field(default_factory=PerformanceStats)

    def format_line(self) -> str:
        """One compact line for periodic status logging."""
        spot = "n/a" if self.underlying_price is None else f"{self.underlying_price:,.0f}"
        wr = self.performance.win_rate
        wr_txt = "n/a" if wr is None else f"{wr:.0%}"
        stale = f" unpriced={self.positions_unpriced}" if self.positions_unpriced else ""
        return (
            f"{self.currency}@{spot} | pos={self.open_positions}{stale} "
            f"margin={self.total_margin:.4f} | unreal={self.unrealized_pnl:+.4f} "
            f"real_today={self.realized_today:+.4f} equity={self.equity:+.4f} dd={self.drawdown:.4f} "
            f"| delta={self.greeks.delta:+.3f} vega={self.greeks.vega:+.2f} "
            f"| closed={self.performance.closed} win={wr_txt}"
        )

    def as_dict(self) -> dict:
        return {
            "timestamp": self.timestamp,
            "currency": self.currency,
            "underlying_price": self.underlying_price,
            "open_positions": self.open_positions,
            "total_margin": round(self.total_margin, 6),
            "positions_unpriced": self.positions_unpriced,
            "unrealized_pnl": round(self.unrealized_pnl, 6),
            "realized_today": round(self.realized_today, 6),
            "cumulative_realized": round(self.cumulative_realized, 6),
            "equity": round(self.equity, 6),
            "peak_equity": round(self.peak_equity, 6),
            "drawdown": round(self.drawdown, 6),
            "greeks": self.greeks.as_dict(),
            "per_strategy": self.per_strategy,
            "per_expiry": self.per_expiry,
            "performance": self.performance.as_dict(),
        }


class MetricsCollector:
    def __init__(self, store):
        self.store = store

    def performance(self) -> PerformanceStats:
        closed = self.store.get_closed_positions()
        wins: List[float] = []
        losses: List[float] = []
        unreconciled = 0

        for position in closed:
            pnl = position.realized_pnl  # total, net of fees
            if pnl is None:
                unreconciled += 1
            elif pnl >= 0:
                wins.append(pnl)
            else:
                losses.append(pnl)

        decided = wins + losses
        return PerformanceStats(
            closed=len(closed),
            wins=len(wins),
            losses=len(losses),
            unreconciled=unreconciled,
            total_realized=sum(decided),
            avg_win=(sum(wins) / len(wins)) if wins else None,
            avg_loss=(sum(losses) / len(losses)) if losses else None,
            best=max(decided) if decided else None,
            worst=min(decided) if decided else None,
        )

    def snapshot(self, chain, portfolio: PortfolioContext, risk_state) -> PortfolioSnapshot:
        per_strategy: Dict[str, dict] = defaultdict(lambda: {"count": 0, "margin": 0.0, "unrealized": 0.0})
        for position in self.store.get_open_positions():
            bucket = per_strategy[position.strategy_type]
            bucket["count"] += 1
            bucket["margin"] = round(bucket["margin"] + (position.margin_estimate or 0.0), 6)
            pnl = position.unrealized_pnl(chain)
            if pnl is not None:
                bucket["unrealized"] = round(bucket["unrealized"] + pnl, 6)

        equity = risk_state.data.cumulative_realized + portfolio.unrealized_pnl
        return PortfolioSnapshot(
            timestamp=datetime.now(timezone.utc).isoformat(),
            currency=chain.currency or chain.symbol or "",
            underlying_price=chain.underlying_price,
            open_positions=portfolio.open_position_count,
            total_margin=portfolio.total_margin,
            positions_unpriced=portfolio.positions_unpriced,
            unrealized_pnl=portfolio.unrealized_pnl,
            realized_today=risk_state.realized_today,
            cumulative_realized=risk_state.data.cumulative_realized,
            equity=equity,
            peak_equity=risk_state.data.peak_equity,
            drawdown=max(risk_state.data.peak_equity - equity, 0.0),
            greeks=portfolio.greeks,
            per_strategy=dict(per_strategy),
            per_expiry=dict(portfolio.positions_per_expiry),
            performance=self.performance(),
        )
