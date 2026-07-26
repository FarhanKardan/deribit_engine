"""
Per-bot log capture.

Python's logging is process-global and the engine's modules use fixed logger
names (`trading_engine`, `risk_manager`, ...), so several bots running in one
process all write through the same loggers. Splitting their output by logger
name is therefore impossible.

Instead each bot's work runs with a `current_bot_id` context variable set.
asyncio copies the active context when a task is created, so everything a
bot's task awaits inherits its id, and a single handler can route each record
to the right ring buffer.

Known gap: `loop.run_in_executor` does not propagate contextvars, so records
emitted from the strategy-scan thread land in the shared bucket rather than
the bot's. Scanning is near-silent in practice, and the alternative (threading
an explicit logger through every call site) would be far more invasive than
the problem justifies.
"""

from __future__ import annotations

import logging
import threading
from collections import deque
from contextvars import ContextVar
from datetime import datetime, timezone
from typing import Deque, Dict, List, Optional

current_bot_id: ContextVar[Optional[str]] = ContextVar("current_bot_id", default=None)

SHARED_BUCKET = "_shared"
DEFAULT_CAPACITY = 2000


class LogRecordEntry(dict):
    """Plain dict so it serialises straight to JSON for the API."""


class BotLogBuffers:
    """Bounded in-memory log ring buffers, one per bot.

    Deliberately memory-only and bounded: this is a live tail for the UI, not
    an audit trail. The durable record stays where it already was, in
    logs/*.log on disk.
    """

    def __init__(self, capacity: int = DEFAULT_CAPACITY):
        self.capacity = capacity
        self._lock = threading.Lock()
        self._buffers: Dict[str, Deque[LogRecordEntry]] = {}
        self._sequence = 0

    def _buffer_for(self, bot_id: str) -> Deque[LogRecordEntry]:
        buf = self._buffers.get(bot_id)
        if buf is None:
            buf = deque(maxlen=self.capacity)
            self._buffers[bot_id] = buf
        return buf

    def append(self, bot_id: str, level: str, logger_name: str, message: str) -> None:
        with self._lock:
            self._sequence += 1
            self._buffer_for(bot_id).append(
                LogRecordEntry(
                    seq=self._sequence,
                    ts=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    level=level,
                    logger=logger_name,
                    message=message,
                )
            )

    def tail(self, bot_id: str, *, after_seq: int = 0, limit: int = 500) -> List[LogRecordEntry]:
        """Records newer than `after_seq`, so the UI can poll incrementally
        instead of re-fetching the whole buffer every second."""
        with self._lock:
            buf = self._buffers.get(bot_id)
            if not buf:
                return []
            out = [entry for entry in buf if entry["seq"] > after_seq]
            return out[-limit:]

    def clear(self, bot_id: str) -> None:
        with self._lock:
            self._buffers.pop(bot_id, None)


class ContextRoutingHandler(logging.Handler):
    """Routes each record to the buffer of whichever bot emitted it."""

    def __init__(self, buffers: BotLogBuffers, level: int = logging.INFO):
        super().__init__(level=level)
        self.buffers = buffers

    def emit(self, record: logging.LogRecord) -> None:
        try:
            bot_id = current_bot_id.get() or SHARED_BUCKET
            self.buffers.append(bot_id, record.levelname, record.name, record.getMessage())
        except Exception:  # logging must never take the process down
            self.handleError(record)


def install(buffers: BotLogBuffers, level: int = logging.INFO) -> ContextRoutingHandler:
    """Attach the routing handler to the root logger, replacing any previous
    one so repeated calls (module reload, test setup) do not stack up
    duplicate handlers."""
    root = logging.getLogger()
    for existing in list(root.handlers):
        if isinstance(existing, ContextRoutingHandler):
            root.removeHandler(existing)

    handler = ContextRoutingHandler(buffers, level=level)
    root.addHandler(handler)
    if root.level > level:
        root.setLevel(level)
    return handler
