"""
The control panel's HTTP layer.

Deliberately stdlib-only (`http.server`). This is a single-user panel bound to
loopback, and a zero-dependency server means no framework version to keep in
step with the engine, nothing extra to install, and one less thing to break a
year from now. It is emphatically *not* a public web server - see the bind
warning in run_webui.py.

Routing is a small explicit table rather than decorators, so the whole API
surface is readable in one screen and adding an endpoint is one entry.
"""

from __future__ import annotations

import json
import mimetypes
import os
import re
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, Optional, Tuple

from engine.risk import RiskState
from engine.types import StrategyType
from logger import get_logger
from webui.bot_config import FIELD_SPECS, BotConfig, BotStore
from webui.logbuffer import BotLogBuffers
from webui.secrets_store import SecretsStore
from webui.supervisor import BotSupervisor

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")


class ApiError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status
        self.message = message


class ControlPanelApp:
    """Holds the state the handlers act on and implements each endpoint."""

    def __init__(self, bots: BotStore, secrets: SecretsStore, supervisor: BotSupervisor, buffers: BotLogBuffers):
        self.bots = bots
        self.secrets = secrets
        self.supervisor = supervisor
        self.buffers = buffers
        self.logger = get_logger("webui.server")

        for bot in self.bots.list():
            self.supervisor.register(bot)

        self.routes: list[Tuple[str, re.Pattern, Callable]] = [
            ("GET", re.compile(r"^/api/meta$"), self.get_meta),
            ("GET", re.compile(r"^/api/bots$"), self.list_bots),
            ("POST", re.compile(r"^/api/bots$"), self.create_bot),
            ("GET", re.compile(r"^/api/bots/([\w-]+)$"), self.get_bot),
            ("PUT", re.compile(r"^/api/bots/([\w-]+)$"), self.update_bot),
            ("DELETE", re.compile(r"^/api/bots/([\w-]+)$"), self.delete_bot),
            ("POST", re.compile(r"^/api/bots/([\w-]+)/start$"), self.start_bot),
            ("POST", re.compile(r"^/api/bots/([\w-]+)/stop$"), self.stop_bot),
            ("POST", re.compile(r"^/api/bots/([\w-]+)/reset-halt$"), self.reset_halt),
            ("GET", re.compile(r"^/api/bots/([\w-]+)/logs$"), self.get_logs),
            ("GET", re.compile(r"^/api/status$"), self.get_status),
            ("GET", re.compile(r"^/api/credentials$"), self.list_credentials),
            ("POST", re.compile(r"^/api/credentials$"), self.set_credentials),
            ("DELETE", re.compile(r"^/api/credentials/([\w.-]+)$"), self.delete_credentials),
            ("POST", re.compile(r"^/api/stop-all$"), self.stop_all),
        ]

    # ---- meta -----------------------------------------------------------

    def get_meta(self, _body, _query) -> Dict[str, Any]:
        return {
            "strategies": sorted(t.value.lower() for t in StrategyType),
            "field_specs": FIELD_SPECS,
            "defaults": BotConfig(bot_id="", name="").to_dict(),
        }

    # ---- bots -----------------------------------------------------------

    def list_bots(self, _body, _query) -> Dict[str, Any]:
        statuses = self.supervisor.all_status()
        return {
            "bots": [
                {**bot.to_dict(), "runtime": statuses.get(bot.bot_id, {"status": "STOPPED"})}
                for bot in self.bots.list()
            ]
        }

    def _require_bot(self, bot_id: str) -> BotConfig:
        bot = self.bots.get(bot_id)
        if bot is None:
            raise ApiError(f"No bot '{bot_id}'", 404)
        return bot

    def get_bot(self, _body, _query, bot_id: str) -> Dict[str, Any]:
        bot = self._require_bot(bot_id)
        return {**bot.to_dict(), "runtime": self.supervisor.status_payload(bot_id)}

    def create_bot(self, body: Dict, _query) -> Dict[str, Any]:
        payload = dict(body or {})
        payload["bot_id"] = payload.get("bot_id") or f"bot-{uuid.uuid4().hex[:8]}"
        payload.setdefault("name", "New bot")
        bot = BotConfig.from_dict(payload)
        self._validate(bot)
        self.bots.save(bot)
        self.supervisor.register(bot)
        return {**bot.to_dict(), "runtime": self.supervisor.status_payload(bot.bot_id)}

    def update_bot(self, body: Dict, _query, bot_id: str) -> Dict[str, Any]:
        existing = self._require_bot(bot_id)
        merged = {**existing.to_dict(), **(body or {}), "bot_id": bot_id}
        bot = BotConfig.from_dict(merged)
        self._validate(bot)
        try:
            self.supervisor.register(bot)
        except ValueError as exc:
            raise ApiError(str(exc), 409) from exc
        self.bots.save(bot)
        return {**bot.to_dict(), "runtime": self.supervisor.status_payload(bot_id)}

    def _validate(self, bot: BotConfig) -> None:
        try:
            bot.strategy_types()
        except ValueError as exc:
            raise ApiError(str(exc)) from exc
        if bot.execution_mode not in ("PAPER", "LIVE"):
            raise ApiError("execution_mode must be PAPER or LIVE")
        if bot.execution_mode == "LIVE" and self.secrets.get(bot.credential_profile) is None:
            raise ApiError(
                f"LIVE mode requires credentials. No '{bot.credential_profile}' profile is configured."
            )
        if bot.max_position_margin is not None and bot.max_position_margin <= 0:
            raise ApiError("Per-trade margin must be greater than zero")

    def delete_bot(self, _body, _query, bot_id: str) -> Dict[str, Any]:
        self._require_bot(bot_id)
        try:
            self.supervisor.unregister(bot_id)
        except ValueError as exc:
            raise ApiError(str(exc), 409) from exc
        self.bots.delete(bot_id)
        return {"deleted": bot_id}

    def start_bot(self, body: Dict, _query, bot_id: str) -> Dict[str, Any]:
        bot = self._require_bot(bot_id)
        # Live trading keeps the same two-step friction the CLI has: the
        # engine's own confirm_live guard plus a distinct, explicit
        # acknowledgement from whoever pressed the button.
        if bot.execution_mode == "LIVE" and not (body or {}).get("confirm_live"):
            raise ApiError("Starting a LIVE bot requires an explicit confirmation", 428)
        try:
            self.supervisor.start_bot(bot_id)
        except Exception as exc:
            raise ApiError(str(exc), 500) from exc
        return {"bot_id": bot_id, "runtime": self.supervisor.status_payload(bot_id)}

    def stop_bot(self, _body, _query, bot_id: str) -> Dict[str, Any]:
        self._require_bot(bot_id)
        self.supervisor.stop_bot(bot_id)
        return {"bot_id": bot_id, "runtime": self.supervisor.status_payload(bot_id)}

    def stop_all(self, _body, _query) -> Dict[str, Any]:
        self.supervisor.stop_all()
        return {"stopped": True}

    def reset_halt(self, _body, _query, bot_id: str) -> Dict[str, Any]:
        bot = self._require_bot(bot_id)
        runtime = self.supervisor.runtime(bot_id)
        if runtime and runtime.engine is not None:
            cleared = runtime.engine.risk.state.clear_halt()
        else:
            cleared = RiskState(bot.risk_state_path).clear_halt()
        return {"cleared": cleared}

    def get_logs(self, _body, query, bot_id: str) -> Dict[str, Any]:
        after = int((query.get("after") or ["0"])[0])
        limit = min(int((query.get("limit") or ["500"])[0]), 2000)
        return {"entries": self.buffers.tail(bot_id, after_seq=after, limit=limit)}

    def get_status(self, _body, _query) -> Dict[str, Any]:
        return {"bots": self.supervisor.all_status()}

    # ---- credentials ----------------------------------------------------

    def list_credentials(self, _body, _query) -> Dict[str, Any]:
        return {"profiles": self.secrets.profiles()}

    def set_credentials(self, body: Dict, _query) -> Dict[str, Any]:
        body = body or {}
        profile = (body.get("profile") or "default").strip()
        try:
            self.secrets.set_credentials(
                profile, body.get("api_key", ""), body.get("api_secret", ""), bool(body.get("testnet", True))
            )
        except ValueError as exc:
            raise ApiError(str(exc)) from exc
        # Returns only the masked description - never the values just stored.
        return {"profile": profile, **self.secrets.describe(profile)}

    def delete_credentials(self, _body, _query, profile: str) -> Dict[str, Any]:
        return {"deleted": self.secrets.delete(profile)}

    # ---- dispatch -------------------------------------------------------

    def dispatch(self, method: str, path: str, body: Optional[Dict], query: Dict) -> Tuple[int, Any]:
        for route_method, pattern, handler in self.routes:
            match = pattern.match(path)
            if match and route_method == method:
                try:
                    return 200, handler(body, query, *match.groups())
                except ApiError as exc:
                    return exc.status, {"error": exc.message}
                except Exception as exc:
                    self.logger.exception(f"Unhandled error on {method} {path}")
                    return 500, {"error": str(exc)}
        return 404, {"error": "Not found"}


