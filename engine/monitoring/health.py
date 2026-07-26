"""
Liveness and freshness of the engine's own machinery.

The failure this exists to catch is the quiet one: the websocket is still
connected, the process is still looping, nothing has raised - but the chain
stopped updating ten minutes ago. Every strategy is now pricing against a
frozen book, and every mark-to-market is wrong. Nothing in the trading path
notices, because from its point of view it is being handed a perfectly
well-formed snapshot.

So freshness is tracked as a first-class signal, on a monotonic clock (wall
time can jump backwards on an NTP correction and make a stale feed look
fresh).
"""

from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass, field
from enum import Enum
from typing import Callable, Deque, Dict, Optional

from engine.monitoring.alerts import AlertManager


class HealthStatus(str, Enum):
    OK = "OK"
    DEGRADED = "DEGRADED"
    CRITICAL = "CRITICAL"

    @property
    def rank(self) -> int:
        return {"OK": 0, "DEGRADED": 1, "CRITICAL": 2}[self.value]


@dataclass(frozen=True)
class HealthReport:
    status: HealthStatus
    seconds_since_update: Optional[float]
    cycles: int
    consecutive_errors: int
    last_cycle_sec: Optional[float]
    avg_cycle_sec: Optional[float]
    max_cycle_sec: Optional[float]
    detail: Dict[str, str] = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "status": self.status.value,
            "seconds_since_update": None if self.seconds_since_update is None else round(self.seconds_since_update, 2),
            "cycles": self.cycles,
            "consecutive_errors": self.consecutive_errors,
            "last_cycle_sec": None if self.last_cycle_sec is None else round(self.last_cycle_sec, 4),
            "avg_cycle_sec": None if self.avg_cycle_sec is None else round(self.avg_cycle_sec, 4),
            "max_cycle_sec": None if self.max_cycle_sec is None else round(self.max_cycle_sec, 4),
            "detail": self.detail,
        }


class HealthMonitor:
    def __init__(
        self,
        alerts: Optional[AlertManager] = None,
        *,
        stale_after_sec: float = 30.0,
        critical_after_sec: float = 120.0,
        error_streak_critical: int = 5,
        window: int = 100,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.alerts = alerts
        self.stale_after_sec = stale_after_sec
        self.critical_after_sec = critical_after_sec
        self.error_streak_critical = error_streak_critical
        self._clock = clock

        self._last_update: Optional[float] = None
        self._cycle_times: Deque[float] = deque(maxlen=window)
        self.cycles = 0
        self.consecutive_errors = 0
        self._last_status = HealthStatus.OK

    # ---- recording -----------------------------------------------------

    def record_cycle(self, duration_sec: float) -> None:
        self._last_update = self._clock()
        self._cycle_times.append(duration_sec)
        self.cycles += 1
        self.consecutive_errors = 0

    def record_error(self) -> None:
        self.consecutive_errors += 1

    # ---- reporting -----------------------------------------------------

    def report(self) -> HealthReport:
        age = None if self._last_update is None else self._clock() - self._last_update
        detail: Dict[str, str] = {}
        status = HealthStatus.OK

        if age is None:
            status = HealthStatus.DEGRADED
            detail["feed"] = "no chain snapshot received yet"
        elif age >= self.critical_after_sec:
            status = HealthStatus.CRITICAL
            detail["feed"] = f"no chain update for {age:.0f}s"
        elif age >= self.stale_after_sec:
            status = HealthStatus.DEGRADED
            detail["feed"] = f"chain update is {age:.0f}s old"

        if self.consecutive_errors >= self.error_streak_critical:
            status = max(status, HealthStatus.CRITICAL, key=lambda s: s.rank)
            detail["errors"] = f"{self.consecutive_errors} consecutive cycle errors"
        elif self.consecutive_errors:
            status = max(status, HealthStatus.DEGRADED, key=lambda s: s.rank)
            detail["errors"] = f"{self.consecutive_errors} consecutive cycle errors"

        times = list(self._cycle_times)
        return HealthReport(
            status=status,
            seconds_since_update=age,
            cycles=self.cycles,
            consecutive_errors=self.consecutive_errors,
            last_cycle_sec=times[-1] if times else None,
            avg_cycle_sec=(sum(times) / len(times)) if times else None,
            max_cycle_sec=max(times) if times else None,
            detail=detail,
        )

    def check(self) -> HealthReport:
        """Report, and alert on any transition into or out of a bad state.
        Alerting on the transition rather than the state keeps a long
        outage to two lines - one when it breaks, one when it recovers -
        instead of one per cycle."""
        report = self.report()
        if self.alerts is not None and report.status is not self._last_status:
            summary = "; ".join(report.detail.values()) or "all checks passing"
            if report.status is HealthStatus.CRITICAL:
                self.alerts.critical("health.critical", summary, cycles=report.cycles)
            elif report.status is HealthStatus.DEGRADED:
                self.alerts.warning("health.degraded", summary, cycles=report.cycles)
            else:
                self.alerts.info("health.recovered", "health checks back to OK", cycles=report.cycles)
        self._last_status = report.status
        return report
