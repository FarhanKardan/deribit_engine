import pytest

from engine.models import Opportunity
from engine.scanner import FilterRule, SortRule, apply_filters, apply_sort, apply_top_n, classify_moneyness, scan_chain
from engine.strategies.short_put import ShortPutStrategy
from engine.strategy_base import StrategyConfig
from engine.types import Moneyness, StrategyType


def test_scan_chain_across_all_expiries(sample_chain):
    strategy = ShortPutStrategy()
    config = StrategyConfig(min_required_volume=0.01)
    opps = scan_chain(strategy, sample_chain, config)
    assert opps
    assert all(o.strategy_type == strategy.type for o in opps)
    assert all(o.moneyness is not None for o in opps)


def test_top_n_limits_results(sample_chain):
    strategy = ShortPutStrategy()
    config = StrategyConfig(min_required_volume=0.01)
    opps = scan_chain(strategy, sample_chain, config, top_n=2)
    assert len(opps) <= 2


def test_filter_rule_gte(sample_chain):
    strategy = ShortPutStrategy()
    config = StrategyConfig(min_required_volume=0.01)
    all_opps = scan_chain(strategy, sample_chain, config)
    filtered = apply_filters(all_opps, [FilterRule("net_credit", "gte", 0.015)])
    assert all(o.net_credit >= 0.015 for o in filtered)
    assert len(filtered) < len(all_opps)


def test_sort_desc_orders_correctly(sample_chain):
    strategy = ShortPutStrategy()
    config = StrategyConfig(min_required_volume=0.01)
    opps = scan_chain(strategy, sample_chain, config)
    sorted_opps = apply_sort(opps, (SortRule("net_credit", desc=True),))
    values = [o.net_credit for o in sorted_opps]
    assert values == sorted(values, reverse=True)


def test_apply_top_n_none_returns_everything():
    assert apply_top_n([1, 2, 3], None) == [1, 2, 3]


def test_classify_moneyness_atm_and_otm():
    assert classify_moneyness(65000, [65100]) == Moneyness.ATM
    assert classify_moneyness(65000, [80000]) == Moneyness.DEEP_OTM
    assert classify_moneyness(65000, []) is None


def _opp_with_rr(risk_reward):
    return Opportunity(
        strategy_type=StrategyType.SHORT_PUT,
        currency="BTC",
        underlying_price=65000.0,
        max_profit=0.02,
        max_loss="inf",
        expiry_yyyymmdd="20260101",
        risk_reward=risk_reward,
    )


def test_sort_puts_missing_values_last_by_default():
    opps = [_opp_with_rr(1.0), _opp_with_rr(None), _opp_with_rr(3.0)]
    sorted_opps = apply_sort(opps, (SortRule("risk_reward", desc=True, nulls_last=True),))
    assert [o.risk_reward for o in sorted_opps] == [3.0, 1.0, None]


def test_sort_can_put_missing_values_first():
    opps = [_opp_with_rr(1.0), _opp_with_rr(None), _opp_with_rr(3.0)]
    sorted_opps = apply_sort(opps, (SortRule("risk_reward", desc=True, nulls_last=False),))
    assert sorted_opps[0].risk_reward is None
    assert [o.risk_reward for o in sorted_opps[1:]] == [3.0, 1.0]


def test_margin_filter_does_not_exclude_zero_margin_opportunities(sample_chain):
    """Regression: build_opportunity() used to report margin_estimate=None
    for pure-long strategies instead of 0.0, and apply_filters() rejects
    any None field outright - so a `margin_estimate <= X` cap silently
    excluded every long-call/long-put/straddle/strangle candidate."""
    from engine.strategies.long_call import LongCallStrategy

    strategy = LongCallStrategy()
    config = StrategyConfig(min_required_volume=0.01)
    opps = scan_chain(strategy, sample_chain, config)
    assert opps
    assert all(o.margin_estimate == 0.0 for o in opps)

    filtered = apply_filters(opps, [FilterRule("margin_estimate", "lte", 0.3)])
    assert len(filtered) == len(opps)  # zero margin must pass an upper-bound cap


def test_sort_missing_values_not_confused_with_zero():
    """A missing risk_reward must never sort as if it were 0.0 - that would
    place it ahead of legitimately negative/low values under desc=False."""
    opps = [_opp_with_rr(-5.0), _opp_with_rr(None)]
    sorted_opps = apply_sort(opps, (SortRule("risk_reward", desc=False, nulls_last=True),))
    assert sorted_opps[0].risk_reward == -5.0
    assert sorted_opps[1].risk_reward is None


def test_filter_rule_eq():
    opps = [_opp_with_rr(1.0), _opp_with_rr(2.0)]
    filtered = apply_filters(opps, [FilterRule("risk_reward", "eq", 2.0)])
    assert [o.risk_reward for o in filtered] == [2.0]


def test_filter_rule_in():
    opps = [_opp_with_rr(1.0), _opp_with_rr(2.0), _opp_with_rr(3.0)]
    filtered = apply_filters(opps, [FilterRule("risk_reward", "in", [1.0, 3.0])])
    assert [o.risk_reward for o in filtered] == [1.0, 3.0]


def test_filter_rule_unknown_op_raises():
    opps = [_opp_with_rr(1.0)]
    with pytest.raises(ValueError, match="Unknown filter op"):
        apply_filters(opps, [FilterRule("risk_reward", "gt", 1.0)])


def test_filter_rule_inf_sortable_conversion():
    """'inf' fields must compare correctly against numeric filter bounds -
    _sortable() converts the sentinel to float('inf') before comparing."""
    opps = [_opp_with_rr("inf"), _opp_with_rr(1.0)]
    filtered = apply_filters(opps, [FilterRule("risk_reward", "gte", 100.0)])
    assert len(filtered) == 1
    assert filtered[0].risk_reward == "inf"


def test_days_to_expiry_malformed_string_returns_none(sample_chain):
    from engine.strategies.short_put import ShortPutStrategy

    sample_chain.expiries[0].expiry_yyyymmdd = "not-a-date"
    opps = scan_chain(ShortPutStrategy(), sample_chain, StrategyConfig(min_required_volume=0.01))
    assert opps
    assert all(o.remaining_days_to_expiry is None for o in opps)
