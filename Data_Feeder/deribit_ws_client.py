"""
Low-level async JSON-RPC 2.0 client for the Deribit v2 websocket API.

Implements the connection best-practices from Deribit's current API docs
(https://docs.deribit.com/ -> "Websocket / General" and "Heartbeats"):

  * A single persistent connection, JSON-RPC requests correlated by `id`.
  * `public/set_heartbeat` right after connecting, and answering the
    server's `test_request` heartbeats with `public/test` within the
    heartbeat window - Deribit closes connections that stop responding.
  * Automatic reconnect with exponential backoff + full re-subscription,
    since Deribit does not persist subscriptions across a dropped socket.
  * Subscriptions batched into as few `public/subscribe` calls as possible
    (Deribit accepts a list of channels per call).
"""

from __future__ import annotations

import asyncio
import itertools
import json
import random
import time
from typing import Any, Awaitable, Callable, Dict, Iterable, List, Optional

import websockets
from websockets.exceptions import ConnectionClosed

from logger import get_logger

MAINNET_WS_URL = "wss://www.deribit.com/ws/api/v2"
TESTNET_WS_URL = "wss://test.deribit.com/ws/api/v2"

NotificationHandler = Callable[[str, Dict[str, Any]], Awaitable[None]]


class DeribitWebSocketClient:
    """Reconnecting JSON-RPC client for Deribit's public websocket API."""

    def __init__(
        self,
        *,
        testnet: bool = False,
        heartbeat_interval_sec: int = 30,
        min_backoff_sec: float = 1.0,
        max_backoff_sec: float = 30.0,
        request_timeout_sec: float = 10.0,
        ping_interval_sec: float = 20.0,
        ping_timeout_sec: float = 20.0,
        stall_timeout_sec: float = 60.0,
    ):
        self.url = TESTNET_WS_URL if testnet else MAINNET_WS_URL
        self.heartbeat_interval_sec = heartbeat_interval_sec
        self.min_backoff_sec = min_backoff_sec
        self.max_backoff_sec = max_backoff_sec
        self.request_timeout_sec = request_timeout_sec

        # Protocol-level keepalive. This was previously disabled
        # (ping_interval=None), which left one failure mode with no exit: if
        # the TCP connection half-opens - laptop suspend, a wifi/NAT change,
        # a silent middlebox timeout - the peer never sends a FIN, so
        # `async for raw in ws` simply blocks forever. No exception, no
        # reconnect, and the engine sits pricing a frozen book indefinitely.
        # Verified that Deribit answers RFC 6455 pings, so the library's
        # ping/pong now detects that within ping_interval + ping_timeout.
        self.ping_interval_sec = ping_interval_sec
        self.ping_timeout_sec = ping_timeout_sec

        # Belt and braces on top of ping/pong: with subscriptions live,
        # traffic is continuous and Deribit's own heartbeat arrives every
        # `heartbeat_interval_sec` regardless. Total silence for longer than
        # this means the session is dead in some way the ping never caught,
        # so tear it down and let the reconnect loop rebuild it.
        self.stall_timeout_sec = stall_timeout_sec

        self.logger = get_logger("DeribitWebSocketClient")

        self._ws: Optional[websockets.WebSocketClientProtocol] = None
        self._id_counter = itertools.count(1)
        self._pending: Dict[int, asyncio.Future] = {}
        self._subscribed_channels: List[str] = []
        self._notification_handler: Optional[NotificationHandler] = None
        self._on_reconnect: Optional[Callable[[], Awaitable[None]]] = None

        self._run_task: Optional[asyncio.Task] = None
        self._stopping = False
        self._last_message_at: float = 0.0
        self.connected_event = asyncio.Event()
        self.reconnects = 0

    def set_notification_handler(self, handler: NotificationHandler) -> None:
        """handler(channel: str, data: dict) is awaited for every subscription push."""
        self._notification_handler = handler

    def set_on_reconnect(self, callback: Callable[[], Awaitable[None]]) -> None:
        """callback() is awaited after a fresh connection + heartbeat setup, so the
        caller can re-subscribe to whatever channels it needs (subscriptions do not
        survive a reconnect)."""
        self._on_reconnect = callback

    async def start(self) -> None:
        if self._run_task is not None:
            return
        self._stopping = False
        self._run_task = asyncio.create_task(self._run_forever())

    async def stop(self) -> None:
        self._stopping = True
        if self._ws is not None:
            await self._ws.close()
        if self._run_task is not None:
            self._run_task.cancel()
            try:
                await self._run_task
            except (asyncio.CancelledError, Exception):
                pass
            self._run_task = None

    async def _run_forever(self) -> None:
        backoff = self.min_backoff_sec
        while not self._stopping:
            try:
                await self._connect_and_serve()
                backoff = self.min_backoff_sec
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.logger.error(f"Websocket session ended with error: {exc}")
            finally:
                self.connected_event.clear()

            if self._stopping:
                break

            self.reconnects += 1
            # Jitter stops several bots (the control panel runs one engine
            # each) from having their backoffs line up and reconnecting in
            # lockstep after a shared outage.
            delay = backoff * (0.75 + random.random() * 0.5)
            self.logger.warning(f"Reconnecting in {delay:.1f}s (attempt {self.reconnects})...")
            await asyncio.sleep(delay)
            backoff = min(backoff * 2, self.max_backoff_sec)

    async def _connect_and_serve(self) -> None:
        self.logger.info(f"Connecting to {self.url}")
        async with websockets.connect(
            self.url,
            ping_interval=self.ping_interval_sec,
            ping_timeout=self.ping_timeout_sec,
        ) as ws:
            self._ws = ws
            self._pending.clear()
            self._last_message_at = time.monotonic()
            # Deribit does not carry subscriptions across a dropped socket, so
            # the local record has to reset with it. Leaving it populated
            # would make subscribe()'s dedup skip everything and the client
            # would reconnect to total silence.
            self._subscribed_channels = []

            reader_task = asyncio.create_task(self._read_loop(ws))
            watchdog_task = asyncio.create_task(self._stall_watchdog(ws))
            try:
                await self._set_heartbeat()
                self.connected_event.set()

                if self._on_reconnect is not None:
                    await self._on_reconnect()

                await reader_task
            except ConnectionClosed as exc:
                self.logger.warning(f"Websocket connection closed: {exc}")
            finally:
                watchdog_task.cancel()
                reader_task.cancel()
                self._ws = None
                self._fail_pending(ConnectionError("Websocket disconnected"))

    async def _read_loop(self, ws) -> None:
        async for raw in ws:
            await self._handle_message(raw)

    async def _stall_watchdog(self, ws) -> None:
        """Close a session that has gone silent, so _run_forever rebuilds it."""
        check_interval = max(self.stall_timeout_sec / 4, 1.0)
        while True:
            await asyncio.sleep(check_interval)
            idle = time.monotonic() - self._last_message_at
            if idle > self.stall_timeout_sec:
                self.logger.error(
                    f"No websocket traffic for {idle:.0f}s (limit {self.stall_timeout_sec:.0f}s) - "
                    f"forcing a reconnect"
                )
                await ws.close()
                return

    def _fail_pending(self, exc: Exception) -> None:
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(exc)
        self._pending.clear()

    async def _set_heartbeat(self) -> None:
        await self.request("public/set_heartbeat", {"interval": self.heartbeat_interval_sec})

    async def _handle_message(self, raw: str) -> None:
        # Any frame at all counts as liveness for the stall watchdog.
        self._last_message_at = time.monotonic()
        try:
            msg = json.loads(raw)
        except json.JSONDecodeError:
            self.logger.error(f"Received non-JSON message: {raw[:200]}")
            return

        if "id" in msg and ("result" in msg or "error" in msg):
            fut = self._pending.pop(msg["id"], None)
            if fut is not None and not fut.done():
                if "error" in msg:
                    fut.set_exception(RuntimeError(f"Deribit RPC error: {msg['error']}"))
                else:
                    fut.set_result(msg["result"])
            return

        method = msg.get("method")
        params = msg.get("params", {}) or {}

        if method == "heartbeat":
            if params.get("type") == "test_request":
                # Fire-and-forget, NOT request(). This runs on the read loop,
                # and request() waits for a reply that only the read loop can
                # deliver - so awaiting here deadlocks against ourselves until
                # the request times out and tears down a perfectly healthy
                # connection. Deribit only needs to receive public/test; the
                # ack carries no information we act on.
                await self.notify("public/test", {})
            return

        if method == "subscription":
            channel = params.get("channel")
            data = params.get("data")
            if channel and data is not None and self._notification_handler is not None:
                await self._notification_handler(channel, data)
            return

    async def notify(self, method: str, params: Optional[Dict[str, Any]] = None) -> int:
        """Send a JSON-RPC call without waiting for its response.

        Deribit still replies, and _handle_message will simply find no pending
        future for that id and drop it. Use this for anything sent *from* the
        read loop - see the heartbeat handler above."""
        if self._ws is None:
            raise ConnectionError("Websocket is not connected")
        req_id = next(self._id_counter)
        await self._ws.send(
            json.dumps({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params or {}})
        )
        return req_id

    async def request(self, method: str, params: Optional[Dict[str, Any]] = None) -> Any:
        if self._ws is None:
            raise ConnectionError("Websocket is not connected")

        req_id = next(self._id_counter)
        payload = {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": method,
            "params": params or {},
        }

        fut: asyncio.Future = asyncio.get_event_loop().create_future()
        self._pending[req_id] = fut

        await self._ws.send(json.dumps(payload))

        try:
            return await asyncio.wait_for(fut, timeout=self.request_timeout_sec)
        except asyncio.TimeoutError:
            self._pending.pop(req_id, None)
            raise TimeoutError(f"Timed out waiting for response to {method} (id={req_id})") from None

    async def subscribe(self, channels: Iterable[str], batch_size: int = 100) -> None:
        """Subscribe to public channels, batching to keep individual RPC payloads small."""
        channels = [c for c in channels if c not in set(self._subscribed_channels)]
        if not channels:
            return
        for i in range(0, len(channels), batch_size):
            batch = channels[i : i + batch_size]
            await self.request("public/subscribe", {"channels": batch})
            self._subscribed_channels.extend(batch)
            self.logger.info(
                f"Subscribed to {len(batch)} channels ({i + len(batch)}/{len(channels)})"
            )

    async def unsubscribe(self, channels: Iterable[str], batch_size: int = 100) -> None:
        """Drop channels we no longer care about - spot has moved far enough
        that these strikes are outside the window, or the expiry has rolled."""
        subscribed = set(self._subscribed_channels)
        channels = [c for c in channels if c in subscribed]
        if not channels:
            return
        for i in range(0, len(channels), batch_size):
            batch = channels[i : i + batch_size]
            await self.request("public/unsubscribe", {"channels": batch})
        remaining = [c for c in self._subscribed_channels if c not in set(channels)]
        self._subscribed_channels = remaining
        self.logger.info(f"Unsubscribed from {len(channels)} channel(s)")

    @property
    def subscribed_channels(self) -> List[str]:
        return list(self._subscribed_channels)

    async def wait_connected(self, timeout: Optional[float] = None) -> None:
        await asyncio.wait_for(self.connected_event.wait(), timeout=timeout)
