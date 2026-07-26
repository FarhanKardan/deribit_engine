from engine.monitoring.alerts import AlertManager, CollectingSink
from engine.monitoring.health import HealthMonitor, HealthStatus


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def make_monitor(**kwargs):
    clock = FakeClock()
    sink = CollectingSink()
    alerts = AlertManager([sink], throttle_sec=0.0, clock=clock)
    monitor = HealthMonitor(alerts, clock=clock, **kwargs)
    return monitor, sink, clock


def test_starts_degraded_before_any_data_arrives():
    monitor, _, _ = make_monitor()
    report = monitor.report()
    assert report.status is HealthStatus.DEGRADED
    assert "no chain snapshot" in report.detail["feed"]


def test_healthy_after_a_cycle():
    monitor, _, _ = make_monitor()
    monitor.record_cycle(0.05)
    report = monitor.report()
    assert report.status is HealthStatus.OK
    assert report.cycles == 1
    assert report.last_cycle_sec == 0.05


def test_goes_degraded_when_the_feed_stops_updating():
    """The dangerous failure is the silent one - socket still open, loop
    still running, but the book stopped moving."""
    monitor, _, clock = make_monitor(stale_after_sec=30.0, critical_after_sec=120.0)
    monitor.record_cycle(0.05)
    clock.advance(45)
    assert monitor.report().status is HealthStatus.DEGRADED


def test_goes_critical_when_the_feed_is_badly_stale():
    monitor, _, clock = make_monitor(stale_after_sec=30.0, critical_after_sec=120.0)
    monitor.record_cycle(0.05)
    clock.advance(200)
    report = monitor.report()
    assert report.status is HealthStatus.CRITICAL
    assert "200s" in report.detail["feed"]


def test_error_streak_escalates_to_critical():
    monitor, _, _ = make_monitor(error_streak_critical=3)
    monitor.record_cycle(0.01)
    monitor.record_error()
    assert monitor.report().status is HealthStatus.DEGRADED
    monitor.record_error()
    monitor.record_error()
    assert monitor.report().status is HealthStatus.CRITICAL


def test_a_successful_cycle_clears_the_error_streak():
    monitor, _, _ = make_monitor()
    monitor.record_error()
    monitor.record_error()
    monitor.record_cycle(0.01)
    assert monitor.consecutive_errors == 0
    assert monitor.report().status is HealthStatus.OK


def test_cycle_timing_statistics():
    monitor, _, _ = make_monitor()
    for duration in (0.1, 0.3, 0.2):
        monitor.record_cycle(duration)
    report = monitor.report()
    assert report.max_cycle_sec == 0.3
    assert abs(report.avg_cycle_sec - 0.2) < 1e-9


def test_alerts_only_on_status_transitions():
    """One line when it breaks and one when it recovers - not one per cycle
    for the entire duration of the outage."""
    monitor, sink, clock = make_monitor(stale_after_sec=30.0)
    monitor.record_cycle(0.01)
    monitor.check()  # OK, no transition from the initial OK

    clock.advance(45)
    monitor.check()  # -> DEGRADED
    monitor.check()  # still degraded, must not re-alert
    monitor.check()

    codes = sink.codes()
    assert codes.count("health.degraded") == 1

    monitor.record_cycle(0.01)
    monitor.check()  # -> recovered
    assert "health.recovered" in sink.codes()


def test_report_serializes_cleanly():
    monitor, _, _ = make_monitor()
    monitor.record_cycle(0.123456)
    d = monitor.report().as_dict()
    assert d["status"] == "OK"
    assert d["last_cycle_sec"] == 0.1235
