"""
Tests for the connection lifecycle in DeribitWebSocketClient - the part
that wraps websockets.connect() and therefore can't be exercised by
test_ws_client.py's message-handling tests alone. Patches
Data_Feeder.deribit_ws_client.websockets.connect with a fake connection
object so start()/stop()/reconnect can be driven deterministically with no
real network.
"""

import asyncio
import json

import pytest

import Data_Feeder.deribit_ws_client as ws_client_module
from Data_Feeder.deribit_ws_client import DeribitWebSocketClient


class FakeConnection:
    """Async context manager + async iterator standing in for a websockets
    connection. Auto-acks every JSON-RPC request it's sent (so
    _set_heartbeat()/subscribe() calls resolve), and blocks __anext__ until
    either a message is queued or close() is called."""

    def __init__(self):
        self.sent = []
        self._queue: asyncio.Queue = asyncio.Queue()
        self._closed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def send(self, msg):
        payload = json.loads(msg)
        self.sent.append(payload)
        if "id" in payload:
            await self._queue.put(json.dumps({"jsonrpc": "2.0", "id": payload["id"], "result": "ok"}))

    def push(self, message: dict):
        self._queue.put_nowait(json.dumps(message))

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self._closed and self._queue.empty():
            raise StopAsyncIteration
        get_task = asyncio.ensure_future(self._queue.get())
        try:
            return await asyncio.wait_for(get_task, timeout=5.0)
        except asyncio.TimeoutError:
            raise StopAsyncIteration from None

    async def close(self):
        self._closed = True
        await self._queue.put("__CLOSE__")  # unblock a pending __anext__


def patch_connect(monkeypatch, fake_conn):
    def fake_connect(url, **kwargs):
        return fake_conn

    monkeypatch.setattr(ws_client_module.websockets, "connect", fake_connect)


def test_connect_and_serve_sets_heartbeat_and_invokes_on_reconnect(monkeypatch):
    fake_conn = FakeConnection()
    patch_connect(monkeypatch, fake_conn)

    client = DeribitWebSocketClient(heartbeat_interval_sec=30)
    reconnect_calls = []

    async def on_reconnect():
        reconnect_calls.append(True)

    client.set_on_reconnect(on_reconnect)

    async def run():
        task = asyncio.ensure_future(client._connect_and_serve())
        await asyncio.wait_for(client.connected_event.wait(), timeout=2.0)

        assert reconnect_calls == [True]
        assert any(f.get("method") == "public/set_heartbeat" for f in fake_conn.sent)

        await fake_conn.close()
        await asyncio.wait_for(task, timeout=2.0)
        assert client._ws is None  # cleaned up after the connection ends

    asyncio.run(run())


def test_connect_and_serve_routes_incoming_ticker_to_notification_handler(monkeypatch):
    fake_conn = FakeConnection()
    patch_connect(monkeypatch, fake_conn)

    client = DeribitWebSocketClient()
    received = []

    async def handler(channel, data):
        received.append((channel, data))

    client.set_notification_handler(handler)

    async def run():
        task = asyncio.ensure_future(client._connect_and_serve())
        await asyncio.wait_for(client.connected_event.wait(), timeout=2.0)

        fake_conn.push(
            {
                "jsonrpc": "2.0",
                "method": "subscription",
                "params": {"channel": "ticker.BTC-1JAN26-60000-C.100ms", "data": {"best_bid_price": 0.02}},
            }
        )
        for _ in range(200):
            if received:
                break
            await asyncio.sleep(0.005)
        assert received == [("ticker.BTC-1JAN26-60000-C.100ms", {"best_bid_price": 0.02})]

        await fake_conn.close()
        await asyncio.wait_for(task, timeout=2.0)

    asyncio.run(run())


def test_start_and_stop_full_lifecycle(monkeypatch):
    fake_conn = FakeConnection()
    patch_connect(monkeypatch, fake_conn)

    client = DeribitWebSocketClient()

    async def run():
        await client.start()
        await client.wait_connected(timeout=2.0)
        assert client.connected_event.is_set()

        await client.stop()
        assert client._run_task is None

    asyncio.run(run())


