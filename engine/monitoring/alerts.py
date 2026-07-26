"""
Alerting with throttling and pluggable delivery.

The engine runs a cycle every couple of seconds, so anything that reports a
*condition* rather than an *event* - a stale feed, a breached limit, a
halted book - will re-fire on every single cycle. Unthrottled that produces
thousands of identical lines an hour, which is functionally the same as no
alerting at all: nobody reads it, and the one new alert is buried.

So alerts are keyed by a stable `code` and throttled per code, and the
suppression count rides along on the next delivery, so the signal
("this has been true for 400 cycles") survives without the noise.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Callable, Dict, List, Optional, Protocol, Sequence

from logger import get_logger


class Severity(str, Enum):
    INFO = "INFO"
    WARNING = "WARNING"
    CRITICAL = "CRITICAL"


@dataclass(frozen=True)
class Alert:
    severity: Severity
    code: str
    message: str
    context: Dict[str, Any] = field(default_factory=dict)
    timestamp: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    suppressed_since_last: int = 0

    def format(self) -> str:
        parts = [f"[{self.severity.value}] {self.code}: {self.message}"]
        if self.suppressed_since_last:
            parts.append(f"(+{self.suppressed_since_last} suppressed since last)")
        if self.context:
            parts.append("| " + " ".join(f"{k}={v}" for k, v in self.context.items()))
        return " ".join(parts)


class AlertSink(Protocol):
    def emit(self, alert: Alert) -> None: ...


class LogSink:
    """Default sink: routes into the existing logger by severity."""

    def __init__(self, logger_name: str = "alerts"):
        self.logger = get_logger(logger_name)

    def emit(self, alert: Alert) -> None:
        line = alert.format()
        if alert.severity is Severity.CRITICAL:
            self.logger.error(line)
        elif alert.severity is Severity.WARNING:
            self.logger.warning(line)
        else:
            self.logger.info(line)


class CollectingSink:
    """Keeps recent alerts in memory - used by tests, and by anything that
    wants to render a 'recent alerts' panel without re-reading log files."""

    def __init__(self, max_alerts: int = 200):
        self.max_alerts = max_alerts
        self.alerts: List[Alert] = []

    def emit(self, alert: Alert) -> None:
        self.alerts.append(alert)
        if len(self.alerts) > self.max_alerts:
            del self.alerts[: len(self.alerts) - self.max_alerts]

    def codes(self) -> List[str]:
        return [a.code for a in self.alerts]


class CallableSink:
    """Adapter for anything that just wants a function called - a webhook
    post, a desktop notification, a message queue publish."""

    def __init__(self, fn: Callable[[Alert], None]):
        self.fn = fn

    def emit(self, alert: Alert) -> None:
        self.fn(alert)


class AlertManager:
    def __init__(
        self,
        sinks: Optional[Sequence[AlertSink]] = None,
        *,
        throttle_sec: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.sinks: List[AlertSink] = list(sinks) if sinks else [LogSink()]
        self.throttle_sec = throttle_sec
        self._clock = clock
        self._last_sent: Dict[str, float] = {}
        self._suppressed: Dict[str, int] = {}

    def add_sink(self, sink: AlertSink) -> None:
        self.sinks.append(sink)

    def emit(self, severity: Severity, code: str, message: str, **context: Any) -> Optional[Alert]:
        """Deliver an alert unless an identical code fired inside the throttle
        window. Returns the delivered Alert, or None if it was suppressed."""
        now = self._clock()
        last = self._last_sent.get(code)
        # CRITICAL is never throttled - if the book is halting or an order
        # failed mid-combo, every occurrence matters.
        if last is not None and severity is not Severity.CRITICAL and (now - last) < self.throttle_sec:
            self._suppressed[code] = self._suppressed.get(code, 0) + 1
            return None

        alert = Alert(
            severity=severity,
            code=code,
            message=message,
            context=context,
            suppressed_since_last=self._suppressed.pop(code, 0),
        )
        self._last_sent[code] = now
        for sink in self.sinks:
            try:
                sink.emit(alert)
            except Exception as exc:  # a broken sink must not take the engine down
                get_logger("alerts").error(f"Alert sink {type(sink).__name__} failed: {exc}")
        return alert

    def info(self, code: str, message: str, **context: Any) -> Optional[Alert]:
        return self.emit(Severity.INFO, code, message, **context)

    def warning(self, code: str, message: str, **context: Any) -> Optional[Alert]:
        return self.emit(Severity.WARNING, code, message, **context)

    def critical(self, code: str, message: str, **context: Any) -> Optional[Alert]:
        return self.emit(Severity.CRITICAL, code, message, **context)
