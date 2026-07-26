from engine.registry import StrategyRegistry, build_default_registry
from engine.strategies import ALL_STRATEGY_CLASSES
from engine.strategies.short_put import ShortPutStrategy
from engine.types import StrategyType


def test_register_and_get():
    registry = StrategyRegistry()
    strategy = ShortPutStrategy()
    registry.register(strategy)
    assert registry.get(StrategyType.SHORT_PUT) is strategy


def test_all_returns_a_copy_not_the_live_dict():
    registry = StrategyRegistry()
    registry.register(ShortPutStrategy())
    snapshot = registry.all()
    snapshot.clear()
    assert registry.get(StrategyType.SHORT_PUT) is not None  # unaffected by mutating the snapshot


def test_default_registry_includes_every_strategy_type():
    registry = build_default_registry()
    all_types = set(registry.all().keys())
    assert all_types == {cls.type for cls in ALL_STRATEGY_CLASSES}