def test_keepalive_is_enabled_on_connect(monkeypatch):
    """ping_interval was once None, which left a half-open TCP connection
    (laptop suspend, wifi change, silent middlebox timeout) with no way to be
    detected: the peer sends no FIN, so the read loop blocks forever and the
    engine keeps pricing a frozen book. Deribit answers RFC 6455 pings, so
    keepalive must stay on."""
    captured = {}

    def fake_connect(url, **kwargs):
        captured.update(kwargs)
        return FakeConnection()

    monkeypatch.setattr(ws_client_module.websockets, "connect", fake_connect)
    client = DeribitWebSocketClient(ping_interval_sec=20.0, ping_timeout_sec=20.0)

    async def run():
        task = asyncio.ensure_future(client._connect_and_serve())
        await asyncio.wait_for(client.connected_event.wait(), timeout=2.0)
        task.cancel()

    asyncio.run(run())

    assert captured["ping_interval"] == 20.0
    assert captured["ping_timeout"] == 20.0


def test_stall_watchdog_closes_a_silent_connection(monkeypatch):
    """Second line of defence behind ping/pong: with subscriptions live,
    traffic is continuous, so prolonged total silence means a dead session
    even if the ping never noticed."""
    fake_conn = FakeConnection()
    patch_connect(monkeypatch, fake_conn)
    client = DeribitWebSocketClient(stall_timeout_sec=0.2)

    async def run():
        task = asyncio.ensure_future(client._connect_and_serve())
        await asyncio.wait_for(client.connected_event.wait(), timeout=2.0)
        # Never push anything; the watchdog should tear the session down.
        await asyncio.wait_for(task, timeout=3.0)
        assert fake_conn._closed is True

    asyncio.run(run())


def test_stall_watchdog_leaves_a_busy_connection_alone(monkeypatch):
    fake_conn = FakeConnection()
    patch_connect(monkeypatch, fake_conn)
    client = DeribitWebSocketClient(stall_timeout_sec=0.5)

    async def run():
        task = asyncio.ensure_future(client._connect_and_serve())
        await asyncio.wait_for(client.connected_event.wait(), timeout=2.0)

        # Keep traffic flowing for longer than the stall timeout.
        for _ in range(12):
            fake_conn.push({"jsonrpc": "2.0", "method": "heartbeat", "params": {"type": "heartbeat"}})
            await asyncio.sleep(0.06)

        assert not task.done(), "watchdog closed a connection that was actively receiving"
        assert fake_conn._closed is False
        task.cancel()

    asyncio.run(run())


def test_any_frame_refreshes_the_liveness_clock():
    async def run():
        client = DeribitWebSocketClient()
        client._last_message_at = 0.0
        await client._handle_message(json.dumps({"jsonrpc": "2.0", "method": "unknown"}))
        assert client._last_message_at > 0.0

    asyncio.run(run())


def test_reconnect_backoff_is_jittered(monkeypatch):
    """Without jitter, several bots that lost a shared upstream all wake and
    reconnect at exactly the same instant."""
    delays = []

    async def fake_sleep(d):
        delays.append(d)
        raise asyncio.CancelledError  # stop after the first backoff

    def failing_connect(url, **kwargs):
        raise OSError("connection refused")

    monkeypatch.setattr(ws_client_module.websockets, "connect", failing_connect)
    monkeypatch.setattr(ws_client_module.asyncio, "sleep", fake_sleep)

    client = DeribitWebSocketClient(min_backoff_sec=10.0)

    async def run():
        try:
            await client._run_forever()
        except asyncio.CancelledError:
            pass

    asyncio.run(run())

    assert delays, "no backoff recorded"
    # 10s base, jittered into [7.5, 12.5] - and not exactly the base value
    assert 7.5 <= delays[0] <= 12.5
    assert delays[0] != 10.0


def test_run_forever_reconnects_after_a_dropped_connection(monkeypatch):
    """First connection drops immediately; the client must reconnect
    (with backoff) rather than giving up."""
    connections = [FakeConnection(), FakeConnection()]
    call_count = {"n": 0}

    def fake_connect(url, **kwargs):
        conn = connections[min(call_count["n"], len(connections) - 1)]
        call_count["n"] += 1
        return conn

    monkeypatch.setattr(ws_client_module.websockets, "connect", fake_connect)

    client = DeribitWebSocketClient(min_backoff_sec=0.01, max_backoff_sec=0.02)

    async def run():
        await client.start()
        await client.wait_connected(timeout=2.0)

        # drop the first connection - _run_forever should notice, back off
        # briefly, and reconnect using the second fake connection
        await connections[0].close()
        for _ in range(400):
            if call_count["n"] >= 2:
                break
            await asyncio.sleep(0.005)
        assert call_count["n"] >= 2

        await client.stop()

    asyncio.run(run())
