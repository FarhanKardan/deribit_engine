"""
Risk state that has to outlive the process.

A circuit breaker that forgets it tripped the moment you restart is not a
circuit breaker. If the engine halts on drawdown and then crashes (or is
redeployed, or the machine sleeps), the next start must come back halted -
otherwise the failure mode is exactly backwards: the worse things are going,
the more likely something restarts and quietly resumes trading.

Clearing a halt is therefore a deliberate operator action
(`run_engine.py --reset-risk-halt`), never an automatic consequence of
starting up.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Optional

from logger import get_logger

DEFAULT_RISK_STATE_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "state", "risk_state.json"
)


def _utc_today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class RiskStateData:
    pnl_date: str = ""
    realized_today: float = 0.0
    cumulative_realized: float = 0.0
    peak_equity: float = 0.0
    halted: bool = False
    halt_reason: Optional[str] = None
    halted_at: Optional[str] = None


class RiskState:
    """Persistent daily-PnL, equity-peak and halt tracking."""

    def __init__(self, state_path: str = DEFAULT_RISK_STATE_PATH, *, persist: bool = True):
        self.state_path = state_path
        self.persist_enabled = persist
        self.logger = get_logger("risk_state")
        self._lock = threading.RLock()
        self.data = RiskStateData(pnl_date=_utc_today())
        if persist:
            os.makedirs(os.path.dirname(self.state_path), exist_ok=True)
            self._load()

    # ---- persistence ---------------------------------------------------

    def _load(self) -> None:
        if not os.path.exists(self.state_path):
            return
        try:
            with open(self.state_path, "r") as f:
                raw = json.load(f)
            self.data = RiskStateData(**raw)
            if self.data.halted:
                self.logger.error(
                    f"Loaded a HALTED risk state ({self.data.halt_reason}, tripped {self.data.halted_at}). "
                    f"No new positions will be opened until it is cleared with --reset-risk-halt."
                )
        except (json.JSONDecodeError, TypeError, KeyError) as exc:
            self.logger.error(f"Failed to load risk state from {self.state_path}: {exc} - starting fresh")
            self.data = RiskStateData(pnl_date=_utc_today())

    def _persist(self) -> None:
        if not self.persist_enabled:
            return
        directory = os.path.dirname(self.state_path)
        fd, tmp_path = tempfile.mkstemp(dir=directory, prefix=".risk_", suffix=".tmp")
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(asdict(self.data), f, indent=2)
            os.replace(tmp_path, self.state_path)  # atomic on POSIX
        except Exception:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
            raise

    # ---- daily roll ----------------------------------------------------

    def roll_day_if_needed(self) -> None:
        """UTC, not local time - Deribit's trading day is UTC-based, and a
        'daily' breaker keyed to the host's timezone rolls over at the wrong
        moment."""
        today = _utc_today()
        with self._lock:
            if today != self.data.pnl_date:
                self.logger.info(
                    f"New UTC trading day ({today}); daily realized PnL reset "
                    f"(previous day closed at {self.data.realized_today:.6f})"
                )
                self.data.pnl_date = today
                self.data.realized_today = 0.0
                self._persist()

    # ---- mutations -----------------------------------------------------

    def record_realized_pnl(self, pnl_coin: float) -> None:
        self.roll_day_if_needed()
        with self._lock:
            self.data.realized_today += pnl_coin
            self.data.cumulative_realized += pnl_coin
            self._persist()

    def update_equity(self, unrealized_pnl: float) -> float:
        """Equity = all-time realized + current unrealized. Returns the
        current peak-to-trough drawdown (>= 0)."""
        with self._lock:
            equity = self.data.cumulative_realized + unrealized_pnl
            if equity > self.data.peak_equity:
                self.data.peak_equity = equity
                self._persist()
            return max(self.data.peak_equity - equity, 0.0)

    def halt(self, reason: str) -> None:
        with self._lock:
            if self.data.halted:
                return
            self.data.halted = True
            self.data.halt_reason = reason
            self.data.halted_at = _now_iso()
            self._persist()
            self.logger.error(f"RISK HALT ENGAGED: {reason}. New entries are blocked until --reset-risk-halt.")

    def clear_halt(self) -> bool:
        with self._lock:
            if not self.data.halted:
                return False
            previous = self.data.halt_reason
            self.data.halted = False
            self.data.halt_reason = None
            self.data.halted_at = None
            self._persist()
            self.logger.warning(f"Risk halt cleared by operator (was: {previous})")
            return True

    # ---- reads ---------------------------------------------------------

    @property
    def is_halted(self) -> bool:
        return self.data.halted

    @property
    def realized_today(self) -> float:
        self.roll_day_if_needed()
        return self.data.realized_today
