"""
Host clock drift.

Most of the engine runs on time.monotonic() and cannot be moved by a wrong
wall clock. The parts that cannot - days to expiry, the daily-loss rollover,
the tenor a box spread annualizes over - are exactly the parts that decide
trades, which is why the skew is measured out loud at startup rather than
assumed away.
"""

import pytest

from engine.clock import (
    CRITICAL_SKEW_SEC,
    WARN_SKEW_SEC,
    ClockCheck,
    check_clock_skew,
    report_clock_skew,
)
from engine.monitoring import AlertManager
from engine.monitoring.alerts import CollectingSink


class FakeRest:
    """Returns a server time offset from the host clock by a fixed amount."""

    def __init__(self, skew_sec=0.0, fail=False, none=False):
        self.skew_sec, self.fail, self.none = skew_sec, fail, none

    def get_server_time(self):
        import time
        if self.fail:
            raise ConnectionError("unreachable")
        if self.none:
            return None
        return (time.time() - self.skew_sec) * 1000


def codes(alerts):
    return alerts.sinks[0].codes()


def fresh_alerts():
    return AlertManager([CollectingSink()])


def test_a_synced_host_measures_near_zero_skew():
    result = check_clock_skew(FakeRest(0.0))
    assert abs(result.skew_sec) < 0.5
    assert result.ok


def test_a_fast_host_reports_positive_skew():
    """Sign convention: positive means this machine is ahead, which is the
    case that expires options early."""
    assert check_clock_skew(FakeRest(30.0)).skew_sec == pytest.approx(30.0, abs=0.5)


def test_a_slow_host_reports_negative_skew():
    assert check_clock_skew(FakeRest(-30.0)).skew_sec == pytest.approx(-30.0, abs=0.5)


def test_small_drift_is_not_worth_mentioning():
    assert ClockCheck(skew_sec=0.2, round_trip_sec=0.05, ok=True).severity is None


def test_seconds_of_drift_warn():
    assert ClockCheck(skew_sec=WARN_SKEW_SEC + 1, round_trip_sec=0.05, ok=False).severity == "warning"


def test_minutes_of_drift_are_critical():
    """The 7.8-minute drift found on the development machine lands here."""
    assert ClockCheck(skew_sec=468.5, round_trip_sec=0.4, ok=False).severity == "critical"


def test_severity_ignores_direction():
    behind = ClockCheck(skew_sec=-CRITICAL_SKEW_SEC - 1, round_trip_sec=0.05, ok=False)
    assert behind.severity == "critical"


def test_a_large_skew_raises_an_alert_naming_the_fix():
    alerts = fresh_alerts()
    report_clock_skew(FakeRest(600.0), alerts)
    assert "clock.skew" in codes(alerts)


def test_a_healthy_clock_raises_nothing():
    alerts = fresh_alerts()
    report_clock_skew(FakeRest(0.0), alerts)
    assert codes(alerts) == []


def test_an_unreachable_exchange_is_not_treated_as_drift():
    """Not knowing the skew is not the same as knowing it is bad, and it is
    certainly not a reason to refuse to start."""
    alerts = fresh_alerts()
    assert report_clock_skew(FakeRest(fail=True), alerts) is None
    assert "clock.skew" not in codes(alerts)


def test_a_missing_server_time_is_handled():
    assert check_clock_skew(FakeRest(none=True)) is None


def test_describe_says_which_way_and_names_the_remedy():
    text = ClockCheck(skew_sec=468.5, round_trip_sec=0.4, ok=False).describe()
    assert "ahead of" in text
    assert "468.5" in text
