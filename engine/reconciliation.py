"""
Does what we think we hold match what the exchange says we hold?

`PositionStore` is a local JSON file. It is the engine's entire notion of its
own book, and there are several ordinary ways for it to drift out of step
with reality:

  * the process dies between placing an order and recording the fill
  * someone trades the same account by hand, or from another tool
  * an order partially fills and the remainder is left resting
  * a multi-leg rollback fails, leaving a leg on the exchange that the
    engine has no record of

Every one of those ends with the engine confidently reasoning about a book
that does not exist. It sizes against the wrong margin, applies stop-losses
to positions it no longer has, and - worst - carries exposure it does not
know about, so no limit in engine/risk/ can see it.

This module is the check. The comparison itself is a pure function over two
lists so it can be tested exhaustively without a network or an account; the
fetching and the response to a mismatch live in the caller.

Sign convention: size is signed throughout, positive long / negative short,
matching Deribit's own `size` field on private/get_positions.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Dict, Iterable, List, Optional

from engine.types import Side

SIZE_TOLERANCE = 1e-6
"""Contract sizes are decimal (0.1 steps on Deribit), so compare with a
tolerance rather than exact equality - float arithmetic on 0.1 does not
deserve to trip a trading halt."""


class Discrepancy:
    ORPHAN = "ORPHAN"
    """The exchange holds something the engine has no record of. The most
    serious kind: unknown, unmanaged exposure that no risk limit can see."""

    MISSING = "MISSING"
    """The engine believes it holds something the exchange does not. Usually
    settled or closed out of band - the position is gone, but its realized
    P&L is unknown."""

    SIZE_MISMATCH = "SIZE_MISMATCH"
    """Both agree the position exists but disagree on size - a partial fill,
    or a partial manual close."""


@dataclass(frozen=True)
class ExchangePosition:
    instrument_name: str
    size: float

    @classmethod
    def from_api(cls, row: dict) -> "ExchangePosition":
        """Deribit reports `size` already signed for options - negative when
        short. It also sends a redundant `direction` field, and we use it to
        check that assumption rather than trust it: if the two ever disagree,
        `direction` wins.

        This is not paranoia for its own sake. If `size` ever arrived unsigned,
        every short position would read as long, and reconciliation - the thing
        meant to catch a wrong book - would quietly report a wrong book as
        correct. `direction` is unambiguous, so it is the safer tiebreak."""
        size = float(row.get("size") or 0.0)
        direction = str(row.get("direction") or "").lower()
        if direction == "sell" and size > 0:
            size = -size
        elif direction == "buy" and size < 0:
            size = -size
        return cls(instrument_name=row["instrument_name"], size=size)


@dataclass(frozen=True)
class Finding:
    kind: str
    instrument_name: str
    local_size: float
    exchange_size: float

    @property
    def detail(self) -> str:
        if self.kind == Discrepancy.ORPHAN:
            return (
                f"{self.instrument_name}: exchange holds {self.exchange_size:+g} that the engine "
                f"has no record of"
            )
        if self.kind == Discrepancy.MISSING:
            return (
                f"{self.instrument_name}: engine expects {self.local_size:+g} but the exchange "
                f"holds none"
            )
        return (
            f"{self.instrument_name}: engine expects {self.local_size:+g}, exchange holds "
            f"{self.exchange_size:+g}"
        )

    def as_dict(self) -> dict:
        return {
            "kind": self.kind,
            "instrument_name": self.instrument_name,
            "local_size": self.local_size,
            "exchange_size": self.exchange_size,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class ReconciliationReport:
    checked_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    local_instruments: int = 0
    exchange_instruments: int = 0
    findings: List[Finding] = field(default_factory=list)

    @property
    def is_clean(self) -> bool:
        return not self.findings

    def summary(self) -> str:
        if self.is_clean:
            return (
                f"book matches the exchange ({self.local_instruments} instrument(s) checked)"
            )
        kinds = defaultdict(int)
        for f in self.findings:
            kinds[f.kind] += 1
        counts = ", ".join(f"{n} {kind.lower().replace('_', ' ')}" for kind, n in sorted(kinds.items()))
        return f"{len(self.findings)} discrepancy/ies ({counts})"

    def as_dict(self) -> dict:
        return {
            "checked_at": self.checked_at,
            "local_instruments": self.local_instruments,
            "exchange_instruments": self.exchange_instruments,
            "is_clean": self.is_clean,
            "summary": self.summary(),
            "findings": [f.as_dict() for f in self.findings],
        }


def local_exposure(positions: Iterable) -> Dict[str, float]:
    """Signed contracts per instrument across every open local position.

    Summed rather than taken per position: the same instrument can in
    principle appear in more than one position, and what the exchange reports
    is the net."""
    exposure: Dict[str, float] = defaultdict(float)
    for position in positions:
        for leg in position.legs:
            sign = 1.0 if leg.side == Side.BUY.value else -1.0
            exposure[leg.contract_name] += sign * leg.volume
    return {name: size for name, size in exposure.items() if abs(size) > SIZE_TOLERANCE}


def exchange_exposure(rows: Iterable) -> Dict[str, float]:
    exposure: Dict[str, float] = defaultdict(float)
    for row in rows:
        pos = row if isinstance(row, ExchangePosition) else ExchangePosition.from_api(row)
        exposure[pos.instrument_name] += pos.size
    return {name: size for name, size in exposure.items() if abs(size) > SIZE_TOLERANCE}


def reconcile(local_positions: Iterable, exchange_rows: Iterable) -> ReconciliationReport:
    """Compare the engine's book against the exchange's."""
    local = local_exposure(local_positions)
    remote = exchange_exposure(exchange_rows)

    findings: List[Finding] = []
    for name in sorted(set(local) | set(remote)):
        local_size = local.get(name, 0.0)
        remote_size = remote.get(name, 0.0)

        if abs(local_size - remote_size) <= SIZE_TOLERANCE:
            continue

        if abs(local_size) <= SIZE_TOLERANCE:
            kind = Discrepancy.ORPHAN
        elif abs(remote_size) <= SIZE_TOLERANCE:
            kind = Discrepancy.MISSING
        else:
            kind = Discrepancy.SIZE_MISMATCH

        findings.append(Finding(kind, name, local_size, remote_size))

    return ReconciliationReport(
        local_instruments=len(local),
        exchange_instruments=len(remote),
        findings=findings,
    )
