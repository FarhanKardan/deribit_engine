"""
Durable multi-leg position tracking.

The legacy monitoring/multi_position_monitor.py keeps positions in a plain
in-memory dict - restart the process (crash, deploy, laptop sleep) and every
open position's metadata is gone even though the real position is still
open on Deribit. PositionStore instead persists to a JSON file after every
mutation (atomic write via temp-file-then-rename) so the engine can restart
and immediately know what it's still holding.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Dict, List, Optional

from engine.models import ExecutionLeg, Opportunity
from engine.types import InstrumentType, Side
from logger import get_logger

from Data_Feeder.deribit_chain_models import DeribitOptionChainExtended

DEFAULT_STATE_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "state", "positions.json")


def build_strike_lookup(chain: "DeribitOptionChainExtended", expiry_yyyymmdd: str) -> Dict[float, object]:
    """{strike price -> strike row} for one expiry, or {} if that expiry is
    no longer listed on the chain."""
    for expiry in chain.expiries:
        if expiry.expiry_yyyymmdd == expiry_yyyymmdd:
            return {s.strike: s for s in expiry.strikes}
    return {}


@dataclass
class PositionLeg:
    leg_type: str  # "CALL" | "PUT"
    side: str  # "BUY" | "SELL"
    strike: float
    contract_name: str
    entry_price: float  # coin, per 1 contract
    volume: float
    order_id: Optional[str] = None


@dataclass
class Position:
    position_id: str
    strategy_type: str
    currency: str
    expiry_yyyymmdd: str
    legs: List[PositionLeg]
    opened_at: str
    net_debit: Optional[float] = None
    net_credit: Optional[float] = None
    margin_estimate: Optional[float] = None
    take_profit_pnl: Optional[float] = None  # coin, per contract - close when unrealized pnl reaches this
    stop_loss_pnl: Optional[float] = None  # coin, per contract, positive number - close when loss reaches this
    status: str = "OPEN"  # "OPEN" | "CLOSED"
    closed_at: Optional[str] = None
    close_reason: Optional[str] = None
    realized_pnl: Optional[float] = None

    @property
    def contracts(self) -> float:
        """Position size. Every leg of a spread is opened at the same size,
        so the position's contract count is any leg's volume - min() simply
        makes that robust to a partially-filled leg."""
        return min((leg.volume for leg in self.legs), default=0.0)

    def unrealized_pnl(self, chain: "DeribitOptionChainExtended") -> Optional[float]:
        """Total unrealized P&L in coin, scaled by position size.

        mark_to_market() is deliberately per-contract, because that is the
        basis the take-profit / stop-loss thresholds are set on (they derive
        from net_credit, which is also per-contract). Anything aggregating
        across the book - portfolio P&L, drawdown - needs this scaled
        version instead, or a 5-contract loser counts the same as a
        0.1-contract one."""
        per_contract = self.mark_to_market(chain)
        if per_contract is None:
            return None
        return per_contract * self.contracts

    def mark_to_market(self, chain: "DeribitOptionChainExtended") -> Optional[float]:
        """Unrealized P&L (coin, per 1 contract) if closed right now at
        current top-of-book: a SELL leg closes by buying back at the current
        ask, a BUY leg closes by selling at the current bid."""
        strike_lookup = build_strike_lookup(chain, self.expiry_yyyymmdd)

        total = 0.0
        for leg in self.legs:
            strike = strike_lookup.get(leg.strike)
            if strike is None:
                return None
            is_call = leg.leg_type == InstrumentType.CALL.value
            if leg.side == Side.SELL.value:
                exit_price = strike.calls_ask_coin if is_call else strike.puts_ask_coin
                if exit_price is None:
                    return None
                total += leg.entry_price - exit_price  # collected then bought back
            else:
                exit_price = strike.calls_bid_coin if is_call else strike.puts_bid_coin
                if exit_price is None:
                    return None
                total += exit_price - leg.entry_price  # paid then sold
        return total


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class PositionStore:
    def __init__(self, state_path: str = DEFAULT_STATE_PATH):
        self.state_path = state_path
        self.logger = get_logger("portfolio")
        self._lock = threading.Lock()
        self._positions: Dict[str, Position] = {}
        self._counter = 0
        os.makedirs(os.path.dirname(self.state_path), exist_ok=True)
        self._load()

    def _load(self) -> None:
        if not os.path.exists(self.state_path):
            return
        try:
            with open(self.state_path, "r") as f:
                raw = json.load(f)
            for pid, data in raw.get("positions", {}).items():
                legs = [PositionLeg(**leg) for leg in data.pop("legs")]
                self._positions[pid] = Position(legs=legs, **data)
            self._counter = raw.get("counter", len(self._positions))
            self.logger.info(f"Loaded {len(self._positions)} position(s) from {self.state_path}")
        except (json.JSONDecodeError, TypeError, KeyError) as exc:
            self.logger.error(f"Failed to load position state from {self.state_path}: {exc}")

    def _persist(self) -> None:
        payload = {
            "counter": self._counter,
            "positions": {pid: asdict(pos) for pid, pos in self._positions.items()},
        }
        directory = os.path.dirname(self.state_path)
        fd, tmp_path = tempfile.mkstemp(dir=directory, prefix=".positions_", suffix=".tmp")
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(payload, f, indent=2, default=str)
            os.replace(tmp_path, self.state_path)  # atomic on POSIX
        except Exception:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
            raise

    def open_position(
        self,
        opportunity: Opportunity,
        legs_with_orders: List[PositionLeg],
        *,
        take_profit_pct: Optional[float] = None,
        stop_loss_multiplier: Optional[float] = None,
    ) -> Position:
        with self._lock:
            self._counter += 1
            position_id = f"{opportunity.currency}_{opportunity.expiry_yyyymmdd}_{opportunity.strategy_type.value}_{self._counter:04d}"

            take_profit_pnl = None
            stop_loss_pnl = None
            credit = opportunity.net_credit
            debit = opportunity.net_debit
            if credit is not None and take_profit_pct is not None:
                take_profit_pnl = credit * take_profit_pct
            if credit is not None and stop_loss_multiplier is not None:
                stop_loss_pnl = credit * stop_loss_multiplier
            if debit is not None and take_profit_pct is not None:
                take_profit_pnl = debit * take_profit_pct

            # Opportunity.margin_estimate is quoted per 1 contract (see
            # engine/margin.py). A position's margin is that scaled by the
            # size actually taken - storing the per-contract figure here
            # would understate real portfolio exposure by the contract
            # multiplier everywhere total_open_margin() is used.
            contracts = min((leg.volume for leg in legs_with_orders), default=0.0)
            per_contract_margin = opportunity.margin_estimate or 0.0
            total_margin = per_contract_margin * contracts

            position = Position(
                position_id=position_id,
                strategy_type=opportunity.strategy_type.value,
                currency=opportunity.currency,
                expiry_yyyymmdd=opportunity.expiry_yyyymmdd,
                legs=legs_with_orders,
                opened_at=_now_iso(),
                net_debit=debit,
                net_credit=credit,
                margin_estimate=total_margin,
                take_profit_pnl=take_profit_pnl,
                stop_loss_pnl=stop_loss_pnl,
            )
            self._positions[position_id] = position
            self._persist()
            self.logger.info(f"Opened position {position_id} ({len(legs_with_orders)} leg(s))")
            return position

    def close_position(self, position_id: str, *, realized_pnl: Optional[float], reason: str) -> Optional[Position]:
        with self._lock:
            position = self._positions.get(position_id)
            if position is None:
                return None
            position.status = "CLOSED"
            position.closed_at = _now_iso()
            position.close_reason = reason
            position.realized_pnl = realized_pnl
            self._persist()
            pnl_display = f"{realized_pnl:.6f}" if realized_pnl is not None else "unknown"
            self.logger.info(f"Closed position {position_id}: {reason} (pnl={pnl_display})")
            return position

    def get_open_positions(self) -> List[Position]:
        with self._lock:
            return [p for p in self._positions.values() if p.status == "OPEN"]

    def get_closed_positions(self) -> List[Position]:
        with self._lock:
            return [p for p in self._positions.values() if p.status == "CLOSED"]

    def get_position(self, position_id: str) -> Optional[Position]:
        with self._lock:
            return self._positions.get(position_id)

    def total_open_margin(self) -> float:
        return sum(p.margin_estimate or 0.0 for p in self.get_open_positions())

    def open_position_count(self) -> int:
        return len(self.get_open_positions())
