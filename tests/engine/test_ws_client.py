"""
Tests for the JSON-RPC message-handling logic in DeribitWebSocketClient -
the part that's otherwise only exercised by live network smoke tests. Uses
a FakeWebSocket that auto-acks requests (simulating an immediate server
response) so request()/subscribe() round-trips resolve without a real
connection.
"""

import asyncio
import json

import pytest

from Data_Feeder.deribit_ws_client import DeribitWebSocketClient


class FakeWebSocket:
    """Records every sent frame; auto-acks any request whose method is in
    `auto_ack_methods` by feeding a synthetic success response back through
    the client, simulating a well-behaved server."""

    def __init__(self, client, auto_ack_methods=frozenset({"public/test", "public/set_heartbeat", "public/subscribe"})):
        self.client = client
        self.auto_ack_methods = auto_ack_methods
        self.sent = []

    async def send(self, msg):
        payload = json.loads(msg)
        self.sent.append(payload)
        if payload.get("method") in self.auto_ack_methods:
            response = json.dumps({"jsonrpc": "2.0", "id": payload["id"], "result": "ok"})
            asyncio.create_task(self.client._handle_message(response))


def make_client(**kwargs):
    return DeribitWebSocketClient(**kwargs)


def test_handle_message_resolves_pending_future_on_result():
    async def run():
        client = make_client()
        fut = asyncio.get_event_loop().create_future()
        client._pending[1] = fut
        await client._handle_message(json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"ok": True}}))
        assert fut.result() == {"ok": True}

    asyncio.run(run())


def test_handle_message_sets_exception_on_error_response():
    async def run():
        client = make_client()
        fut = asyncio.get_event_loop().create_future()
        client._pending[1] = fut
        await client._handle_message(json.dumps({"jsonrpc": "2.0", "id": 1, "error": {"message": "boom"}}))
        with pytest.raises(RuntimeError, match="Deribit RPC error"):
            fut.result()

    asyncio.run(run())


def test_handle_message_ignores_response_for_unknown_id():
    async def run():
        client = make_client()
        # no pending future registered for id=99 - must not raise
        await client._handle_message(json.dumps({"jsonrpc": "2.0", "id": 99, "result": "ok"}))

    asyncio.run(run())


def test_handle_message_malformed_json_does_not_raise():
    async def run():
        client = make_client()
        await client._handle_message("not valid json{{{")  # must be swallowed, not propagate

    asyncio.run(run())


def test_handle_message_dispatches_subscription_to_notification_handler():
    async def run():
        client = make_client()
        received = []

        async def handler(channel, data):
            received.append((channel, data))

        client.set_notification_handler(handler)
        msg = {
            "jsonrpc": "2.0",
            "method": "subscription",
            "params": {"channel": "ticker.BTC-1JAN26-60000-C.100ms", "data": {"best_bid_price": 0.02}},
        }
        await client._handle_message(json.dumps(msg))
        assert received == [("ticker.BTC-1JAN26-60000-C.100ms", {"best_bid_price": 0.02})]

    asyncio.run(run())


def test_heartbeat_test_request_triggers_public_test_response():
    async def run():
        client = make_client()
        client._ws = FakeWebSocket(client)
        msg = {"jsonrpc": "2.0", "method": "heartbeat", "params": {"type": "test_request"}}
        await client._handle_message(json.dumps(msg))
        await asyncio.sleep(0)  # let the scheduled response-handling task run
        methods_sent = [f["method"] for f in client._ws.sent]
        assert "public/test" in methods_sent

    asyncio.run(run())


