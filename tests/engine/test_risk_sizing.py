import pytest

from engine.models import ExecutionLeg, Opportunity
from engine.risk.limits import RiskLimits
from engine.risk.sizing import size_opportunity
from engine.types import ExecutionPriceType, InstrumentType, Side, StrategyType


def opp(*, margin=0.1, max_contracts=10.0, net_debit=None, net_credit=0.02):
    leg = ExecutionLeg(
        leg_type=InstrumentType.PUT,
        side=Side.SELL,
        strike=60000,
        contract_name="X",
        execution_price_type=ExecutionPriceType.BID,
        execution_price=0.02,
        execution_volume=max_contracts,
    )
    return Opportunity(
        strategy_type=StrategyType.SHORT_PUT,
        currency="BTC",
        underlying_price=65000.0,
        max_profit=0.02,
        max_loss="inf",
        legs=[leg],
        expiry_yyyymmdd="20260101",
        margin_estimate=margin,
        max_contracts=max_contracts,
        net_credit=net_credit,
        net_debit=net_debit,
    )


def limits(**kwargs):
    base = {"max_position_margin": 1.0, "max_portfolio_margin": 10.0, "max_contracts_per_trade": None, "min_contracts": 0.1}
    base.update(kwargs)
    return RiskLimits(**base)


def test_margin_budget_decides_the_size():
    decision = size_opportunity(opp(margin=0.1, max_contracts=1000.0), limits(max_position_margin=0.5))
    assert decision.tradable
    assert decision.contracts == pytest.approx(5.0)
    assert decision.total_margin == pytest.approx(0.5)


def test_liquidity_caps_a_generous_budget():
    decision = size_opportunity(opp(margin=0.001, max_contracts=0.4), limits(max_position_margin=100.0))
    assert decision.contracts == pytest.approx(0.4)
    assert "liquidity" in decision.reason


def test_per_trade_contract_cap_binds():
    decision = size_opportunity(
        opp(margin=0.001, max_contracts=1000.0), limits(max_position_margin=100.0, max_contracts_per_trade=2.0)
    )
    assert decision.contracts == pytest.approx(2.0)
    assert "contract cap" in decision.reason


def test_portfolio_headroom_caps_size():
    # 0.4 coin of headroom at 0.1/contract -> 4 contracts
    decision = size_opportunity(
        opp(margin=0.1, max_contracts=1000.0),
        limits(max_position_margin=100.0, max_portfolio_margin=1.0),
        open_portfolio_margin=0.6,
    )
    assert decision.contracts == pytest.approx(4.0)
    assert "headroom" in decision.reason


def test_no_headroom_left_is_untradable():
    decision = size_opportunity(
        opp(margin=0.1), limits(max_portfolio_margin=1.0), open_portfolio_margin=1.0
    )
    assert not decision.tradable
    assert "headroom" in decision.reason


def test_size_below_exchange_minimum_is_rejected_not_rounded_up():
    """Rounding a sub-minimum size up to the exchange floor would silently
    take more risk than the budget allows - the trade is skipped instead."""
    decision = size_opportunity(opp(margin=1.0), limits(max_position_margin=0.05, min_contracts=0.1))
    assert not decision.tradable
    assert "below the 0.1 minimum" in decision.reason


def test_size_is_floored_to_the_contract_step():
    # 0.37 budget / 1.0 margin = 0.37 contracts -> floors to 0.3 on a 0.1 step
    decision = size_opportunity(opp(margin=1.0, max_contracts=100.0), limits(max_position_margin=0.37))
    assert decision.contracts == pytest.approx(0.3)


def test_zero_liquidity_is_untradable():
    decision = size_opportunity(opp(max_contracts=0.0), limits())
    assert not decision.tradable
    assert "liquidity" in decision.reason


def test_zero_margin_strategy_sizes_off_net_debit():
    """A pure-long position needs no margin, but the premium paid is still
    real capital - sizing has to fall back to it or the budget is ignored
    entirely and the trade takes full available liquidity."""
    decision = size_opportunity(
        opp(margin=0.0, net_debit=0.05, net_credit=None, max_contracts=1000.0),
        limits(max_position_margin=0.5),
    )
    assert decision.tradable
    assert decision.contracts == pytest.approx(10.0)
    assert "net debit" in decision.reason


def test_decision_is_falsy_when_untradable():
    assert not size_opportunity(opp(max_contracts=0.0), limits())
    assert size_opportunity(opp(), limits())
