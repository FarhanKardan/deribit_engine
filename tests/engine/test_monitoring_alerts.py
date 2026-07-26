from engine.monitoring.alerts import AlertManager, CallableSink, CollectingSink, Severity


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def make_manager(throttle_sec=60.0):
    clock = FakeClock()
    sink = CollectingSink()
    return AlertManager([sink], throttle_sec=throttle_sec, clock=clock), sink, clock


def test_emits_to_sink():
    manager, sink, _ = make_manager()
    manager.warning("test.code", "something happened", extra=1)
    assert len(sink.alerts) == 1
    assert sink.alerts[0].severity is Severity.WARNING
    assert sink.alerts[0].context == {"extra": 1}


def test_repeat_within_throttle_window_is_suppressed():
    """A condition that stays true re-fires every cycle. Unthrottled that is
    thousands of identical lines an hour, which buries everything else."""
    manager, sink, clock = make_manager(throttle_sec=60.0)
    manager.warning("stale.feed", "feed is stale")
    clock.advance(10)
    for _ in range(5):
        assert manager.warning("stale.feed", "feed is stale") is None
    assert len(sink.alerts) == 1


def test_throttle_expires_and_reports_suppressed_count():
    manager, sink, clock = make_manager(throttle_sec=60.0)
    manager.warning("stale.feed", "feed is stale")
    for _ in range(3):
        manager.warning("stale.feed", "feed is stale")

    clock.advance(61)
    manager.warning("stale.feed", "feed is stale")

    assert len(sink.alerts) == 2
    assert sink.alerts[1].suppressed_since_last == 3
    assert "+3 suppressed" in sink.alerts[1].format()


def test_different_codes_throttle_independently():
    manager, sink, _ = make_manager()
    manager.warning("code.a", "a")
    manager.warning("code.b", "b")
    assert sink.codes() == ["code.a", "code.b"]


def test_critical_is_never_throttled():
    """Every occurrence of a halt or a failed order matters - collapsing
    them would hide how many times it actually happened."""
    manager, sink, _ = make_manager(throttle_sec=3600.0)
    for _ in range(4):
        manager.critical("execution.failed", "order rejected")
    assert len(sink.alerts) == 4


def test_a_broken_sink_does_not_take_the_engine_down():
    def explode(alert):
        raise RuntimeError("sink is down")

    good = CollectingSink()
    manager = AlertManager([CallableSink(explode), good], throttle_sec=0.0)
    manager.info("test", "still delivered")
    assert len(good.alerts) == 1  # the healthy sink still got it


def test_callable_sink_receives_the_alert():
    received = []
    manager = AlertManager([CallableSink(received.append)], throttle_sec=0.0)
    manager.info("test.code", "hello")
    assert received[0].code == "test.code"


def test_collecting_sink_bounds_its_history():
    sink = CollectingSink(max_alerts=3)
    manager = AlertManager([sink], throttle_sec=0.0)
    for i in range(10):
        manager.info(f"code.{i}", "msg")
    assert len(sink.alerts) == 3
    assert sink.codes() == ["code.7", "code.8", "code.9"]


def test_format_includes_context():
    manager, sink, _ = make_manager()
    manager.warning("risk.delta", "delta cap breached", delta=1.5)
    assert "delta=1.5" in sink.alerts[0].format()
    assert "[WARNING] risk.delta" in sink.alerts[0].format()
