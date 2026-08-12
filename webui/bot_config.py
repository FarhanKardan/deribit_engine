"""
Bot definitions: what the UI edits, and how it maps onto engine config.

A "bot" is one saved configuration - a strategy set plus its risk limits,
execution mode and market. The UI never constructs EngineConfig or RiskLimits
directly; it edits this flat, JSON-friendly shape and `to_engine_config()`
does the translation. That indirection is the point: engine internals can be
refactored without breaking every saved bot on disk.

Adding a new tunable is a three-line change - a field here with a default, a
line in the FIELD_SPECS table so the UI renders a control for it, and the
mapping below. Old saved bots keep working because unknown-to-them fields
just take their defaults.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from Data_Feeder.subscription_filter import SubscriptionFilter
from engine.execution_gateway import ExecutionMode
from engine.risk import RiskLimits
from engine.scanner import FilterRule
from engine.strategy_base import StrategyConfig
from engine.settlement import market_for
from engine.trading_engine import EngineConfig
from engine.types import StrategyType
from logger import get_logger

DEFAULT_BOTS_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "state", "bots.json"
)
BOT_STATE_ROOT = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "state", "bots"
)


@dataclass
class BotConfig:
    bot_id: str
    name: str

    # market
    market: str = "BTC"
    """Which option book to trade, and therefore which settlement regime:
    `BTC`/`ETH` are coin-settled (inverse), `BTC_USDC`/`ETH_USDC` are
    stablecoin-settled (linear). Deribit lists no USDT options at all - the
    stablecoin book is USDC - so market_for() rejects a _USDT spelling rather
    than quietly trading something else."""
    testnet: bool = False
    strategies: List[str] = field(default_factory=lambda: ["short_put"])

    # execution
    execution_mode: str = "PAPER"
    credential_profile: str = "default"

    # scanning
    publish_interval_sec: float = 2.0
    min_volume: float = 0.1
    max_spread_pct: Optional[float] = 0.5
    max_strikes_per_side: int = 10
    candidates_per_cycle: int = 3

    # streaming - which instruments are worth a websocket subscription at all.
    # Deliberately wider than the scan window: if the stream became the binding
    # constraint it would silently change which opportunities exist. See
    # Data_Feeder/subscription_filter.py. Measured on the live BTC book, the
    # 10-strikes-per-side scan reaches 33% from spot, so 0.35 is the tightest
    # safe band - DTE is the lever that actually cuts volume.
    stream_strike_pct: float = 0.35
    stream_keep_pct: float = 0.45
    stream_max_dte: int = 400

    # risk
    max_positions: int = 5
    max_positions_per_expiry: int = 3
    max_position_margin: float = 0.3
    max_portfolio_margin: float = 1.5
    max_daily_loss: float = 0.5
    max_drawdown: float = 2.0
    max_delta: Optional[float] = 5.0
    max_vega: Optional[float] = None
    min_dte: int = 1
    max_dte: int = 365
    max_contracts_per_trade: float = 5.0
    min_contracts: float = 0.1
    min_risk_reward: Optional[float] = None
    reject_unbounded_loss: bool = False

    # exits
    take_profit_pct: Optional[float] = 0.6
    stop_loss_multiplier: Optional[float] = 2.0

    # rate structures (box spreads). Judged on the USD interest rate they
    # imply, never on raw profit - see engine/financing.py.
    min_lend_apy: float = 0.06
    max_borrow_apy: float = 0.02

    # ops
    status_interval_sec: float = 60.0
    reconcile_interval_sec: float = 300.0
    halt_on_reconcile_mismatch: bool = True

    created_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    updated_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    # ---- derived paths --------------------------------------------------

    @property
    def state_dir(self) -> str:
        return os.path.join(BOT_STATE_ROOT, self.bot_id)

    @property
    def positions_path(self) -> str:
        return os.path.join(self.state_dir, "positions.json")

    @property
    def risk_state_path(self) -> str:
        return os.path.join(self.state_dir, "risk_state.json")

    # ---- translation to engine types ------------------------------------

    def strategy_types(self) -> List[StrategyType]:
        by_name = {t.value.lower(): t for t in StrategyType}
        resolved = []
        for name in self.strategies:
            key = name.strip().lower()
            if key not in by_name:
                raise ValueError(f"Unknown strategy '{name}'")
            resolved.append(by_name[key])
        if not resolved:
            raise ValueError("A bot needs at least one strategy")
        return resolved

    def to_risk_limits(self) -> RiskLimits:
        return RiskLimits(
            max_concurrent_positions=self.max_positions,
            max_positions_per_expiry=self.max_positions_per_expiry,
            max_position_margin=self.max_position_margin,
            max_portfolio_margin=self.max_portfolio_margin,
            max_daily_loss=self.max_daily_loss,
            max_drawdown=self.max_drawdown,
            max_portfolio_delta=self.max_delta,
            max_portfolio_vega=self.max_vega,
            min_dte=self.min_dte,
            max_dte=self.max_dte,
            min_contracts=self.min_contracts,
            max_contracts_per_trade=self.max_contracts_per_trade,
            min_risk_reward=self.min_risk_reward,
            reject_unbounded_loss=self.reject_unbounded_loss,
        )

    def to_engine_config(self) -> EngineConfig:
        os.makedirs(self.state_dir, exist_ok=True)
        return EngineConfig(
            currency=self.market,
            testnet=self.testnet,
            publish_interval_sec=self.publish_interval_sec,
            strategy_types=self.strategy_types(),
            scan_config=StrategyConfig(
                min_required_volume=self.min_volume,
                max_bid_ask_spread_pct=self.max_spread_pct,
                max_strikes_per_side=self.max_strikes_per_side,
                market=market_for(self.market),
                min_lend_apy=self.min_lend_apy,
                max_borrow_apy=self.max_borrow_apy,
            ),
            subscription_filter=SubscriptionFilter(
                strike_range_pct=self.stream_strike_pct or None,
                keep_range_pct=self.stream_keep_pct or None,
                min_dte=0,
                max_dte=self.stream_max_dte or None,
            ),
            filters=(FilterRule("margin_estimate", "lte", self.max_position_margin),),
            candidates_per_cycle=self.candidates_per_cycle,
            take_profit_pct=self.take_profit_pct,
            stop_loss_multiplier=self.stop_loss_multiplier,
            execution_mode=ExecutionMode.LIVE if self.execution_mode == "LIVE" else ExecutionMode.PAPER,
            confirm_live=self.execution_mode == "LIVE",
            # Per-bot state directories are not cosmetic: two bots sharing one
            # positions.json would each overwrite the other's book on every
            # save, silently destroying position tracking for both.
            state_path=self.positions_path,
            risk_state_path=self.risk_state_path,
            status_interval_sec=self.status_interval_sec,
            reconcile_interval_sec=self.reconcile_interval_sec,
            halt_on_reconcile_mismatch=self.halt_on_reconcile_mismatch,
            install_signal_handlers=False,  # the supervisor owns shutdown
        )

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "BotConfig":
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in data.items() if k in known})


# Drives the UI's form rendering. Keeping it beside the dataclass means a new
# setting cannot be added to one and forgotten in the other.
FIELD_SPECS: List[Dict[str, Any]] = [
    {"key": "name", "label": "Bot name", "type": "text", "group": "General"},
    {"key": "market", "label": "Market", "type": "select",
     "options": ["BTC", "ETH", "BTC_USDC", "ETH_USDC"], "group": "General",
     "help": "BTC/ETH settle in coin; _USDC settle in USDC. Deribit has no USDT options"},
    {"key": "strategies", "label": "Strategies", "type": "strategies", "group": "General"},
    {"key": "execution_mode", "label": "Execution", "type": "select", "options": ["PAPER", "LIVE"], "group": "General"},
    {"key": "testnet", "label": "Use testnet", "type": "bool", "group": "General"},
    {"key": "credential_profile", "label": "Credential profile", "type": "text", "group": "General",
     "help": "Only used in LIVE mode"},

    {"key": "publish_interval_sec", "label": "Cycle interval (s)", "type": "number", "step": 0.5, "group": "Scanning"},
    {"key": "min_volume", "label": "Min leg size", "type": "number", "step": 0.1, "group": "Scanning"},
    {"key": "max_spread_pct", "label": "Max spread (frac of mid)", "type": "number", "step": 0.05, "group": "Scanning"},
    {"key": "max_strikes_per_side", "label": "Max strikes per side", "type": "number", "step": 1, "group": "Scanning"},
    {"key": "stream_strike_pct", "label": "Stream strike band (± of spot)", "type": "number", "step": 0.05, "group": "Streaming"},
    {"key": "stream_keep_pct", "label": "Stream keep band (± of spot)", "type": "number", "step": 0.05, "group": "Streaming"},
    {"key": "stream_max_dte", "label": "Stream max DTE (days, 0 = no limit)", "type": "number", "step": 1, "group": "Streaming"},
    {"key": "candidates_per_cycle", "label": "Candidates per cycle", "type": "number", "step": 1, "group": "Scanning"},

    {"key": "max_positions", "label": "Max positions", "type": "number", "step": 1, "group": "Risk"},
    {"key": "max_positions_per_expiry", "label": "Max per expiry", "type": "number", "step": 1, "group": "Risk"},
    {"key": "max_position_margin", "label": "Per-trade margin (coin)", "type": "number", "step": 0.05,
     "group": "Risk", "help": "Also the sizing budget"},
    {"key": "max_portfolio_margin", "label": "Portfolio margin (coin)", "type": "number", "step": 0.1, "group": "Risk"},
    {"key": "max_daily_loss", "label": "Daily loss limit (coin)", "type": "number", "step": 0.1, "group": "Risk"},
    {"key": "max_drawdown", "label": "Max drawdown (coin)", "type": "number", "step": 0.1,
     "group": "Risk", "help": "Trips a halt that survives restarts"},
    {"key": "max_delta", "label": "Max |net delta|", "type": "number", "step": 0.5, "group": "Risk"},
    {"key": "max_vega", "label": "Max |net vega|", "type": "number", "step": 1,
     "group": "Risk", "help": "Blank = off (provider-defined units)"},
    {"key": "min_dte", "label": "Min DTE", "type": "number", "step": 1, "group": "Risk"},
    {"key": "max_dte", "label": "Max DTE", "type": "number", "step": 1, "group": "Risk"},
    {"key": "max_contracts_per_trade", "label": "Max contracts/trade", "type": "number", "step": 0.5, "group": "Risk"},
    {"key": "min_contracts", "label": "Min contracts", "type": "number", "step": 0.1, "group": "Risk"},
    {"key": "min_risk_reward", "label": "Min risk/reward", "type": "number", "step": 0.1, "group": "Risk"},
    {"key": "reject_unbounded_loss", "label": "Reject unbounded loss", "type": "bool", "group": "Risk"},

    {"key": "take_profit_pct", "label": "Take profit (frac)", "type": "number", "step": 0.05, "group": "Exits"},
    {"key": "stop_loss_multiplier", "label": "Stop loss (multiple)", "type": "number", "step": 0.5, "group": "Exits"},
    {"key": "status_interval_sec", "label": "Status log interval (s)", "type": "number", "step": 10, "group": "Exits"},
    {"key": "min_lend_apy", "label": "Min lend APY (box)", "type": "number", "step": 0.01,
     "group": "Risk", "help": "Long box only trades above this rate. Live BTC boxes imply ~2.4%"},
    {"key": "max_borrow_apy", "label": "Max borrow APY (box)", "type": "number", "step": 0.01,
     "group": "Risk", "help": "Short box only trades below this rate"},

    {"key": "reconcile_interval_sec", "label": "Book check interval (s)", "type": "number", "step": 60,
     "group": "Exits", "help": "Live bots only; 0 = only at startup"},
    {"key": "halt_on_reconcile_mismatch", "label": "Halt if book mismatches", "type": "bool",
     "group": "Exits", "help": "Stop new entries when Deribit disagrees with our positions"},
]


class BotStore:
    """JSON-persisted bot definitions."""

    def __init__(self, path: str = DEFAULT_BOTS_PATH):
        self.path = path
        self.logger = get_logger("webui.bots")
        self._lock = threading.Lock()
        self._bots: Dict[str, BotConfig] = {}
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        self._load()

    def _load(self) -> None:
        if not os.path.exists(self.path):
            return
        try:
            with open(self.path, "r") as f:
                raw = json.load(f)
            for bot_id, data in raw.items():
                self._bots[bot_id] = BotConfig.from_dict(data)
            self.logger.info(f"Loaded {len(self._bots)} bot definition(s)")
        except (json.JSONDecodeError, OSError, TypeError) as exc:
            self.logger.error(f"Could not read bot definitions from {self.path}: {exc}")

    def _persist(self) -> None:
        directory = os.path.dirname(self.path)
        fd, tmp_path = tempfile.mkstemp(dir=directory, prefix=".bots_", suffix=".tmp")
        try:
            with os.fdopen(fd, "w") as f:
                json.dump({bid: b.to_dict() for bid, b in self._bots.items()}, f, indent=2)
            os.replace(tmp_path, self.path)
        except Exception:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
            raise

    def list(self) -> List[BotConfig]:
        with self._lock:
            return sorted(self._bots.values(), key=lambda b: b.created_at)

    def get(self, bot_id: str) -> Optional[BotConfig]:
        with self._lock:
            return self._bots.get(bot_id)

    def save(self, bot: BotConfig) -> BotConfig:
        bot.updated_at = datetime.now(timezone.utc).isoformat()
        with self._lock:
            self._bots[bot.bot_id] = bot
            self._persist()
        return bot

    def delete(self, bot_id: str) -> bool:
        with self._lock:
            existed = self._bots.pop(bot_id, None) is not None
            if existed:
                self._persist()
            return existed
