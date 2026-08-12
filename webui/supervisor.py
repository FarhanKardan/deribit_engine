"""
Runs several TradingEngines concurrently and lets the HTTP layer start and
stop them.

Threading model: one asyncio event loop on a dedicated background thread owns
every bot. The HTTP server is threaded and synchronous, so request handlers
never touch engine objects directly - they hand a coroutine to the loop with
`run_coroutine_threadsafe` and wait for the result. Everything that mutates a
running engine therefore happens on exactly one thread, which is what makes
the whole thing safe without a lattice of locks.
"""

from __future__ import annotations

import asyncio
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, Optional

from engine.monitoring import AlertManager, CollectingSink, LogSink
from engine.trading_engine import TradingEngine
from logger import get_logger
from webui.bot_config import BotConfig
from webui.logbuffer import BotLogBuffers, current_bot_id
from webui.secrets_store import SecretsStore


class BotStatus(str, Enum):
    STOPPED = "STOPPED"
    STARTING = "STARTING"
    RUNNING = "RUNNING"
    STOPPING = "STOPPING"
    ERROR = "ERROR"


class AsyncLoopThread:
    """An asyncio loop living on its own thread, so synchronous HTTP handlers
    can schedule work onto it."""

    def __init__(self):
        self.loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._run, name="engine-loop", daemon=True)
        self._ready = threading.Event()

    def _run(self) -> None:
        asyncio.set_event_loop(self.loop)
        self.loop.call_soon(self._ready.set)
        self.loop.run_forever()

    def start(self) -> None:
        self._thread.start()
        self._ready.wait(timeout=5)

    def submit(self, coro, timeout: Optional[float] = 30.0):
        """Run a coroutine on the loop from another thread and return its
        result."""
        future = asyncio.run_coroutine_threadsafe(coro, self.loop)
        return future.result(timeout=timeout)

    def spawn(self, coro) -> asyncio.Future:
        """Fire-and-forget: schedule a long-running coroutine (a bot) without
        waiting for it to finish."""
        return asyncio.run_coroutine_threadsafe(coro, self.loop)

    def shutdown(self) -> None:
        self.loop.call_soon_threadsafe(self.loop.stop)
        self._thread.join(timeout=5)


@dataclass
class BotRuntime:
    config: BotConfig
    status: BotStatus = BotStatus.STOPPED
    started_at: Optional[str] = None
    stopped_at: Optional[str] = None
    last_error: Optional[str] = None
    engine: Optional[TradingEngine] = None
    future: Optional[Any] = None
    alert_sink: Optional[CollectingSink] = field(default=None)
    cycles_at_start: int = 0


