"""Strategy type -> instance registry, mirroring
solon_stratgey_framework/solon_strategy/registry.py + default_registry.py."""

from __future__ import annotations

from typing import Dict

from engine.strategies import ALL_STRATEGY_CLASSES
from engine.strategy_base import Strategy
from engine.types import StrategyType


class StrategyRegistry:
    def __init__(self) -> None:
        self._strategies: Dict[StrategyType, Strategy] = {}

    def register(self, strategy: Strategy) -> None:
        self._strategies[strategy.type] = strategy

    def get(self, strategy_type: StrategyType) -> Strategy:
        return self._strategies[strategy_type]

    def all(self) -> Dict[StrategyType, Strategy]:
        return dict(self._strategies)


def build_default_registry() -> StrategyRegistry:
    registry = StrategyRegistry()
    for cls in ALL_STRATEGY_CLASSES:
        registry.register(cls())
    return registry
