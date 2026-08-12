"""
Control-panel tests: config translation, credential handling, log routing and
the API surface - all without binding a socket or starting an engine.
"""

import json
import os

import pytest

from webui.bot_config import BotConfig, BotStore
from webui.logbuffer import BotLogBuffers, ContextRoutingHandler, current_bot_id
from webui.secrets_store import SecretsStore, mask
from webui.server import ApiError, ControlPanelApp


# ---- bot config -------------------------------------------------------


def test_bot_config_maps_to_engine_and_risk(tmp_path, monkeypatch):
    monkeypatch.setattr("webui.bot_config.BOT_STATE_ROOT", str(tmp_path / "bots"))
    bot = BotConfig(bot_id="b1", name="Test", market="ETH", max_positions=7, max_delta=3.0)

    engine_config = bot.to_engine_config()
    limits = bot.to_risk_limits()

    assert engine_config.currency == "ETH"
    assert engine_config.scan_config.market.settlement.value == "INVERSE"
    assert limits.max_concurrent_positions == 7
    assert limits.max_portfolio_delta == 3.0


def test_a_usdc_bot_gets_the_linear_settlement_regime(tmp_path, monkeypatch):
    """The market field picks the payoff maths, not just a label - a linear
    bot priced with inverse formulas would misvalue every position it holds."""
    monkeypatch.setattr("webui.bot_config.BOT_STATE_ROOT", str(tmp_path / "bots"))
    cfg = BotConfig(bot_id="b1", name="Test", market="BTC_USDC").to_engine_config()
    assert cfg.scan_config.market.settlement.value == "LINEAR"
    assert cfg.scan_config.market.settlement_currency == "USDC"


def test_a_usdt_market_is_refused_with_the_reason(tmp_path, monkeypatch):
    """Deribit lists no USDT options. Failing loudly beats silently trading
    the USDC book the user did not select."""
    monkeypatch.setattr("webui.bot_config.BOT_STATE_ROOT", str(tmp_path / "bots"))
    with pytest.raises(ValueError, match="USDC"):
        BotConfig(bot_id="b1", name="Test", market="BTC_USDT").to_engine_config()


def test_each_bot_gets_its_own_state_files(tmp_path, monkeypatch):
    """Two bots sharing one positions.json would overwrite each other's book
    on every save, destroying position tracking for both."""
    monkeypatch.setattr("webui.bot_config.BOT_STATE_ROOT", str(tmp_path / "bots"))
    a = BotConfig(bot_id="a", name="A").to_engine_config()
    b = BotConfig(bot_id="b", name="B").to_engine_config()

    assert a.state_path != b.state_path
    assert a.risk_state_path != b.risk_state_path


def test_engine_config_disables_signal_handlers(tmp_path, monkeypatch):
    """Several engines in one process must not each claim SIGINT."""
    monkeypatch.setattr("webui.bot_config.BOT_STATE_ROOT", str(tmp_path / "bots"))
    assert BotConfig(bot_id="b", name="B").to_engine_config().install_signal_handlers is False


def test_live_mode_sets_confirm_live(tmp_path, monkeypatch):
    monkeypatch.setattr("webui.bot_config.BOT_STATE_ROOT", str(tmp_path / "bots"))
    paper = BotConfig(bot_id="p", name="P", execution_mode="PAPER").to_engine_config()
    live = BotConfig(bot_id="l", name="L", execution_mode="LIVE").to_engine_config()
    assert paper.confirm_live is False
    assert live.confirm_live is True


def test_unknown_strategy_is_rejected():
    with pytest.raises(ValueError, match="Unknown strategy"):
        BotConfig(bot_id="b", name="B", strategies=["not_a_strategy"]).strategy_types()


def test_empty_strategy_list_is_rejected():
    with pytest.raises(ValueError, match="at least one strategy"):
        BotConfig(bot_id="b", name="B", strategies=[]).strategy_types()


def test_from_dict_ignores_unknown_keys_so_old_saves_still_load():
    bot = BotConfig.from_dict({"bot_id": "b", "name": "B", "a_field_from_the_future": 1})
    assert bot.bot_id == "b"


