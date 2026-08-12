"""
Async orchestrator: wires the realtime feeder into risk assessment, strategy
scanning, execution, and position monitoring.

Every chain snapshot drives one cycle, in a fixed order:

  1. Build a PortfolioContext - one consistent view of the book (margin,
     exposure, greeks, unrealized P&L) that every later step shares.
  2. Update drawdown and health from that view; halt if the drawdown limit
     is breached.
  3. Monitor open positions: close anything that hit take-profit or
     stop-loss, reconcile anything that expired out from under us.
  4. Scan for new entries and open whatever clears the risk gate, at the
     size the risk gate approved.

Monitoring is deliberately not a side-channel bolted on at the end: the same
PortfolioContext feeds the risk decisions and the metrics snapshot, so what
gets reported is exactly what the engine acted on.
"""

from __future__ import annotations

import asyncio
import signal
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Optional, Sequence

from engine.clock import report_clock_skew
from engine.execution_gateway import ExecutionError, ExecutionGateway, ExecutionMode
from engine.monitoring import AlertManager, HealthMonitor, MetricsCollector
from engine.portfolio import Position, PositionStore
from engine.reconciliation import ReconciliationReport, reconcile
from engine.registry import build_default_registry
from engine.risk import PortfolioContext, RiskLimits, RiskManager
from engine.scanner import DEFAULT_SORT, FilterRule, SortRule, scan_chain
from engine.strategy_base import StrategyConfig
from engine.types import StrategyType
from logger import get_logger

from Data_Feeder.deribit_realtime_feeder import DeribitRealtimeOptionChainFeeder
from Data_Feeder.subscription_filter import SubscriptionFilter


@dataclass
class EngineConfig:
    currency: str = "BTC"
    """Market spec, not just a coin: "BTC"/"ETH" for the inverse books,
    "BTC_USDC"/"ETH_USDC" for the linear ones."""
    testnet: bool = False
    publish_interval_sec: float = 2.0
    strategy_types: Sequence[StrategyType] = field(default_factory=lambda: (StrategyType.SHORT_PUT,))
    scan_config: StrategyConfig = field(default_factory=StrategyConfig)
    filters: Sequence[FilterRule] = field(default_factory=tuple)
    sort: Sequence[SortRule] = DEFAULT_SORT
    candidates_per_cycle: int = 3
    take_profit_pct: Optional[float] = 0.6
    stop_loss_multiplier: Optional[float] = 2.0
    execution_mode: ExecutionMode = ExecutionMode.PAPER
    confirm_live: bool = False
    state_path: Optional[str] = None
    risk_state_path: Optional[str] = None
    status_interval_sec: float = 60.0
    """How often to log the one-line portfolio status. 0 disables it."""

    reconcile_interval_sec: float = 300.0
    """How often to re-check the local book against the exchange. 0 disables
    the periodic check; the startup check always runs in LIVE mode."""

    halt_on_reconcile_mismatch: bool = True
    """Whether a discrepancy stops new entries. On by default: every kind of
    mismatch means the engine is reasoning about a book that does not exist,
    and continuing to size and place orders against a wrong picture is worse
    than doing nothing until a human looks."""

    subscription_filter: Optional[SubscriptionFilter] = None
    """Which instruments to actually stream. None = the default window
    (see Data_Feeder/subscription_filter.py); SubscriptionFilter.unfiltered()
    subscribes to every listed option."""

    install_signal_handlers: bool = True
    """Only valid for the single-engine CLI. When several engines share one
    process (the web UI runs each bot as its own engine), a per-engine
    SIGINT handler would mean the last one constructed silently owns
    Ctrl+C for everybody - so the supervisor turns this off and drives
    shutdown explicitly."""