class ControlPanelHandler(BaseHTTPRequestHandler):
    app: ControlPanelApp = None  # injected by create_server
    server_version = "DeribitControlPanel/1.0"

    def log_message(self, fmt, *args):  # keep stdout for engine logs
        pass

    # ---- helpers --------------------------------------------------------

    def _send_json(self, status: int, payload: Any) -> None:
        data = json.dumps(payload, default=str).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _read_body(self) -> Optional[Dict]:
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return None
        try:
            return json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            return None

    def _split(self) -> Tuple[str, Dict]:
        from urllib.parse import parse_qs, urlparse

        parsed = urlparse(self.path)
        return parsed.path, parse_qs(parsed.query)

    def _serve_static(self, path: str) -> None:
        rel = "index.html" if path in ("/", "") else path.lstrip("/")
        full = os.path.normpath(os.path.join(STATIC_DIR, rel))
        # Containment check: without it, a crafted path could walk out of the
        # static directory and serve arbitrary files - including the
        # credential store.
        if not full.startswith(os.path.realpath(STATIC_DIR)) and not full.startswith(STATIC_DIR):
            self._send_json(403, {"error": "Forbidden"})
            return
        if not os.path.isfile(full):
            self._send_json(404, {"error": "Not found"})
            return
        content_type = mimetypes.guess_type(full)[0] or "application/octet-stream"
        with open(full, "rb") as f:
            data = f.read()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(data)

    def _handle(self, method: str) -> None:
        path, query = self._split()
        if not path.startswith("/api/"):
            if method == "GET":
                self._serve_static(path)
            else:
                self._send_json(405, {"error": "Method not allowed"})
            return
        status, payload = self.app.dispatch(method, path, self._read_body(), query)
        self._send_json(status, payload)

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")

    def do_PUT(self):
        self._handle("PUT")

    def do_DELETE(self):
        self._handle("DELETE")


def create_server(app: ControlPanelApp, host: str = "127.0.0.1", port: int = 8787) -> ThreadingHTTPServer:
    handler = type("BoundHandler", (ControlPanelHandler,), {"app": app})
    return ThreadingHTTPServer((host, port), handler)
