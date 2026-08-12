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
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Dict, List, Optional

from engine.models import Opportunity
from engine.types import InstrumentType, Side
from logger import get_logger

from Data_Feeder.deribit_chain_models import DeribitOptionChainExtended

DEFAULT_STATE_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "state", "positions.json")

SCHEMA_VERSION = 2
"""2: per-position P&L fields (take_profit_pnl, stop_loss_pnl, realized_pnl)
are TOTALS. 1 (unversioned): they were per-contract. See _migrate_v1."""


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
    """A live or closed multi-leg position.

    UNIT CONVENTION: every money field on this object is a TOTAL for the
    position - already scaled by `contracts` - not a per-contract rate. That
    covers `margin_estimate`, `take_profit_pnl`, `stop_loss_pnl` and
    `realized_pnl`. The sole exception is `fees_per_contract`, which says so
    in its name and is scaled by `fees_total`.

    The convention matters because these numbers are compared against
    coin-denominated risk limits (RiskLimits.max_daily_loss, max_drawdown).
    A per-contract P&L measured against a total-denominated limit understates
    the loss by the contract multiplier, so the breakers trip late - a
    5-contract loser would have to lose 5x the configured limit before the
    daily-loss breaker noticed.

    `mark_to_market()` is the one per-contract *computation* here, and it is
    an implementation detail of `unrealized_pnl()`; callers outside this
    module should use the latter."""

    position_id: str
    strategy_type: str
    currency: str
    expiry_yyyymmdd: str
    legs: List[PositionLeg]
    opened_at: str
    net_debit: Optional[float] = None
    net_credit: Optional[float] = None
    margin_estimate: Optional[float] = None
    take_profit_pnl: Optional[float] = None  # coin, TOTAL - close when unrealized pnl reaches this
    stop_loss_pnl: Optional[float] = None  # coin, TOTAL, positive number - close when loss reaches this
    fees_per_contract: float = 0.0
    """Round-trip commission PER CONTRACT, in the settlement currency.

    The one deliberately per-contract number on this object, because that is
    what it natively is: a rate quoted per contract by engine/fees.py. It is
    scaled to a total by `fees_total` at the single point it is used - netted
    against realized P&L in PositionStore.close_position - so nothing
    downstream ever sees the per-contract form. See the class docstring for
    why every *other* money field here is a total.

    Booked in full at open rather than half now and half at close, because the
    engine's exits are unconditional: take-profit, stop-loss and expiry all
    end in a closing trade, so the second half is owed from the moment the
    first is."""

    settlement_currency: str = "BTC"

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

    @property
    def fees_total(self) -> float:
        """Round-trip commission for the whole position, which is what gets
        netted against its (total) realized P&L."""
        return self.fees_per_contract * self.contracts

    def unrealized_pnl(self, chain: "DeribitOptionChainExtended") -> Optional[float]:
        """Unrealized P&L in coin, TOTAL for the position.

        This is the number every caller wants: it is what the take-profit /
        stop-loss thresholds are compared against, what aggregates across the
        book (portfolio P&L, drawdown), and what shares units with the coin-
        denominated risk limits. Returns None when any leg is no longer
        quoted, which callers must treat as "unknown", never as zero."""
        per_contract = self.mark_to_market(chain)
        if per_contract is None:
            return None
        return per_contract * self.contracts

    def mark_to_market(self, chain: "DeribitOptionChainExtended") -> Optional[float]:
        """Unrealized P&L (coin, PER 1 CONTRACT) if closed right now at
        current top-of-book: a SELL leg closes by buying back at the current
        ask, a BUY leg closes by selling at the current bid.

        Per-contract because that is the natural unit of the quotes it reads.
        Prefer `unrealized_pnl()`, which scales this to the position total
        that the rest of the engine is denominated in."""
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
            version = raw.get("schema_version", 1)
            for pid, data in raw.get("positions", {}).items():
                legs = [PositionLeg(**leg) for leg in data.pop("legs")]
                position = Position(legs=legs, **data)
                if version < SCHEMA_VERSION:
                    self._migrate_v1(position)
                self._positions[pid] = position
            self._counter = raw.get("counter", len(self._positions))
            self.logger.info(f"Loaded {len(self._positions)} position(s) from {self.state_path}")
            if version < SCHEMA_VERSION and self._positions:
                self.logger.warning(
                    f"Migrated {len(self._positions)} position(s) from state schema v{version} to "
                    f"v{SCHEMA_VERSION}: P&L fields rescaled from per-contract to position totals."
                )
                self._persist()
        except (json.JSONDecodeError, TypeError, KeyError) as exc:
            self.logger.error(f"Failed to load position state from {self.state_path}: {exc}")

    @staticmethod
    def _migrate_v1(position: Position) -> None:
        """v1 stored the P&L fields per contract. Reading them as totals would
        silently rescale every threshold by the contract multiplier - a
        5-contract position would stop out at a fifth of its intended loss -
        so scale them on the way in rather than letting the units drift."""
        contracts = position.contracts
        for attr in ("take_profit_pnl", "stop_loss_pnl", "realized_pnl"):
            value = getattr(position, attr)
            if value is not None:
                setattr(position, attr, value * contracts)

    def _persist(self) -> None:
        payload = {
            "schema_version": SCHEMA_VERSION,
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

            # Everything Opportunity quotes - margin, credit, debit, fees -
            # is per 1 contract (see engine/margin.py, engine/fees.py). A
            # position's figures are those scaled by the size actually taken;
            # storing the per-contract form would understate real portfolio
            # exposure by the contract multiplier everywhere it is compared
            # against a coin-denominated limit. See the Position docstring.
            contracts = min((leg.volume for leg in legs_with_orders), default=0.0)
            total_margin = (opportunity.margin_estimate or 0.0) * contracts

            # Thresholds derive from the per-contract credit/debit, so they
            # get the same scaling: they are compared against
            # Position.unrealized_pnl(), which is a total.
            take_profit_pnl = None
            stop_loss_pnl = None
            credit = opportunity.net_credit
            debit = opportunity.net_debit
            if credit is not None and take_profit_pct is not None:
                take_profit_pnl = credit * take_profit_pct * contracts
            if credit is not None and stop_loss_multiplier is not None:
                stop_loss_pnl = credit * stop_loss_multiplier * contracts
            if debit is not None and take_profit_pct is not None:
                take_profit_pnl = debit * take_profit_pct * contracts

            # Commission stays per-contract on the object (it is a rate);
            # Position.fees_total scales it where it is netted.
            fees_per_contract = opportunity.fees_estimate or 0.0

            position = Position(
                position_id=position_id,
                strategy_type=opportunity.strategy_type.value,
                currency=opportunity.currency,
                fees_per_contract=fees_per_contract,
                settlement_currency=opportunity.settlement_currency,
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
        """`realized_pnl` is the TOTAL gross P&L for the position (coin), not
        a per-contract figure - see the Position docstring. None means the
        P&L is genuinely unknown (an expiry Deribit settled on its own), and
        is recorded as such rather than guessed at."""
        with self._lock:
            position = self._positions.get(position_id)
            if position is None:
                return None
            position.status = "CLOSED"
            position.closed_at = _now_iso()
            position.close_reason = reason
            # Commission is a real cost of the round trip, so what gets
            # recorded - and what feeds drawdown, the daily loss breaker and
            # every performance number - is P&L net of it.
            position.realized_pnl = (
                None if realized_pnl is None else realized_pnl - position.fees_total
            )
            self._persist()
            pnl_display = (
                f"{position.realized_pnl:.6f}" if position.realized_pnl is not None else "unknown"
            )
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
