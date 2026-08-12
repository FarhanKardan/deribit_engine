"""
Is this machine's clock telling the truth?

Most of the engine is deliberately immune to clock error: feed staleness, the
websocket stall watchdog and cycle timing all run on `time.monotonic()`, which
measures elapsed time and cannot be moved by NTP steps or a wrong timezone.

But some things genuinely need the wall clock, and those are the ones that
matter on a trading day:

  * days-to-expiry, which gates entries (`min_dte`/`max_dte`) and drives the
    implied-rate maths for box spreads - annualizing over the wrong tenor
    misprices the rate directly
  * the daily-loss circuit breaker's notion of "today"
  * deciding an option has expired and closing it out of the book

A few seconds of drift never matters for any of these. Minutes do, near a
UTC midnight or an expiry boundary: an engine whose clock is eight minutes
fast will treat an option as expired eight minutes early and roll its daily
loss counter eight minutes early.

This was not hypothetical - the machine this was developed on was 7.8 minutes
ahead of Deribit. On a server that is exactly the kind of thing nobody
notices until a position closes for the wrong reason, so the check runs at
startup and says so loudly.

The fix is always operational, never code: run NTP (`chrony` or
`systemd-timesyncd`) on the host.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Optional

from logger import get_logger

WARN_SKEW_SEC = 2.0
"""Above this, say something. Deliberately well below the point where anything
actually breaks - the value of the check is early warning, and a correctly
synced host sits in the tens of milliseconds."""

CRITICAL_SKEW_SEC = 60.0
"""Above this, treat it as a fault worth an alert rather than a note."""


@dataclass(frozen=True)
class ClockCheck:
    skew_sec: float
    """Positive = this machine is ahead of the exchange."""

    round_trip_sec: float
    ok: bool

    @property
    def severity(self) -> Optional[str]:
        magnitude = abs(self.skew_sec)
        if magnitude >= CRITICAL_SKEW_SEC:
            return "critical"
        if magnitude >= WARN_SKEW_SEC:
            return "warning"
        return None

    def describe(self) -> str:
        direction = "ahead of" if self.skew_sec >= 0 else "behind"
        return (
            f"host clock is {abs(self.skew_sec):.1f}s {direction} Deribit "
            f"(round trip {self.round_trip_sec * 1000:.0f}ms)"
        )


def check_clock_skew(rest_client) -> Optional[ClockCheck]:
    """Compare the host clock against `public/get_time`.

    The server timestamp is taken to refer to the midpoint of the request, so
    network latency contributes at most half the round trip to the measured
    skew rather than all of it. Returns None when the exchange cannot be
    reached - not knowing the skew is not itself a reason to refuse to start.
    """
    started = time.time()
    server_ms = rest_client.get_server_time()
    finished = time.time()
    if server_ms is None:
        return None

    midpoint_ms = (started + finished) / 2 * 1000
    return ClockCheck(
        skew_sec=(midpoint_ms - server_ms) / 1000.0,
        round_trip_sec=finished - started,
        ok=abs(midpoint_ms - server_ms) / 1000.0 < WARN_SKEW_SEC,
    )


def report_clock_skew(rest_client, alerts=None, logger=None) -> Optional[ClockCheck]:
    """Run the check and route the result to logs and alerts."""
    logger = logger or get_logger("clock")
    try:
        result = check_clock_skew(rest_client)
    except Exception as exc:
        logger.warning(f"Could not check clock skew: {exc}")
        return None

    if result is None:
        logger.warning("Could not check clock skew: no server time returned")
        return None

    if result.severity is None:
        logger.info(f"Clock check OK - {result.describe()}")
        return result

    message = f"{result.describe()} - run NTP on this host"
    if result.severity == "critical":
        logger.error(message)
        if alerts:
            alerts.critical("clock.skew", message, skew_sec=round(result.skew_sec, 2))
    else:
        logger.warning(message)
        if alerts:
            alerts.warning("clock.skew", message, skew_sec=round(result.skew_sec, 2))
    return result
