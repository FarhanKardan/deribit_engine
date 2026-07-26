"""
YAML config loading.

Scope is narrow by design: this file now covers only API credentials and the
order-size bounds used by pre-trade validation. Everything else the engine
does - strategies, risk limits, execution mode - is driven by CLI flags
(run_engine.py) or saved bot definitions (webui/bot_config.py), so
`run_engine.py --help` stays the single authoritative list of what is
configurable rather than it being split across a YAML file as well.

The getters for logging/monitoring/auto-contract sections were dropped along
with the legacy bot they served.
"""

import os
from pathlib import Path

import yaml


class ConfigManager:
    def __init__(self, config_path=None):
        current_dir = Path(__file__).parent
        self.config_path = config_path or str(current_dir / "config.yaml")
        self.config = {}
        self._load_config()

    def _load_config(self):
        if not os.path.exists(self.config_path):
            raise FileNotFoundError(f"Configuration file not found at {self.config_path}")
        with open(self.config_path, "r") as f:
            self.config = yaml.safe_load(f) or {}

    def get_api_credentials(self):
        """Credentials for live trading. Only read when an order is actually
        going to be placed - paper mode never touches this."""
        if "api" not in self.config:
            raise KeyError("API configuration not found in config.yaml")

        api_config = self.config["api"]
        for field in ("api_key", "api_secret", "testnet"):
            if field not in api_config:
                raise KeyError(f"Missing required field '{field}' in API configuration")

        return {
            "api_key": api_config["api_key"],
            "api_secret": api_config["api_secret"],
            "testnet": api_config["testnet"],
        }

    def get_risk_config(self):
        """Order-size bounds for pre-trade validation, with defaults so a
        missing `risk:` section is not an error."""
        defaults = {
            "min_acceptable_order_size": 0.1,
            "max_acceptable_order_size": 1.0,
        }
        return {**defaults, **self.config.get("risk", {})}
