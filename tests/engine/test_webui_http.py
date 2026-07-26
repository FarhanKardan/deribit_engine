"""
HTTP-layer tests: real requests against a real (ephemeral, loopback) server,
covering static serving, the path-traversal guard, and JSON error shapes.
"""

import json
import threading
import urllib.error
import urllib.request

import pytest

from webui.bot_config import BotStore
from webui.logbuffer import BotLogBuffers
from webui.secrets_store import SecretsStore
from webui.server import ControlPanelApp, create_server


class StubSupervisor:
    def __init__(self):
        self.registered = {}

    def register(self, cfg):
        self.registered[cfg.bot_id] = cfg

    def unregister(self, bot_id):
        self.registered.pop(bot_id, None)

    def runtime(self, bot_id):
        return None

    def start_bot(self, bot_id):
        pass

    def stop_bot(self, bot_id):
        pass

    def stop_all(self):
        pass

    def status_payload(self, bot_id):
        return {"status": "STOPPED"}

    def all_status(self):
        return {bid: {"status": "STOPPED"} for bid in self.registered}


@pytest.fixture
def server(tmp_path, monkeypatch):
    monkeypatch.setattr("webui.bot_config.BOT_STATE_ROOT", str(tmp_path / "bots"))
    app = ControlPanelApp(
        BotStore(str(tmp_path / "bots.json")),
        SecretsStore(str(tmp_path / "creds.json")),
        StubSupervisor(),
        BotLogBuffers(),
    )
    httpd = create_server(app, host="127.0.0.1", port=0)  # port 0 = OS picks a free one
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()


def request(url, method="GET", body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, resp.read(), dict(resp.headers)
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(), dict(exc.headers)


# ---- static ------------------------------------------------------------


def test_root_serves_the_app_shell(server):
    status, body, headers = request(server + "/")
    assert status == 200
    assert b"<title>Deribit Engine" in body
    assert "text/html" in headers["Content-Type"]


def test_static_assets_are_served_with_sensible_types(server):
    status, body, headers = request(server + "/styles.css")
    assert status == 200 and b":root" in body
    assert "css" in headers["Content-Type"]

    status, body, headers = request(server + "/app.js")
    assert status == 200 and b"function" in body


def test_missing_static_file_is_404_json(server):
    status, body, _ = request(server + "/nope.png")
    assert status == 404
    assert json.loads(body)["error"]


@pytest.mark.parametrize(
    "path",
    [
        "/../state/credentials.json",
        "/../../etc/passwd",
        "/..%2f..%2fstate%2fcredentials.json",
        "/subdir/../../state/credentials.json",
    ],
)
def test_path_traversal_cannot_escape_the_static_directory(server, path):
    """Without the containment check a crafted path would serve arbitrary
    files - the credential store very much included."""
    status, body, _ = request(server + path)
    assert status in (400, 403, 404), f"{path} unexpectedly returned {status}"
    assert b"api_secret" not in body


# ---- API ---------------------------------------------------------------


def test_meta_endpoint_over_http(server):
    status, body, headers = request(server + "/api/meta")
    assert status == 200
    payload = json.loads(body)
    assert "short_put" in payload["strategies"]
    assert headers["Cache-Control"] == "no-store"


def test_full_bot_lifecycle_over_http(server):
    status, body, _ = request(server + "/api/bots", "POST", {"name": "HTTP bot"})
    assert status == 200
    bot_id = json.loads(body)["bot_id"]

    status, body, _ = request(f"{server}/api/bots/{bot_id}", "PUT", {"max_positions": 8})
    assert status == 200 and json.loads(body)["max_positions"] == 8

    status, body, _ = request(f"{server}/api/bots/{bot_id}/start", "POST", {})
    assert status == 200

    status, _, _ = request(f"{server}/api/bots/{bot_id}", "DELETE")
    assert status == 200

    status, _, _ = request(f"{server}/api/bots/{bot_id}")
    assert status == 404


def test_unknown_api_route_is_404(server):
    status, body, _ = request(server + "/api/does-not-exist")
    assert status == 404
    assert json.loads(body)["error"] == "Not found"


def test_non_get_on_static_path_is_405(server):
    status, body, _ = request(server + "/", "POST", {})
    assert status == 405


def test_malformed_json_body_does_not_500(server):
    """A bad body should be a client error, not a stack trace."""
    req = urllib.request.Request(
        server + "/api/bots", data=b"{not json", method="POST",
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            status = resp.status
    except urllib.error.HTTPError as exc:
        status = exc.code
    assert status < 500


def test_credentials_are_never_returned_over_http(server):
    status, _, _ = request(
        server + "/api/credentials", "POST",
        {"profile": "default", "api_key": "PUBKEY", "api_secret": "TOPSECRET", "testnet": True},
    )
    assert status == 200

    status, body, _ = request(server + "/api/credentials")
    assert status == 200
    assert b"TOPSECRET" not in body
    assert b"PUBKEY" not in body