def test_bot_store_round_trips(tmp_path):
    path = str(tmp_path / "bots.json")
    store = BotStore(path)
    store.save(BotConfig(bot_id="b1", name="First", max_positions=9))

    assert BotStore(path).get("b1").max_positions == 9


def test_bot_store_delete(tmp_path):
    store = BotStore(str(tmp_path / "bots.json"))
    store.save(BotConfig(bot_id="b1", name="First"))
    assert store.delete("b1") is True
    assert store.delete("b1") is False


# ---- secrets ----------------------------------------------------------


def test_mask_hides_the_middle():
    assert mask("abcdefgh") == "ab****gh"
    assert mask("abc") == "***"
    assert mask("") == ""


def test_describe_never_returns_the_secret(tmp_path):
    """The single most important property of this module: there is no path
    from the credential store back to a browser."""
    store = SecretsStore(str(tmp_path / "creds.json"))
    store.set_credentials("default", "PUBLICKEY123", "SUPERSECRET456", testnet=True)

    described = json.dumps(store.describe("default"))
    assert "SUPERSECRET456" not in described
    assert "PUBLICKEY123" not in described
    assert store.describe("default")["configured"] is True


def test_credentials_file_is_owner_only(tmp_path):
    path = tmp_path / "creds.json"
    SecretsStore(str(path)).set_credentials("default", "k", "s", testnet=True)
    assert oct(os.stat(path).st_mode)[-3:] == "600"


def test_get_returns_full_credentials_for_server_side_use(tmp_path):
    store = SecretsStore(str(tmp_path / "creds.json"))
    store.set_credentials("default", "key", "secret", testnet=False)
    creds = store.get("default")
    assert creds.api_secret == "secret"
    assert creds.testnet is False


def test_missing_profile_describes_as_unconfigured(tmp_path):
    store = SecretsStore(str(tmp_path / "creds.json"))
    assert store.describe("nope") == {"configured": False, "api_key_hint": None, "testnet": None}


def test_empty_credentials_rejected(tmp_path):
    store = SecretsStore(str(tmp_path / "creds.json"))
    with pytest.raises(ValueError):
        store.set_credentials("default", "", "secret", testnet=True)


# ---- log routing ------------------------------------------------------


def test_logs_route_to_the_emitting_bot():
    buffers = BotLogBuffers()
    handler = ContextRoutingHandler(buffers)

    import logging

    def emit(bot_id, message):
        token = current_bot_id.set(bot_id)
        try:
            handler.emit(logging.LogRecord("engine", logging.INFO, "", 0, message, None, None))
        finally:
            current_bot_id.reset(token)

    emit("bot-a", "from a")
    emit("bot-b", "from b")

    assert [e["message"] for e in buffers.tail("bot-a")] == ["from a"]
    assert [e["message"] for e in buffers.tail("bot-b")] == ["from b"]


def test_tail_is_incremental():
    buffers = BotLogBuffers()
    buffers.append("b", "INFO", "x", "first")
    buffers.append("b", "INFO", "x", "second")

    first_seq = buffers.tail("b")[0]["seq"]
    assert [e["message"] for e in buffers.tail("b", after_seq=first_seq)] == ["second"]


def test_buffer_is_bounded():
    buffers = BotLogBuffers(capacity=5)
    for i in range(20):
        buffers.append("b", "INFO", "x", f"line {i}")
    entries = buffers.tail("b")
    assert len(entries) == 5
    assert entries[-1]["message"] == "line 19"


def test_unknown_bot_tail_is_empty():
    assert BotLogBuffers().tail("nobody") == []


# ---- API --------------------------------------------------------------


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setattr("webui.bot_config.BOT_STATE_ROOT", str(tmp_path / "bots"))
    buffers = BotLogBuffers()
    secrets = SecretsStore(str(tmp_path / "creds.json"))

    class StubSupervisor:
        """Stands in for the real supervisor so the API can be exercised
        without spawning engines or opening sockets."""

        def __init__(self):
            self.registered = {}
            self.started = []
            self.stopped = []

        def register(self, cfg):
            self.registered[cfg.bot_id] = cfg

        def unregister(self, bot_id):
            self.registered.pop(bot_id, None)

        def runtime(self, bot_id):
            return None

        def start_bot(self, bot_id):
            self.started.append(bot_id)

        def stop_bot(self, bot_id):
            self.stopped.append(bot_id)

        def stop_all(self):
            self.stopped.append("*")

        def status_payload(self, bot_id):
            return {"status": "STOPPED"}

        def all_status(self):
            return {bid: {"status": "STOPPED"} for bid in self.registered}

    return ControlPanelApp(BotStore(str(tmp_path / "bots.json")), secrets, StubSupervisor(), buffers)


