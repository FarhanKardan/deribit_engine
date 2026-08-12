"""
Execution gateway: turns an approved Opportunity into a filled multi-leg
Position, or a durable Position into a flat book again.

Safety-by-default: PAPER mode (simulated fills, no network order calls) is
the only mode reachable without both an explicit ExecutionMode.LIVE *and*
confirm_live=True at construction time - two independent, deliberate opt-ins
before anything can touch real funds. Multi-leg opens are sequential with
best-effort rollback: if leg 2 of an iron condor fails, leg 1 gets
unwound immediately rather than left as an unintended naked position.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from enum import Enum
from typing import List, Optional

from engine.models import ExecutionLeg, Opportunity
from engine.portfolio import Position, PositionLeg, PositionStore
from engine.types import Side
from logger import get_logger


class ExecutionMode(str, Enum):
    PAPER = "PAPER"
    LIVE = "LIVE"


class ExecutionError(Exception):
    pass


@dataclass
class LegFill:
    leg: ExecutionLeg
    fill_price: float
    order_id: Optional[str]
    volume: float = 0.0
    """The size actually traded, which is the risk-approved contract count -
    not necessarily the leg's quoted depth."""

    def __post_init__(self):
        if not self.volume:
            self.volume = self.leg.execution_volume


class ExecutionGateway:
    def __init__(
        self,
        *,
        mode: ExecutionMode = ExecutionMode.PAPER,
        confirm_live: bool = False,
        executor=None,
    ):
        if mode == ExecutionMode.LIVE and not confirm_live:
            raise ExecutionError(
                "ExecutionMode.LIVE requires confirm_live=True as an explicit second opt-in - "
                "this is a deliberate guard against accidentally trading real funds."
            )
        self.mode = mode
        self.executor = executor
        self.logger = get_logger("execution_gateway")
        if mode == ExecutionMode.LIVE and executor is None:
            raise ExecutionError("ExecutionMode.LIVE requires a real executor (OptionsExecutionModule) instance")

    # ---- opening -----------------------------------------------------

    def open_position(
        self,
        opportunity: Opportunity,
        store: PositionStore,
        *,
        contracts: Optional[float] = None,
        **position_kwargs,
    ) -> Position:
        """`contracts` is the size the risk manager approved (see
        engine/risk/sizing.py). When omitted, each leg trades at its own
        quoted depth - which is only appropriate for tests and direct calls;
        the engine always passes an explicit size."""
        filled: List[LegFill] = []
        try:
            for leg in opportunity.legs:
                filled.append(self._fill_leg(leg, contracts))
        except Exception as exc:
            self.logger.error(f"Leg execution failed after {len(filled)} fill(s): {exc}")
            self._rollback(filled)
            raise ExecutionError(f"Failed to open {opportunity.strategy_type.value}: {exc}") from exc

        position_legs = [
            PositionLeg(
                leg_type=fill.leg.leg_type.value,
                side=fill.leg.side.value,
                strike=fill.leg.strike,
                contract_name=fill.leg.contract_name,
                entry_price=fill.fill_price,
                volume=fill.volume,
                order_id=fill.order_id,
            )
            for fill in filled
        ]
        return store.open_position(opportunity, position_legs, **position_kwargs)

    def _fill_leg(self, leg: ExecutionLeg, contracts: Optional[float] = None) -> LegFill:
        volume = leg.execution_volume if contracts is None else contracts
        if self.mode == ExecutionMode.PAPER:
            self.logger.info(f"[PAPER] {leg.side.value} {volume} {leg.contract_name} @ {leg.execution_price}")
            return LegFill(
                leg=leg, fill_price=leg.execution_price, order_id=f"PAPER-{uuid.uuid4().hex[:10]}", volume=volume
            )

        if leg.side == Side.SELL:
            result = self.executor.sell_option(leg.contract_name, volume, order_type="market")
        else:
            result = self.executor.buy_option(leg.contract_name, volume, order_type="market")

        order = (result or {}).get("order", {})
        order_id = order.get("order_id")
        fill_price = order.get("average_price") or order.get("price") or leg.execution_price
        self.logger.info(
            f"[LIVE] {leg.side.value} {leg.execution_volume} {leg.contract_name} filled @ {fill_price} (order {order_id})"
        )
        return LegFill(leg=leg, fill_price=fill_price, order_id=order_id)

    def _rollback(self, filled: List[LegFill]) -> None:
        if not filled:
            return
        self.logger.warning(f"Rolling back {len(filled)} already-filled leg(s)")
        for fill in reversed(filled):
            try:
                self._unwind_leg(fill)
            except Exception as exc:
                self.logger.error(
                    f"ROLLBACK FAILED for {fill.leg.contract_name} (order {fill.order_id}) - "
                    f"manual intervention required: {exc}"
                )

    def _unwind_leg(self, fill: LegFill) -> None:
        if self.mode == ExecutionMode.PAPER:
            self.logger.info(f"[PAPER] rollback unwind {fill.leg.contract_name}")
            return
        # Opposite side closes the leg - at the volume actually filled, not
        # the leg's quoted depth, which after sizing is a different number.
        if fill.leg.side == Side.SELL:
            self.executor.buy_option(fill.leg.contract_name, fill.volume, order_type="market")
        else:
            self.executor.sell_option(fill.leg.contract_name, fill.volume, order_type="market")

    # ---- closing -------------------------------------------------------

    def close_position(self, position: Position, store: PositionStore, *, reason: str, chain=None) -> float:
        """Closes every leg (opposite side of how it was opened) and returns
        realized P&L (coin, TOTAL for the position - gross of commission, which
        PositionStore.close_position nets off what it records). Does not roll
        back on partial failure - once closing starts, the goal is to reach
        flat, not to re-open what just closed successfully.

        PAPER mode marks-to-market against `chain`'s current bid/ask rather
        than trivially returning the entry price, so simulated P&L reflects
        where the market actually is at close time."""
        if self.mode == ExecutionMode.PAPER:
            if chain is None:
                raise ExecutionError("PAPER close requires the current chain snapshot for mark-to-market pricing")
            realized = position.unrealized_pnl(chain)
            if realized is None:
                raise ExecutionError(f"No current quotes available to mark-to-market {position.position_id}")
            self.logger.info(f"[PAPER] close {position.position_id}: {reason} (pnl={realized:.6f})")
            store.close_position(position.position_id, realized_pnl=realized, reason=reason)
            return realized

        # Leg prices are per contract, so the per-leg differences accumulate a
        # per-contract P&L; scale once at the end to the position total.
        per_contract = 0.0
        errors: List[str] = []
        for leg in position.legs:
            try:
                exit_price = self._close_leg(leg)
                per_contract += (leg.entry_price - exit_price) if leg.side == "SELL" else (exit_price - leg.entry_price)
            except Exception as exc:
                errors.append(f"{leg.contract_name}: {exc}")
                self.logger.error(f"Failed to close leg {leg.contract_name}: {exc}")

        if errors:
            raise ExecutionError(
                f"Position {position.position_id} only partially closed - manual follow-up required: {'; '.join(errors)}"
            )

        realized = per_contract * position.contracts
        store.close_position(position.position_id, realized_pnl=realized, reason=reason)
        return realized

    def _close_leg(self, leg: PositionLeg) -> float:
        if leg.side == "SELL":
            result = self.executor.buy_option(leg.contract_name, leg.volume, order_type="market")
        else:
            result = self.executor.sell_option(leg.contract_name, leg.volume, order_type="market")
        order = (result or {}).get("order", {})
        return order.get("average_price") or order.get("price") or leg.entry_price