def test_heartbeat_reply_does_not_wait_for_its_own_response():
    """Regression: the heartbeat reply used to go out via request(), which
    waits for a response that only the read loop can deliver - and this code
    *runs on* the read loop. That deadlocked until the 10s request timeout
    fired and tore down a perfectly healthy connection, roughly once a
    minute, forever. Observed live before it was fixed.

    A server that never answers must therefore not stall the handler."""

    async def run():
        client = make_client(request_timeout_sec=5.0)
        client._ws = FakeWebSocket(client, auto_ack_methods=frozenset())  # never replies

        msg = {"jsonrpc": "2.0", "method": "heartbeat", "params": {"type": "test_request"}}
        # Well under request_timeout_sec: if this ever waits for a reply the
        # wait_for below fails instead of silently regressing.
        await asyncio.wait_for(client._handle_message(json.dumps(msg)), timeout=1.0)

        assert [f["method"] for f in client._ws.sent] == ["public/test"]
        assert client._pending == {}  # nothing left waiting on a reply

    asyncio.run(run())


def test_notify_sends_without_registering_a_pending_future():
    async def run():
        client = make_client()
        client._ws = FakeWebSocket(client, auto_ack_methods=frozenset())
        req_id = await client.notify("public/test", {})
        assert client._ws.sent[0]["id"] == req_id
        assert client._pending == {}

    asyncio.run(run())


def test_unmatched_response_to_a_notify_is_ignored():
    """notify() leaves no pending future, so the eventual reply has no owner -
    handling it must be a no-op, not an error."""

    async def run():
        client = make_client()
        client._ws = FakeWebSocket(client, auto_ack_methods=frozenset())
        req_id = await client.notify("public/test", {})
        await client._handle_message(json.dumps({"jsonrpc": "2.0", "id": req_id, "result": "ok"}))

    asyncio.run(run())


def test_plain_heartbeat_does_not_trigger_public_test():
    async def run():
        client = make_client()
        client._ws = FakeWebSocket(client)
        msg = {"jsonrpc": "2.0", "method": "heartbeat", "params": {"type": "heartbeat"}}
        await client._handle_message(json.dumps(msg))
        assert client._ws.sent == []

    asyncio.run(run())


def test_request_without_connection_raises():
    async def run():
        client = make_client()
        with pytest.raises(ConnectionError):
            await client.request("public/test", {})

    asyncio.run(run())


def test_request_round_trips_through_fake_websocket():
    async def run():
        client = make_client()
        client._ws = FakeWebSocket(client)
        result = await client.request("public/set_heartbeat", {"interval": 30})
        assert result == "ok"

    asyncio.run(run())


def test_request_times_out_when_no_response_arrives():
    async def run():
        client = make_client(request_timeout_sec=0.05)
        # FakeWebSocket that never acks anything
        client._ws = FakeWebSocket(client, auto_ack_methods=frozenset())
        with pytest.raises(TimeoutError):
            await client.request("public/test", {})
        assert 1 not in client._pending  # cleaned up after timeout

    asyncio.run(run())


def test_subscribe_batches_channels():
    async def run():
        client = make_client()
        client._ws = FakeWebSocket(client)
        channels = [f"ticker.INSTR{i}.100ms" for i in range(12)]
        await client.subscribe(channels, batch_size=5)
        subscribe_calls = [f for f in client._ws.sent if f["method"] == "public/subscribe"]
        assert len(subscribe_calls) == 3  # 5 + 5 + 2
        assert sorted(client._subscribed_channels) == sorted(channels)

    asyncio.run(run())


def test_fail_pending_sets_exception_on_all_futures():
    async def run():
        client = make_client()
        f1 = asyncio.get_event_loop().create_future()
        f2 = asyncio.get_event_loop().create_future()
        client._pending = {1: f1, 2: f2}
        client._fail_pending(ConnectionError("disconnected"))
        assert client._pending == {}
        with pytest.raises(ConnectionError):
            f1.result()
        with pytest.raises(ConnectionError):
            f2.result()

    asyncio.run(run())


def test_mainnet_vs_testnet_url():
    assert "www.deribit.com" in make_client(testnet=False).url
    assert "test.deribit.com" in make_client(testnet=True).url
