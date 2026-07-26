"""
Orchestration tests for DeribitRealtimeOptionChainFeeder: swaps in fake REST
and websocket clients so the full instrument-discovery / subscribe /
notification / snapshot cycle can be exercised without any network.
"""

import asyncio
import time

from Data_Feeder.deribit_chain_mapper import InstrumentMeta
from Data_Feeder.deribit_realtime_feeder import DeribitRealtimeOptionChainFeeder


class FakeRestClient:
    def __init__(self, instruments):
        self.instruments = instruments
        self.call_count = 0

    def get_instruments(self):
        self.call_count += 1
        return self.instruments


class FakeWsClient:
    def __init__(self):
        self.subscribed = []
        self.unsubscribed = []
        self.started = False
        self.stopped = False
        self.connected_event = asyncio.Event()

    def set_notification_handler(self, handler):
        self._notification_handler = handler

    def set_on_reconnect(self, callback):
        self._on_reconnect = callback

    async def start(self):
        self.started = True
        self.connected_event.set()

    async def stop(self):
        self.stopped = True

    async def wait_connected(self, timeout=None):
        return

    async def subscribe(self, channels, batch_size=100):
        new = [c for c in channels if c not in set(self.subscribed)]
        self.subscribed.extend(new)

    async def unsubscribe(self, channels, batch_size=100):
        dropped = set(channels)
        self.unsubscribed.extend(sorted(dropped & set(self.subscribed)))
        self.subscribed = [c for c in self.subscribed if c not in dropped]

    @property
    def subscribed_channels(self):
        return list(self.subscribed)


def make_feeder(instruments=None):
    feeder = DeribitRealtimeOptionChainFeeder(currency="BTC")
    feeder._rest_client = FakeRestClient(instruments or [])
    feeder._ws_client = FakeWsClient()
    return feeder


def _instrument_row(name, strike, option_type, expiry_ms=1767225600000):
    return {
        "instrument_name": name,
        "strike": strike,
        "option_type": option_type,
        "expiration_timestamp": expiry_ms,
        "base_currency": "BTC",
    }


def test_load_instruments_populates_index():
    feeder = make_feeder([_instrument_row("BTC-1JAN26-60000-C", 60000, "call")])
    asyncio.run(feeder._load_instruments())
    assert "BTC-1JAN26-60000-C" in feeder._instrument_index


def test_resubscribe_all_uses_existing_index_without_reloading():
    feeder = make_feeder([_instrument_row("BTC-1JAN26-60000-C", 60000, "call")])
    asyncio.run(feeder._load_instruments())
    assert feeder._rest_client.call_count == 1

    asyncio.run(feeder._resubscribe_all())

    assert feeder._rest_client.call_count == 1  # did not reload - index was already populated
    assert feeder._ws_client.subscribed == ["ticker.BTC-1JAN26-60000-C.100ms"]


def test_resubscribe_all_loads_instruments_if_index_empty():
    feeder = make_feeder([_instrument_row("BTC-1JAN26-60000-C", 60000, "call")])
    assert feeder._instrument_index == {}

    asyncio.run(feeder._resubscribe_all())

    assert feeder._rest_client.call_count == 1
    assert feeder._ws_client.subscribed == ["ticker.BTC-1JAN26-60000-C.100ms"]


def test_on_notification_updates_strike_state_and_marks_dirty():
    feeder = make_feeder()
    feeder._instrument_index = {
        "BTC-1JAN26-60000-C": InstrumentMeta("BTC-1JAN26-60000-C", "BTC", 60000.0, "call", "20260101")
    }
    assert feeder._dirty is False

    asyncio.run(feeder._on_notification("ticker.BTC-1JAN26-60000-C.100ms", {"best_bid_price": 0.02}))

    assert feeder._dirty is True
    assert feeder._strike_state["20260101"][60000.0]["call"]["ticker"]["best_bid_price"] == 0.02


def test_on_notification_ignores_unknown_instrument():
    feeder = make_feeder()
    asyncio.run(feeder._on_notification("ticker.UNKNOWN-INSTRUMENT.100ms", {"best_bid_price": 0.02}))
    assert feeder._dirty is False
    assert feeder._strike_state == {}


def test_on_notification_ignores_malformed_channel():
    feeder = make_feeder()
    feeder._instrument_index = {
        "BTC-1JAN26-60000-C": InstrumentMeta("BTC-1JAN26-60000-C", "BTC", 60000.0, "call", "20260101")
    }
    asyncio.run(feeder._on_notification("not-a-ticker-channel", {}))
    assert feeder._dirty is False


def test_on_notification_ignores_non_ticker_channel():
    feeder = make_feeder()
    asyncio.run(feeder._on_notification("book.BTC-1JAN26-60000-C.100ms", {}))
    assert feeder._dirty is False


def test_start_loads_instruments_and_starts_websocket():
    feeder = make_feeder([_instrument_row("BTC-1JAN26-60000-C", 60000, "call")])

    async def run():
        await feeder.start()
        try:
            assert feeder._ws_client.started is True
            assert feeder._instrument_index  # loaded
            assert feeder._refresh_task is not None
        finally:
            feeder._refresh_task.cancel()

    asyncio.run(run())