class TradingEngine:
    def __init__(
        self,
        config: EngineConfig,
        *,
        risk_limits: Optional[RiskLimits] = None,
        executor=None,
        alerts: Optional[AlertManager] = None,
    ):
        self.config = config
        self.logger = get_logger("trading_engine")

        self.feeder = DeribitRealtimeOptionChainFeeder(
            currency=config.currency,
            testnet=config.testnet,
            publish_interval_sec=config.publish_interval_sec,
            subscription_filter=config.subscription_filter or SubscriptionFilter(),
        )
        registry = build_default_registry()
        self.active_strategies = [registry.get(t) for t in config.strategy_types]

        self.alerts = alerts or AlertManager()
        self.health = HealthMonitor(self.alerts)

        risk_kwargs = {"state_path": config.risk_state_path} if config.risk_state_path else {}
        self.risk = RiskManager(risk_limits, **risk_kwargs)

        store_kwargs = {"state_path": config.state_path} if config.state_path else {}
        self.store = PositionStore(**store_kwargs)
        self.metrics = MetricsCollector(self.store)

        self.executor = executor
        self.gateway = ExecutionGateway(
            mode=config.execution_mode, confirm_live=config.confirm_live, executor=executor
        )

        self._shutdown = asyncio.Event()
        self._last_status_at = 0.0
        self._last_reconcile_at = 0.0
        self.last_reconciliation = None

    # ---- lifecycle ------------------------------------------------------

    def request_shutdown(self) -> None:
        self.logger.info("Shutdown requested")
        self._shutdown.set()

    def _install_signal_handlers(self) -> None:
        loop = asyncio.get_event_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, self.request_shutdown)
            except NotImplementedError:
                pass  # unsupported on this platform; Ctrl+C still raises KeyboardInterrupt

    async def run(self) -> None:
        if self.config.install_signal_handlers:
            self._install_signal_handlers()
        self.logger.info(
            f"Starting TradingEngine: currency={self.config.currency} "
            f"mode={self.config.execution_mode.value} "
            f"strategies={[s.value for s in self.config.strategy_types]} "
            f"open_positions={self.store.open_position_count()}"
        )
        if self.risk.is_halted:
            self.alerts.critical(
                "risk.halted_at_start",
                f"engine started in a halted state: {self.risk.state.data.halt_reason}",
            )

        # Days-to-expiry, the daily-loss rollover and the box-spread rate
        # maths all read the wall clock. A host that is minutes out will
        # expire options early and annualize over the wrong tenor.
        await self._check_clock()

        # Before touching the market, confirm the book we loaded from disk is
        # the book the exchange thinks we have. A crash between placing an
        # order and recording it, or a trade made by hand, leaves the two out
        # of step - and starting to trade on top of a wrong picture is how a
        # small problem becomes an expensive one.
        await self.reconcile_positions()

        try:
            async for chain in self.feeder.stream():
                if self._shutdown.is_set():
                    break
                started = time.monotonic()
                try:
                    await self._run_cycle(chain)
                except Exception as exc:  # one bad cycle must not kill the engine
                    self.health.record_error()
                    self.logger.exception(f"Cycle failed: {exc}")
                    self.alerts.critical("cycle.failed", str(exc))
                else:
                    self.health.record_cycle(time.monotonic() - started)
                self.health.check()
        finally:
            await self.feeder.stop()
            self.logger.info("TradingEngine stopped")

    # ---- one cycle ------------------------------------------------------

    async def _run_cycle(self, chain) -> None:
        # Whatever we hold must keep streaming regardless of the subscription
        # filter's strike window: an unsubscribed leg cannot be marked to
        # market, so its take-profit and stop-loss would silently stop
        # firing. Refreshed every cycle so newly opened positions are pinned
        # before the next subscription sync can drop them.
        self.feeder.pin_instruments(
            leg.contract_name for position in self.store.get_open_positions() for leg in position.legs
        )

        portfolio = PortfolioContext.build(self.store, chain)

        breached, drawdown = self.risk.check_drawdown(portfolio.unrealized_pnl)
        if breached:
            self.alerts.critical(
                "risk.drawdown_halt",
                f"drawdown {drawdown:.6f} breached the limit - new entries halted",
                drawdown=round(drawdown, 6),
            )

        if portfolio.positions_unpriced:
            self.alerts.warning(
                "portfolio.unpriced_positions",
                f"{portfolio.positions_unpriced} open position(s) could not be marked - "
                f"their legs are no longer quoted",
            )

        await self._monitor_open_positions(chain)
        await self._maybe_reconcile()

        if self.risk.is_halted:
            self.alerts.warning("risk.halted", "engine halted - skipping new entries")
        elif self.risk.daily_loss_breached():
            self.alerts.warning(
                "risk.daily_loss",
                f"daily loss breaker active (realized {self.risk.state.realized_today:.6f}) - skipping new entries",
            )
        else:
            # Positions may have closed above, so rebuild the view the entry
            # decisions are made against rather than reusing a stale one.
            await self._scan_and_enter(chain, PortfolioContext.build(self.store, chain))

        self._maybe_log_status(chain)

    async def _check_clock(self) -> None:
        """Compare the host clock against Deribit's, if the feeder can reach
        it. Guarded on the attribute rather than assumed: test feeders have no
        REST client, and an unconditional call would make the suite hit the
        network - which the CI explicitly forbids, for good reason."""
        rest_client = getattr(self.feeder, "_rest_client", None)
        if rest_client is None:
            return
        await asyncio.to_thread(report_clock_skew, rest_client, self.alerts, self.logger)

    # ---- reconciliation --------------------------------------------------

    @property
    def _reconciliation_applies(self) -> bool:
        """Only meaningful against a real account. In PAPER mode there are no
        exchange positions by definition, so every local position would look
        like a MISSING discrepancy and halt the engine immediately."""
        return self.config.execution_mode is ExecutionMode.LIVE and self.executor is not None

    async def reconcile_positions(self) -> Optional[ReconciliationReport]:
        """Compare the local book against the exchange and act on any
        difference. Returns None when reconciliation does not apply."""
        if not self._reconciliation_applies:
            return None

        try:
            rows = await asyncio.to_thread(self.executor.get_positions, self.config.currency)
        except Exception as exc:
            # Not being able to check is itself worth knowing about - it
            # means we are trading blind to any drift - but a transient REST
            # failure should not halt a healthy engine.
            self.logger.error(f"Could not fetch exchange positions: {exc}")
            self.alerts.warning("reconcile.unavailable", f"position check failed: {exc}")
            return None

        report = reconcile(self.store.get_open_positions(), rows)
        self.last_reconciliation = report
        self._last_reconcile_at = time.monotonic()

        if report.is_clean:
            self.logger.info(f"Position reconciliation: {report.summary()}")
            return report

        for finding in report.findings:
            self.logger.error(f"RECONCILIATION: {finding.detail}")
        self.alerts.critical(
            "reconcile.mismatch",
            f"local book does not match the exchange - {report.summary()}",
            findings=len(report.findings),
        )

        if self.config.halt_on_reconcile_mismatch:
            self.risk.state.halt(
                f"position reconciliation failed: {report.summary()} - "
                f"verify against Deribit before resuming"
            )
        return report

    async def _maybe_reconcile(self) -> None:
        if not self._reconciliation_applies or self.config.reconcile_interval_sec <= 0:
            return
        if time.monotonic() - self._last_reconcile_at < self.config.reconcile_interval_sec:
            return
        await self.reconcile_positions()

    def _maybe_log_status(self, chain) -> None:
        if self.config.status_interval_sec <= 0:
            return
        now = time.monotonic()
        if now - self._last_status_at < self.config.status_interval_sec:
            return
        self._last_status_at = now
        snapshot = self.metrics.snapshot(chain, PortfolioContext.build(self.store, chain), self.risk.state)
        self.logger.info(snapshot.format_line())

    def status_snapshot(self, chain):
        """On-demand portfolio snapshot - the same object the periodic status
        line renders from, for callers that want the structured form."""
        return self.metrics.snapshot(chain, PortfolioContext.build(self.store, chain), self.risk.state)

    # ---- entries --------------------------------------------------------

    async def _scan_and_enter(self, chain, portfolio: PortfolioContext) -> None:
        loop = asyncio.get_event_loop()
        for strategy in self.active_strategies:
            opportunities = await loop.run_in_executor(
                None,
                lambda s=strategy: scan_chain(
                    s,
                    chain,
                    self.config.scan_config,
                    filters=self.config.filters,
                    sort=self.config.sort,
                    top_n=self.config.candidates_per_cycle,
                ),
            )
            for opp in opportunities:
                decision = self.risk.assess(opp, portfolio)
                if not decision.approved:
                    self.logger.debug(f"Rejected {opp.strategy_type.value}: {decision.reason}")
                    continue
                if self._open(opp, decision):
                    # The book changed, so later strategies in this cycle
                    # must see the updated exposure.
                    portfolio = PortfolioContext.build(self.store, chain)
                break  # at most one new position per strategy per cycle

    def _open(self, opportunity, decision) -> bool:
        try:
            position = self.gateway.open_position(
                opportunity,
                self.store,
                contracts=decision.sizing.contracts,
                take_profit_pct=self.config.take_profit_pct,
                stop_loss_multiplier=self.config.stop_loss_multiplier,
            )
        except ExecutionError as exc:
            self.logger.error(f"Failed to enter {opportunity.strategy_type.value}: {exc}")
            self.alerts.critical(
                "execution.open_failed", f"{opportunity.strategy_type.value}: {exc}"
            )
            return False

        self.logger.info(
            f"Entered {position.position_id} ({decision.sizing.contracts:g} contracts, "
            f"margin~{position.margin_estimate:.4f}, rr={opportunity.risk_reward})"
        )
        self.alerts.info(
            "position.opened",
            f"{position.position_id} at {decision.sizing.contracts:g} contracts",
            margin=round(position.margin_estimate or 0.0, 6),
        )
        return True

    # ---- exits ----------------------------------------------------------

    async def _monitor_open_positions(self, chain) -> None:
        for position in self.store.get_open_positions():
            # Total, not per-contract: the exit thresholds it is measured
            # against are totals too (see PositionStore.open_position).
            pnl = position.unrealized_pnl(chain)
            if pnl is None:
                if self._is_past_expiry(position.expiry_yyyymmdd):
                    self._reconcile_expired_position(position)
                continue
            should_close, reason = self._should_close(position, pnl)
            if not should_close:
                continue
            try:
                self.gateway.close_position(position, self.store, reason=reason, chain=chain)
            except ExecutionError as exc:
                self.logger.error(f"Failed to close {position.position_id}: {exc}")
                self.alerts.critical("execution.close_failed", f"{position.position_id}: {exc}")
                continue

            # What the book recorded, which is the position total net of
            # commission - the gateway returns the gross figure. Feeding the
            # breakers anything else means fees never count against the daily
            # loss limit or the drawdown.
            total = position.realized_pnl or 0.0
            self.risk.record_realized_pnl(total)
            self.logger.info(
                f"Closed {position.position_id}: {reason} "
                f"(pnl={total:+.6f} coin net of fees over {position.contracts:g} contracts)"
            )
            self.alerts.info("position.closed", f"{position.position_id}: {reason}", pnl=round(total, 6))

    @staticmethod
    def _should_close(position: Position, pnl: float):
        """`pnl` is the position's TOTAL unrealized P&L, matching the units
        the thresholds were stored in."""
        if position.take_profit_pnl is not None and pnl >= position.take_profit_pnl:
            return True, "Take Profit"
        if position.stop_loss_pnl is not None and pnl <= -position.stop_loss_pnl:
            return True, "Stop Loss"
        return False, None

    @staticmethod
    def _is_past_expiry(expiry_yyyymmdd: str) -> bool:
        try:
            expiry = date(int(expiry_yyyymmdd[:4]), int(expiry_yyyymmdd[4:6]), int(expiry_yyyymmdd[6:8]))
        except (ValueError, IndexError):
            return False
        return datetime.now(timezone.utc).date() > expiry

    def _reconcile_expired_position(self, position: Position) -> None:
        """The position's expiry has passed and it is no longer on the chain,
        meaning Deribit has already settled it exchange-side. We cannot know
        the exact settlement price without querying trade history, so rather
        than leaving a phantom position OPEN forever (quietly consuming
        margin and position-count headroom), close it locally with an honest
        unknown P&L and flag it loudly for manual reconciliation."""
        self.logger.error(
            f"Position {position.position_id} is past its {position.expiry_yyyymmdd} expiry and no longer "
            f"quoted - Deribit has settled it already. Closing locally as unreconciled; verify actual "
            f"settlement P&L against Deribit's trade history."
        )
        self.alerts.critical(
            "position.expired_unreconciled",
            f"{position.position_id} expired {position.expiry_yyyymmdd} - settled by Deribit, "
            f"local P&L unknown, needs manual reconciliation",
        )
        self.store.close_position(position.position_id, realized_pnl=None, reason="EXPIRED_UNRECONCILED")
