"""
Supervisor tests: bot lifecycle, config-change guards, credential handling
and the status payload - with a stub engine, so nothing opens a socket.
"""

import asyncio

import pytest

import webui.supervisor as sup_mod
from webui.bot_config import BotConfig
from webui.logbuffer import BotLogBuffers
from webui.secrets_store import SecretsStore
from webui.supervisor import AsyncLoopThread, BotStatus, BotSupervisor


class StubEngine:
    """Runs until asked to stop, like the real engine's stream loop."""

    def __init__(self, engine_config, **kwargs):
        self.stopped = asyncio.Event()
        self.ran = False
        self.engine_config = engine_config
        self.init_kwargs = kwargs

    async def run(self):
        self.ran = True
        await self.stopped.wait()

    def request_shutdown(self):
        self.stopped.set()


@pytest.fixture
def supervisor(tmp_path, monkeypatch):
    monkeypatch.setattr("webui.bot_config.BOT_STATE_ROOT", str(tmp_path / "bots"))
    monkeypatch.setattr(sup_mod, "TradingEngine", StubEngine)
    s = BotSupervisor(SecretsStore(str(tmp_path / "creds.json")), BotLogBuffers())
    s.start()
    yield s
    s.stop_all()
    s.loop_thread.shutdown()


def make_bot(bot_id="b1", **kwargs):
    return BotConfig(bot_id=bot_id, name=kwargs.pop("name", "Test"), **kwargs)


# ---- registration ------------------------------------------------------


def test_register_creates_a_stopped_runtime(supervisor):
    runtime = supervisor.register(make_bot())
    assert runtime.status is BotStatus.STOPPED
    assert supervisor.runtime("b1") is runtime


def test_register_replaces_config_while_stopped(supervisor):
    supervisor.register(make_bot(max_positions=3))
    runtime = supervisor.register(make_bot(max_positions=9))
    assert runtime.config.max_positions == 9


def test_cannot_change_config_of_a_running_bot(supervisor):
    """Editing a running bot's config would leave the UI showing settings the
    live engine is not actually using."""
    supervisor.register(make_bot())
    supervisor.start_bot("b1")
    with pytest.raises(ValueError, match="Stop the bot"):
        supervisor.register(make_bot(max_positions=9))


def test_cannot_delete_a_running_bot(supervisor):
    supervisor.register(make_bot())
    supervisor.start_bot("b1")
    with pytest.raises(ValueError, match="Stop the bot"):
        supervisor.unregister("b1")


def test_unregister_clears_the_log_buffer(supervisor):
    supervisor.register(make_bot())
    supervisor.buffers.append("b1", "INFO", "x", "hello")
    supervisor.unregister("b1")
    assert supervisor.buffers.tail("b1") == []


# ---- lifecycle ---------------------------------------------------------


def test_start_then_stop(supervisor):
    supervisor.register(make_bot())

    runtime = supervisor.start_bot("b1")
    assert runtime.status is BotStatus.RUNNING
    assert runtime.started_at is not None

    runtime = supervisor.stop_bot("b1", timeout=5.0)
    assert runtime.status is BotStatus.STOPPED
    assert runtime.stopped_at is not None


def test_start_is_idempotent(supervisor):
    supervisor.register(make_bot())
    first = supervisor.start_bot("b1")
    second = supervisor.start_bot("b1")
    assert first is second
    assert second.status is BotStatus.RUNNING


def test_stopping_an_already_stopped_bot_is_a_no_op(supervisor):
    supervisor.register(make_bot())
    assert supervisor.stop_bot("b1").status is BotStatus.STOPPED


def test_starting_an_unknown_bot_raises(supervisor):
    with pytest.raises(KeyError):
        supervisor.start_bot("nope")


def test_stop_all_waits_on_bots_concurrently_not_one_after_another(supervisor, monkeypatch):
    """Regression: stop_all() used to call stop_bot() in a loop, so the wall
    clock cost the *sum* of every bot's shutdown latency. Two bots on a 2s
    publish interval took 10-15s, blocking the HTTP request and leaving the
    dashboard looking frozen. Bots wind down independently, so the cost
    should be the slowest one, not the total."""
    import time as _time

    class SlowStubEngine(StubEngine):
        async def run(self):
            self.ran = True
            await self.stopped.wait()
            await asyncio.sleep(0.4)  # each bot takes 0.4s to actually finish

    monkeypatch.setattr(sup_mod, "TradingEngine", SlowStubEngine)

    for i in range(4):
        supervisor.register(make_bot(f"b{i}"))
        supervisor.start_bot(f"b{i}")

    started = _time.monotonic()
    supervisor.stop_all(timeout=5.0)
    elapsed = _time.monotonic() - started

    assert all(supervisor.runtime(f"b{i}").status is BotStatus.STOPPED for i in range(4))
    # Sequential would be ~1.6s for four bots; concurrent is ~0.4s. The 1.0s
    # bound fails the old implementation while leaving slack for CI jitter.
    assert elapsed < 1.0, f"stop_all took {elapsed:.2f}s - bots are being awaited sequentially"


