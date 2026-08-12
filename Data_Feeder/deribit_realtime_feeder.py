"""
Realtime Deribit option-chain feeder.

Discovers the live instrument list over REST (reusing DeribitAPIClient from
deribit_data_feeder.py), then streams ticker updates over the Deribit v2
websocket API and keeps an in-memory option chain in the Solon generic
schema (DeribitOptionChainExtended, see deribit_chain_models.py), refreshed
and re-published on a fixed cadence so consumers get a coherent, throttled
snapshot instead of a flood of per-tick updates.

Usage:
    feeder = DeribitRealtimeOptionChainFeeder(currency="BTC")
    async for chain in feeder.stream():
        ...  # chain: DeribitOptionChainExtended
"""

from __future__ import annotations

import asyncio
import sys
import os
from typing import AsyncIterator, Dict, Iterable, Optional, Set

if __name__ == "__main__":
    sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Always import siblings by their package path. Importing them bare (which
# works because this directory ends up on sys.path) loads the *same file*
# a second time under a different module name, giving two distinct copies of
# every class and of module-level state. isinstance checks then fail against
# the "wrong" copy and patching one leaves the other untouched - the sort of
# bug that costs an afternoon.
from logger import get_logger
from Data_Feeder.deribit_rest_client import DeribitAPIClient
from Data_Feeder.deribit_ws_client import DeribitWebSocketClient
from Data_Feeder.deribit_chain_mapper import build_instrument_index, apply_ticker_update, build_option_chain
from Data_Feeder.deribit_chain_models import DeribitOptionChainExtended
from Data_Feeder.subscription_filter import SubscriptionFilter
from engine.settlement import market_for

TICKER_INTERVAL = "100ms"  # Deribit-recommended default for public tickers ("raw" is unthrottled)


class DeribitRealtimeOptionChainFeeder:
    """Keeps a live DeribitOptionChainExtended for one currency, fed via websocket."""

    def __init__(
        self,
        currency: str = "BTC",
        *,
        testnet: bool = False,
        publish_interval_sec: float = 1.0,
        instrument_refresh_sec: float = 300.0,
        subscription_filter: Optional[SubscriptionFilter] = None,
        resubscribe_interval_sec: float = 60.0,
    ):
        self.market = market_for(currency) if isinstance(currency, str) else currency
        self.currency = self.market.name
        # Which currency bucket Deribit files these instruments under. Inverse
        # options are grouped by their coin (BTC); linear ones are all grouped
        # under the settlement stablecoin, so asking for USDC returns all 2624
        # of them across seven underlyings - hence the prefix filter below.
        self._rest_currency = (
            self.market.base if self.market.is_inverse else self.market.settlement_currency
        )
        self.publish_interval_sec = publish_interval_sec
        self.instrument_refresh_sec = instrument_refresh_sec
        self.subscription_filter = subscription_filter or SubscriptionFilter.unfiltered()
        self.resubscribe_interval_sec = resubscribe_interval_sec

        self.logger = get_logger("DeribitRealtimeFeeder")
        self._rest_client = DeribitAPIClient(
            currency=self._rest_currency,
            # Always the underlying's index, never the settlement currency's.
            index_name=f"{self.market.base.lower()}_usd",
        )
        self._ws_client = DeribitWebSocketClient(testnet=testnet)
        self._ws_client.set_notification_handler(self._on_notification)
        self._ws_client.set_on_reconnect(self._resubscribe_all)

        self._instrument_index: Dict[str, object] = {}
        self._strike_state: Dict[str, Dict[float, Dict[str, dict]]] = {}
        self._state_lock = asyncio.Lock()
        self._dirty = False
        self._spot: Optional[float] = None

        self._pinned: Set[str] = set()
        """Instruments that must stay subscribed no matter what the filter
        says, because the engine holds a position in them. An unsubscribed
        leg cannot be marked to market, which means its take-profit and stop
        loss would never fire again - a filter for *efficiency* must never be
        able to cost you an exit."""

        self._refresh_task: Optional[asyncio.Task] = None
        self._resubscribe_task: Optional[asyncio.Task] = None

    # ---- subscription set ----------------------------------------------

    def pin_instruments(self, names: Iterable[str]) -> None:
        """Called by the engine each cycle with the contracts it currently
        holds. Pinned instruments bypass the filter entirely."""
        self._pinned = set(names)

    def _desired_channels(self) -> Set[str]:
        # What is already streaming feeds back into the decision: the filter
        # keeps an instrument on a wider band than it adds one, so a strike
        # sitting near the boundary does not flip state every time spot
        # jitters past it.
        streaming = {
            name
            for name in (
                self._instrument_from_channel(c) for c in self._ws_client.subscribed_channels
            )
            if name
        }
        wanted = {
            name
            for name, meta in self._instrument_index.items()
            if name in self._pinned
            or self.subscription_filter.matches(
                meta, self._spot, already_streaming=name in streaming
            )
        }
        return {f"ticker.{name}.{TICKER_INTERVAL}" for name in wanted}

    @staticmethod
    def _instrument_from_channel(channel: str) -> Optional[str]:
        parts = channel.split(".")
        return parts[1] if len(parts) >= 2 and parts[0] == "ticker" else None

    async def _sync_subscriptions(self) -> None:
        """Bring the live subscription set in line with what the filter wants
        now. Spot drifts, expiries roll and positions open and close, so the
        desired set is not static."""
        async with self._state_lock:
            desired = self._desired_channels()
        current = set(self._ws_client.subscribed_channels)

        to_add = desired - current
        to_drop = current - desired

        if to_add:
            await self._ws_client.subscribe(sorted(to_add))
        if to_drop:
            await self._ws_client.unsubscribe(sorted(to_drop))
            # Data for a dropped channel stops updating, so leaving it in
            # place would quietly serve an ever-staler price as if it were
            # live. Drop it from the chain state too.
            async with self._state_lock:
                self._forget_instruments(
                    {n for n in (self._instrument_from_channel(c) for c in to_drop) if n}
                )

    def _forget_instruments(self, names: Set[str]) -> None:
        for name in names:
            meta = self._instrument_index.get(name)
            if meta is None:
                continue
            strikes = self._strike_state.get(meta.expiry_yyyymmdd)
            if not strikes:
                continue
            sides = strikes.get(meta.strike)
            if not sides:
                continue
            sides.pop(meta.option_type, None)
            if not sides:
                del strikes[meta.strike]
            if not strikes:
                del self._strike_state[meta.expiry_yyyymmdd]

    async def _periodic_resubscribe(self) -> None:
        while True:
            await asyncio.sleep(self.resubscribe_interval_sec)
            try:
                await self._sync_subscriptions()
            except Exception as exc:
                self.logger.error(f"Subscription sync failed: {exc}")

    async def _load_instruments(self) -> None:
        # DeribitAPIClient is synchronous (requests). Measured at ~1.1s for
        # BTC's 870 instruments - calling it directly from a coroutine would
        # freeze the entire event loop for that long, every refresh: no
        # websocket frames read, no heartbeat answered, and a backlog of
        # ticker updates to dig out of afterwards. Off to a thread it goes.
        raw = await asyncio.to_thread(self._rest_client.get_instruments)
        index = build_instrument_index(self._only_this_market(raw or []))
        async with self._state_lock:
            self._instrument_index = index
            self._prune_stale_expiries(index)
        self.logger.info(f"Loaded {len(index)} active {self.currency} option instruments")

    def _only_this_market(self, rows: list) -> list:
        """Keep just this market's instruments.

        A no-op for inverse markets, where the REST currency already selects
        exactly one book. It matters for linear ones: `currency=USDC` returns
        every USDC-settled option Deribit lists - BTC, ETH, SOL, XRP, AVAX,
        HYPE, TRX - and subscribing to all of them would quietly build a chain
        mixing seven different underlyings under one spot price."""
        prefix = self.market.instrument_prefix + "-"
        return [r for r in rows if str(r.get("instrument_name", "")).startswith(prefix)]

    def _prune_stale_expiries(self, fresh_index: Dict[str, object]) -> None:
        """REST get_instruments() only returns non-expired instruments, so
        any expiry_yyyymmdd bucket in _strike_state that's no longer
        represented in the fresh index belongs to instruments Deribit has
        delisted. Without this, a long-running process would keep serving
        frozen, increasingly stale snapshots for expired options forever -
        build_option_chain() has no other way to know they're gone."""
        live_expiries = {meta.expiry_yyyymmdd for meta in fresh_index.values()}
        stale = set(self._strike_state.keys()) - live_expiries
        for expiry in stale:
            del self._strike_state[expiry]
        if stale:
            self.logger.info(f"Pruned {len(stale)} expired expiry bucket(s) from local state: {sorted(stale)}")

    async def _resubscribe_all(self) -> None:
        """Runs on every (re)connect - Deribit drops subscriptions with the
        socket, so the full desired set has to be re-established."""
        async with self._state_lock:
            empty = not self._instrument_index
        if empty:
            await self._load_instruments()

        async with self._state_lock:
            channels = sorted(self._desired_channels())
            total = len(self._instrument_index)

        if not channels:
            return
        await self._ws_client.subscribe(channels)
        if self.subscription_filter.is_active and total:
            self.logger.info(
                f"Streaming {len(channels)}/{total} instruments "
                f"({100 * len(channels) / total:.0f}% - filtered by strike window and DTE)"
            )

    async def _on_notification(self, channel: str, data: dict) -> None:
        # channel format: "ticker.<instrument_name>.100ms"
        parts = channel.split(".")
        if len(parts) < 2 or parts[0] != "ticker":
            return
        instrument_name = parts[1]

        async with self._state_lock:
            meta = self._instrument_index.get(instrument_name)
            if meta is None:
                return
            apply_ticker_update(self._strike_state, meta, data)
            spot = data.get("underlying_price")
            if spot:
                self._spot = float(spot)
            self._dirty = True

    async def _bootstrap_spot(self) -> None:
        """Choosing which strikes to stream needs a spot price, but spot
        normally arrives *inside* the ticker stream - so on a cold start the
        filter would have nothing to measure against and would fall back to
        subscribing to everything. One REST call breaks the cycle."""
        if self._spot or not self.subscription_filter.is_active:
            return
        try:
            self._spot = await asyncio.to_thread(self._rest_client.get_index_price)
            if self._spot:
                self.logger.info(f"{self.currency} index price {self._spot:,.0f} (subscription filter reference)")
        except Exception as exc:
            self.logger.warning(f"Could not fetch index price ({exc}); streaming all instruments this cycle")

    async def _refresh_instruments_once(self) -> None:
        """One refresh cycle: reload the instrument list, then reconcile the
        subscription set. Split out from _periodic_instrument_refresh's sleep
        loop so it's independently testable without waiting on
        instrument_refresh_sec."""
        try:
            await self._load_instruments()
            await self._sync_subscriptions()
        except Exception as exc:
            self.logger.error(f"Instrument refresh failed: {exc}")

    async def _periodic_instrument_refresh(self) -> None:
        while True:
            await asyncio.sleep(self.instrument_refresh_sec)
            await self._refresh_instruments_once()

    async def start(self) -> None:
        await self._load_instruments()
        await self._bootstrap_spot()
        await self._ws_client.start()
        await self._ws_client.wait_connected(timeout=15)
        self._refresh_task = asyncio.create_task(self._periodic_instrument_refresh())
        if self.subscription_filter.is_active:
            self._resubscribe_task = asyncio.create_task(self._periodic_resubscribe())

    async def stop(self) -> None:
        for task in (self._refresh_task, self._resubscribe_task):
            if task is not None:
                task.cancel()
        await self._ws_client.stop()

    async def snapshot(self) -> DeribitOptionChainExtended:
        async with self._state_lock:
            return build_option_chain(self.currency, self._strike_state)

    async def stream(self) -> AsyncIterator[DeribitOptionChainExtended]:
        """Yield a fresh option-chain snapshot every `publish_interval_sec`,
        skipping publication when nothing changed since the last tick.

        Breaking out of this generator SHUTS THE FEEDER DOWN. The `finally`
        below calls stop(), which sets the client's `_stopping` flag and exits
        `_run_forever` - so the reconnect loop and the stall watchdog are gone
        for good, and the feeder will never recover a dropped socket again.
        That is correct for a real consumer finishing with the feed
        (trading_engine.py only breaks on deliberate shutdown), but it makes
        `async for chain in feeder.stream(): break` a trap: it looks like
        "grab one snapshot" and actually tears down the connection.

        For a one-off read use `await feeder.snapshot()` instead. To watch the
        feed while doing something else, iterate in a task that never breaks.
        """
        await self.start()
        try:
            while True:
                await asyncio.sleep(self.publish_interval_sec)
                async with self._state_lock:
                    if not self._dirty:
                        continue
                    self._dirty = False
                yield await self.snapshot()
        finally:
            await self.stop()


async def _demo() -> None:
    feeder = DeribitRealtimeOptionChainFeeder(currency="BTC", publish_interval_sec=2.0)
    count = 0
    async for chain in feeder.stream():
        count += 1
        total_strikes = sum(len(e.strikes) for e in chain.expiries)
        print(
            f"[{count}] {chain.currency} underlying={chain.underlying_price} "
            f"expiries={len(chain.expiries)} strikes={total_strikes}"
        )
        if count >= 5:
            break
    await feeder.stop()


if __name__ == "__main__":
    asyncio.run(_demo())