def test_stop_cancels_refresh_task_and_stops_websocket():
    feeder = make_feeder([_instrument_row("BTC-1JAN26-60000-C", 60000, "call")])

    async def run():
        await feeder.start()
        await feeder.stop()
        assert feeder._ws_client.stopped is True
        # stop() only *requests* cancellation (task.cancel() is non-blocking) -
        # give the task a chance to actually process the CancelledError.
        try:
            await asyncio.wait_for(feeder._refresh_task, timeout=1.0)
        except asyncio.CancelledError:
            pass
        assert feeder._refresh_task.cancelled() or feeder._refresh_task.done()

    asyncio.run(run())


def test_snapshot_builds_chain_from_current_state():
    feeder = make_feeder()
    feeder._instrument_index = {
        "BTC-1JAN26-60000-C": InstrumentMeta("BTC-1JAN26-60000-C", "BTC", 60000.0, "call", "20260101")
    }
    asyncio.run(feeder._on_notification("ticker.BTC-1JAN26-60000-C.100ms", {"best_bid_price": 0.02, "underlying_price": 65000.0}))

    chain = asyncio.run(feeder.snapshot())

    assert chain.currency == "BTC"
    assert chain.expiries[0].strikes[0].calls_bid_coin == 0.02


def test_refresh_picks_up_newly_listed_instruments():
    feeder = make_feeder([_instrument_row("BTC-1JAN26-60000-C", 60000, "call")])
    asyncio.run(feeder._load_instruments())
    asyncio.run(feeder._sync_subscriptions())
    assert feeder._ws_client.subscribed == ["ticker.BTC-1JAN26-60000-C.100ms"]

    feeder._rest_client.instruments.append(_instrument_row("BTC-1JAN26-65000-C", 65000, "call"))
    asyncio.run(feeder._refresh_instruments_once())

    assert set(feeder._ws_client.subscribed) == {
        "ticker.BTC-1JAN26-60000-C.100ms",
        "ticker.BTC-1JAN26-65000-C.100ms",
    }
    assert set(feeder._instrument_index.keys()) == {"BTC-1JAN26-60000-C", "BTC-1JAN26-65000-C"}


def test_refresh_does_not_resubscribe_what_is_already_streaming():
    """Reconciling to the desired set must be idempotent - repeated refreshes
    should not re-issue subscribe calls for channels already live."""
    feeder = make_feeder([_instrument_row("BTC-1JAN26-60000-C", 60000, "call")])
    asyncio.run(feeder._load_instruments())
    asyncio.run(feeder._sync_subscriptions())
    before = list(feeder._ws_client.subscribed)

    asyncio.run(feeder._refresh_instruments_once())

    assert feeder._ws_client.subscribed == before
    assert feeder._ws_client.unsubscribed == []


def test_slow_rest_call_does_not_block_the_event_loop():
    """DeribitAPIClient is synchronous requests, measured at ~1.1s for BTC's
    870 instruments. Awaiting it inline froze the whole loop for that long on
    every refresh - no websocket frames read, no heartbeat answered, and a
    backlog to dig out of after. It has to run off-loop."""
    feeder = make_feeder([_instrument_row("BTC-1JAN26-60000-C", 60000, "call")])

    def slow_get():
        time.sleep(0.6)
        return feeder._rest_client.instruments

    feeder._rest_client.get_instruments = slow_get

    async def run():
        ticks = 0

        async def heartbeat():
            nonlocal ticks
            while True:
                await asyncio.sleep(0.05)
                ticks += 1

        beat = asyncio.create_task(heartbeat())
        await feeder._load_instruments()
        beat.cancel()

        # A blocked loop would let through ~0 ticks during the 0.6s call.
        assert ticks >= 5, f"event loop starved during the REST call (only {ticks} ticks)"
        assert feeder._instrument_index

    asyncio.run(run())


def test_refresh_instruments_once_survives_rest_client_error():
    feeder = make_feeder([_instrument_row("BTC-1JAN26-60000-C", 60000, "call")])

    def boom():
        raise RuntimeError("REST API down")

    feeder._rest_client.get_instruments = boom

    asyncio.run(feeder._refresh_instruments_once())  # must not raise


def test_stream_only_yields_when_dirty():
    feeder = make_feeder([_instrument_row("BTC-1JAN26-60000-C", 60000, "call")])
    feeder.publish_interval_sec = 0.01

    async def run():
        gen = feeder.stream()
        try:
            # stream()'s first __anext__() runs start() -> _load_instruments(),
            # which populates the index from the fake REST client - only
            # after that does _on_notification recognize the instrument and
            # mark _dirty. Consume the generator concurrently with firing
            # the notification once the index is actually populated.
            next_task = asyncio.ensure_future(gen.__anext__())
            for _ in range(200):
                if feeder._instrument_index:
                    break
                await asyncio.sleep(0.005)
            assert feeder._instrument_index, "instrument index never populated"

            await feeder._on_notification("ticker.BTC-1JAN26-60000-C.100ms", {"best_bid_price": 0.01})
            chain = await asyncio.wait_for(next_task, timeout=2.0)
            assert chain.expiries[0].strikes[0].calls_bid_coin == 0.01
        finally:
            await gen.aclose()
        assert feeder._ws_client.stopped is True  # stream()'s finally: await self.stop() ran

    asyncio.run(run())