def test_meta_lists_strategies_and_field_specs(app):
    status, payload = app.dispatch("GET", "/api/meta", None, {})
    assert status == 200
    assert "short_put" in payload["strategies"]
    assert any(spec["key"] == "max_delta" for spec in payload["field_specs"])


def test_create_and_list_bots(app):
    status, created = app.dispatch("POST", "/api/bots", {"name": "Alpha"}, {})
    assert status == 200

    status, listing = app.dispatch("GET", "/api/bots", None, {})
    assert [b["name"] for b in listing["bots"]] == ["Alpha"]
    assert created["bot_id"].startswith("bot-")


def test_update_bot_merges_fields(app):
    _, created = app.dispatch("POST", "/api/bots", {"name": "Alpha"}, {})
    bot_id = created["bot_id"]

    status, updated = app.dispatch("PUT", f"/api/bots/{bot_id}", {"max_positions": 11}, {})
    assert status == 200
    assert updated["max_positions"] == 11
    assert updated["name"] == "Alpha"  # untouched fields survive


def test_unknown_bot_is_404(app):
    status, payload = app.dispatch("GET", "/api/bots/nope", None, {})
    assert status == 404
    assert "error" in payload


def test_invalid_strategy_is_rejected(app):
    status, payload = app.dispatch("POST", "/api/bots", {"name": "X", "strategies": ["bogus"]}, {})
    assert status == 400
    assert "Unknown strategy" in payload["error"]


def test_live_mode_without_credentials_is_rejected(app):
    status, payload = app.dispatch("POST", "/api/bots", {"name": "X", "execution_mode": "LIVE"}, {})
    assert status == 400
    assert "credentials" in payload["error"].lower()


def test_starting_a_live_bot_requires_confirmation(app):
    app.secrets.set_credentials("default", "k", "s", testnet=True)
    _, created = app.dispatch("POST", "/api/bots", {"name": "L", "execution_mode": "LIVE"}, {})
    bot_id = created["bot_id"]

    status, payload = app.dispatch("POST", f"/api/bots/{bot_id}/start", {}, {})
    assert status == 428
    assert app.supervisor.started == []

    status, _ = app.dispatch("POST", f"/api/bots/{bot_id}/start", {"confirm_live": True}, {})
    assert status == 200
    assert app.supervisor.started == [bot_id]


def test_paper_bot_starts_without_confirmation(app):
    _, created = app.dispatch("POST", "/api/bots", {"name": "P"}, {})
    status, _ = app.dispatch("POST", f"/api/bots/{created['bot_id']}/start", {}, {})
    assert status == 200


def test_credentials_endpoint_never_echoes_the_secret(app):
    status, payload = app.dispatch(
        "POST", "/api/credentials",
        {"profile": "default", "api_key": "KEY123", "api_secret": "SECRET456", "testnet": True},
        {},
    )
    assert status == 200
    assert "SECRET456" not in json.dumps(payload)

    _, listing = app.dispatch("GET", "/api/credentials", None, {})
    assert "SECRET456" not in json.dumps(listing)


def test_logs_endpoint_returns_entries(app):
    app.buffers.append("bot-1", "INFO", "engine", "hello")
    status, payload = app.dispatch("GET", "/api/bots/bot-1/logs", None, {"after": ["0"]})
    assert status == 200
    assert payload["entries"][0]["message"] == "hello"


def test_delete_bot(app):
    _, created = app.dispatch("POST", "/api/bots", {"name": "Temp"}, {})
    status, payload = app.dispatch("DELETE", f"/api/bots/{created['bot_id']}", None, {})
    assert status == 200
    assert payload["deleted"] == created["bot_id"]

    _, listing = app.dispatch("GET", "/api/bots", None, {})
    assert listing["bots"] == []


def test_unknown_route_is_404(app):
    status, _ = app.dispatch("GET", "/api/nonsense", None, {})
    assert status == 404