def test_signal_stop_returns_immediately(supervisor):
    """The signalling half must not block, or stop_all cannot overlap the
    waits."""
    import time as _time

    supervisor.register(make_bot())
    supervisor.start_bot("b1")

    started = _time.monotonic()
    runtime = supervisor._signal_stop("b1")
    elapsed = _time.monotonic() - started

    assert runtime is not None
    assert runtime.status is BotStatus.STOPPING
    assert elapsed < 0.1

    supervisor.stop_bot("b1", timeout=5.0)


def test_signal_stop_on_an_already_stopped_bot_returns_none(supervisor):
    supervisor.register(make_bot())
    assert supervisor._signal_stop("b1") is None


def test_stop_all_stops_every_running_bot(supervisor):
    supervisor.register(make_bot("b1"))
    supervisor.register(make_bot("b2"))
    supervisor.start_bot("b1")
    supervisor.start_bot("b2")

    supervisor.stop_all()

    assert supervisor.runtime("b1").status is BotStatus.STOPPED
    assert supervisor.runtime("b2").status is BotStatus.STOPPED


def test_bots_run_concurrently_with_separate_engines(supervisor):
    supervisor.register(make_bot("b1"))
    supervisor.register(make_bot("b2"))
    supervisor.start_bot("b1")
    supervisor.start_bot("b2")

    e1, e2 = supervisor.runtime("b1").engine, supervisor.runtime("b2").engine
    assert e1 is not e2
    # Each engine must get its own state files, or the two bots overwrite
    # each other's position book on every save.
    assert e1.engine_config.state_path != e2.engine_config.state_path
    assert e1.engine_config.risk_state_path != e2.engine_config.risk_state_path
    # And neither may claim the process-wide signal handlers.
    assert e1.engine_config.install_signal_handlers is False


# ---- credentials -------------------------------------------------------


def test_live_bot_without_credentials_fails_to_start(supervisor):
    supervisor.register(make_bot(execution_mode="LIVE"))
    with pytest.raises(ValueError, match="credentials"):
        supervisor.start_bot("b1")
    runtime = supervisor.runtime("b1")
    assert runtime.status is BotStatus.ERROR
    assert "credentials" in runtime.last_error


def test_paper_bot_needs_no_credentials(supervisor):
    supervisor.register(make_bot(execution_mode="PAPER"))
    assert supervisor.start_bot("b1").status is BotStatus.RUNNING


def test_paper_mode_builds_no_executor(supervisor):
    """A paper bot must never construct a live REST executor - that is what
    makes 'paper' structurally incapable of trading, not just configured
    not to."""
    supervisor.register(make_bot(execution_mode="PAPER"))
    assert supervisor._build_executor(supervisor.runtime("b1").config) is None


# ---- status ------------------------------------------------------------


def test_status_payload_for_a_stopped_bot(supervisor):
    supervisor.register(make_bot())
    payload = supervisor.status_payload("b1")
    assert payload["status"] == "STOPPED"
    assert payload["execution_mode"] == "PAPER"


def test_status_payload_for_an_unknown_bot(supervisor):
    assert supervisor.status_payload("nope")["status"] == "STOPPED"


def test_status_payload_carries_the_reconciliation_report(supervisor, monkeypatch):
    """A bot halted because its book does not match the exchange has to be
    able to say so in the dashboard - otherwise the operator sees a halt with
    no way to find out which instrument is wrong."""
    from engine.reconciliation import reconcile

    report = reconcile([], [{"instrument_name": "BTC-ORPHAN-P", "size": -3.0}])

    from engine.monitoring import HealthMonitor
    from engine.risk import RiskManager

    class EngineWithReport(StubEngine):
        def __init__(self, engine_config, **kwargs):
            super().__init__(engine_config, **kwargs)
            self.last_reconciliation = report
            self.health = HealthMonitor()
            self.risk = RiskManager(state_path=engine_config.risk_state_path)
            self.store = None  # the payload builder tolerates a missing book

    monkeypatch.setattr(sup_mod, "TradingEngine", EngineWithReport)
    supervisor.register(make_bot())
    supervisor.start_bot("b1")

    payload = supervisor.status_payload("b1")

    assert payload["reconciliation"]["is_clean"] is False
    assert payload["reconciliation"]["findings"][0]["instrument_name"] == "BTC-ORPHAN-P"


def test_all_status_covers_every_registered_bot(supervisor):
    supervisor.register(make_bot("b1"))
    supervisor.register(make_bot("b2"))
    assert set(supervisor.all_status()) == {"b1", "b2"}


# ---- loop thread -------------------------------------------------------


def test_async_loop_thread_runs_coroutines_from_another_thread():
    loop_thread = AsyncLoopThread()
    loop_thread.start()
    try:
        async def add(a, b):
            await asyncio.sleep(0)
            return a + b

        assert loop_thread.submit(add(2, 3)) == 5
    finally:
        loop_thread.shutdown()


def test_async_loop_thread_spawn_runs_in_background():
    loop_thread = AsyncLoopThread()
    loop_thread.start()
    try:
        done = []

        async def work():
            await asyncio.sleep(0.01)
            done.append(True)

        future = loop_thread.spawn(work())
        future.result(timeout=2)
        assert done == [True]
    finally:
        loop_thread.shutdown()