class BotSupervisor:
    def __init__(self, secrets: SecretsStore, buffers: BotLogBuffers):
        self.secrets = secrets
        self.buffers = buffers
        self.logger = get_logger("webui.supervisor")
        self.loop_thread = AsyncLoopThread()
        self._runtimes: Dict[str, BotRuntime] = {}
        self._lock = threading.RLock()

    def start(self) -> None:
        self.loop_thread.start()

    # ---- registration ---------------------------------------------------

    def register(self, config: BotConfig) -> BotRuntime:
        with self._lock:
            runtime = self._runtimes.get(config.bot_id)
            if runtime is None:
                runtime = BotRuntime(config=config)
                self._runtimes[config.bot_id] = runtime
            else:
                if runtime.status is BotStatus.RUNNING:
                    # Config edits must not silently diverge from what the
                    # running engine is actually using.
                    raise ValueError("Stop the bot before changing its configuration")
                runtime.config = config
            return runtime

    def unregister(self, bot_id: str) -> None:
        with self._lock:
            runtime = self._runtimes.get(bot_id)
            if runtime and runtime.status is BotStatus.RUNNING:
                raise ValueError("Stop the bot before deleting it")
            self._runtimes.pop(bot_id, None)
        self.buffers.clear(bot_id)

    def runtime(self, bot_id: str) -> Optional[BotRuntime]:
        with self._lock:
            return self._runtimes.get(bot_id)

    # ---- lifecycle ------------------------------------------------------

    def start_bot(self, bot_id: str) -> BotRuntime:
        with self._lock:
            runtime = self._runtimes.get(bot_id)
            if runtime is None:
                raise KeyError(bot_id)
            if runtime.status in (BotStatus.RUNNING, BotStatus.STARTING):
                return runtime
            runtime.status = BotStatus.STARTING
            runtime.last_error = None

        config = runtime.config
        try:
            executor = self._build_executor(config)
            engine = self._build_engine(config, executor, runtime)
        except Exception as exc:
            with self._lock:
                runtime.status = BotStatus.ERROR
                runtime.last_error = str(exc)
            self.logger.error(f"Failed to start bot {bot_id}: {exc}")
            raise

        runtime.engine = engine
        runtime.started_at = datetime.now(timezone.utc).isoformat()
        runtime.stopped_at = None
        runtime.future = self.loop_thread.spawn(self._run_bot(bot_id, engine))
        with self._lock:
            runtime.status = BotStatus.RUNNING
        self.logger.info(f"Bot {bot_id} started ({config.execution_mode})")
        return runtime

    def _build_executor(self, config: BotConfig):
        if config.execution_mode != "LIVE":
            return None
        creds = self.secrets.get(config.credential_profile)
        if creds is None:
            raise ValueError(
                f"LIVE mode needs API credentials, but no '{config.credential_profile}' "
                f"profile is configured. Add one under Settings first."
            )
        from Execution.deribit_executor import OptionsExecutionModule

        return OptionsExecutionModule(
            api_key=creds.api_key, api_secret=creds.api_secret, testnet=config.testnet
        )

    def _build_engine(self, config: BotConfig, executor, runtime: BotRuntime) -> TradingEngine:
        sink = CollectingSink(max_alerts=200)
        runtime.alert_sink = sink
        alerts = AlertManager([LogSink("alerts"), sink])
        return TradingEngine(
            config.to_engine_config(),
            risk_limits=config.to_risk_limits(),
            executor=executor,
            alerts=alerts,
        )

    async def _run_bot(self, bot_id: str, engine: TradingEngine) -> None:
        # Set inside the bot's own task so every log record it produces is
        # tagged with this bot (see webui/logbuffer.py).
        current_bot_id.set(bot_id)
        try:
            await engine.run()
        except asyncio.CancelledError:
            self.logger.info(f"Bot {bot_id} cancelled")
            raise
        except Exception as exc:
            self.logger.exception(f"Bot {bot_id} crashed: {exc}")
            with self._lock:
                runtime = self._runtimes.get(bot_id)
                if runtime:
                    runtime.status = BotStatus.ERROR
                    runtime.last_error = str(exc)
        finally:
            with self._lock:
                runtime = self._runtimes.get(bot_id)
                if runtime and runtime.status is not BotStatus.ERROR:
                    runtime.status = BotStatus.STOPPED
                if runtime:
                    runtime.stopped_at = datetime.now(timezone.utc).isoformat()

    def _signal_stop(self, bot_id: str) -> Optional[BotRuntime]:
        """Ask a bot to wind down and return immediately.

        Split from the waiting half so several bots can be stopped
        concurrently - see stop_all()."""
        with self._lock:
            runtime = self._runtimes.get(bot_id)
            if runtime is None:
                raise KeyError(bot_id)
            if runtime.status not in (BotStatus.RUNNING, BotStatus.STARTING):
                return None
            runtime.status = BotStatus.STOPPING

        if runtime.engine is not None:
            self.loop_thread.loop.call_soon_threadsafe(runtime.engine.request_shutdown)
        return runtime

    def _await_stop(self, runtime: BotRuntime, deadline: float) -> None:
        """Block until an already-signalled bot has wound down, or the shared
        deadline passes and it gets cancelled outright.

        The engine only notices the shutdown flag between chain snapshots, so
        a bot on a slow publish interval takes up to that long to exit
        cleanly."""
        future = runtime.future
        if future is not None:
            while time.monotonic() < deadline and not future.done():
                time.sleep(0.05)
            if not future.done():
                self.logger.warning(
                    f"Bot {runtime.config.bot_id} did not stop in time - cancelling"
                )
                future.cancel()

        with self._lock:
            runtime.status = BotStatus.STOPPED
            runtime.stopped_at = datetime.now(timezone.utc).isoformat()
        self.logger.info(f"Bot {runtime.config.bot_id} stopped")

    def stop_bot(self, bot_id: str, *, timeout: float = 15.0) -> BotRuntime:
        runtime = self._signal_stop(bot_id)
        if runtime is None:
            return self._runtimes[bot_id]
        self._await_stop(runtime, time.monotonic() + timeout)
        return runtime

    def stop_all(self, *, timeout: float = 15.0) -> None:
        """Signal every bot first, then wait on them against one shared
        deadline.

        Calling stop_bot() in a loop made the wall-clock cost the *sum* of
        every bot's shutdown latency - two bots on a 2s publish interval took
        10-15s, during which the HTTP request handling this was blocked and
        the UI appeared frozen. Bots wind down independently, so the honest
        cost is the slowest one, not the total."""
        signalled = []
        for bot_id in list(self._runtimes):
            try:
                runtime = self._signal_stop(bot_id)
                if runtime is not None:
                    signalled.append(runtime)
            except Exception as exc:
                self.logger.error(f"Error signalling stop for {bot_id}: {exc}")

        deadline = time.monotonic() + timeout
        for runtime in signalled:
            try:
                self._await_stop(runtime, deadline)
            except Exception as exc:
                self.logger.error(f"Error stopping {runtime.config.bot_id}: {exc}")

    # ---- introspection --------------------------------------------------

    def status_payload(self, bot_id: str) -> Dict[str, Any]:
        runtime = self.runtime(bot_id)
        if runtime is None:
            return {"status": BotStatus.STOPPED.value}

        payload: Dict[str, Any] = {
            "status": runtime.status.value,
            "started_at": runtime.started_at,
            "stopped_at": runtime.stopped_at,
            "last_error": runtime.last_error,
            "execution_mode": runtime.config.execution_mode,
        }

        engine = runtime.engine
        if engine is None:
            return payload

        health = engine.health.report()
        payload["health"] = health.as_dict()
        payload["halted"] = engine.risk.is_halted
        payload["halt_reason"] = engine.risk.state.data.halt_reason
        if engine.last_reconciliation is not None:
            payload["reconciliation"] = engine.last_reconciliation.as_dict()
        payload["alerts"] = [
            {"severity": a.severity.value, "code": a.code, "message": a.message, "ts": a.timestamp}
            for a in reversed((runtime.alert_sink.alerts if runtime.alert_sink else [])[-25:])
        ]

        # A snapshot needs a chain to mark against. Rather than force one,
        # report the parts that are always available and let the UI show
        # "awaiting first snapshot" until the feed delivers.
        try:
            store = engine.store
            payload["portfolio"] = {
                "open_positions": store.open_position_count(),
                "total_margin": round(store.total_open_margin(), 6),
                "realized_today": round(engine.risk.state.realized_today, 6),
                "cumulative_realized": round(engine.risk.state.data.cumulative_realized, 6),
                # Everything above is denominated in this, and BTC vs USDC
                # differ by five orders of magnitude - an unlabelled number
                # is unreadable once a linear bot is on the same dashboard.
                "settlement_currency": engine.config.scan_config.market.settlement_currency,
                "settlement": engine.config.scan_config.market.settlement.value,
                "fees_paid": round(
                    sum(p.fees_total for p in engine.store.get_closed_positions()), 6
                ),
                "peak_equity": round(engine.risk.state.data.peak_equity, 6),
                "performance": engine.metrics.performance().as_dict(),
                "positions": [
                    {
                        "position_id": p.position_id,
                        "strategy": p.strategy_type,
                        "expiry": p.expiry_yyyymmdd,
                        "contracts": p.contracts,
                        "margin": round(p.margin_estimate or 0.0, 6),
                        "opened_at": p.opened_at,
                        "legs": [
                            {
                                "contract": leg.contract_name,
                                "side": leg.side,
                                "strike": leg.strike,
                                "entry_price": leg.entry_price,
                                "volume": leg.volume,
                            }
                            for leg in p.legs
                        ],
                    }
                    for p in store.get_open_positions()
                ],
                "recent_closes": [
                    {
                        "position_id": p.position_id,
                        "strategy": p.strategy_type,
                        "reason": p.close_reason,
                        # Both are position totals in the settlement currency,
                        # matching the realized/cumulative figures above.
                        "realized_pnl": p.realized_pnl,
                        "fees": p.fees_total,
                        "contracts": p.contracts,
                        "closed_at": p.closed_at,
                    }
                    for p in sorted(
                        store.get_closed_positions(), key=lambda x: x.closed_at or "", reverse=True
                    )[:15]
                ],
            }
        except Exception as exc:  # introspection must never break the status endpoint
            payload["portfolio_error"] = str(exc)

        return payload

    def all_status(self) -> Dict[str, Dict[str, Any]]:
        with self._lock:
            ids = list(self._runtimes)
        return {bot_id: self.status_payload(bot_id) for bot_id in ids}
