from datetime import datetime, timedelta, timezone

import pytest

from engine.models import ExecutionLeg, Opportunity
from engine.risk import PortfolioContext, RiskLimits, RiskManager, RiskState
from engine.types import ExecutionPriceType, InstrumentType, Side, StrategyType


def make_opportunity(
    margin=0.1,
    max_loss="inf",
    risk_reward=None,
    underlying_price=65000.0,
    contract_name="BTC-1JAN26-60000-P",
    expiry="20260101",
    dte=30,
    delta=-0.15,
    max_contracts=1.0,
    net_credit=0.02,
):
    leg = ExecutionLeg(
        leg_type=InstrumentType.PUT,
        side=Side.SELL,
        strike=60000,
        contract_name=contract_name,
        execution_price_type=ExecutionPriceType.BID,
        execution_price=0.02,
        execution_volume=max_contracts,
        delta=delta,
    )
    return Opportunity(
        strategy_type=StrategyType.SHORT_PUT,
        currency="BTC",
        underlying_price=underlying_price,
        max_profit=0.02,
        max_loss=max_loss,
        legs=[leg],
        expiry_yyyymmdd=expiry,
        remaining_days_to_expiry=dte,
        margin_estimate=margin,
        risk_reward=risk_reward,
        net_credit=net_credit,
        max_contracts=max_contracts,
    )


def make_manager(limits=None, **limit_kwargs):
    """Risk manager with in-memory (non-persisted) state so tests never touch
    the real state/risk_state.json."""
    if limits is None:
        defaults = {"max_position_margin": 10.0, "max_portfolio_margin": 10.0, "max_portfolio_delta": None}
        defaults.update(limit_kwargs)
        limits = RiskLimits(**defaults)
    return RiskManager(limits, state=RiskState(persist=False))


def ctx(**kwargs) -> PortfolioContext:
    return PortfolioContext(**kwargs)


# ---- happy path --------------------------------------------------------


def test_approves_reasonable_opportunity():
    risk = make_manager()
    decision = risk.assess(make_opportunity(), ctx())
    assert decision.approved, decision.reason
    assert decision.sizing.contracts > 0


# ---- count & concentration --------------------------------------------


def test_rejects_when_max_positions_reached():
    risk = make_manager(max_concurrent_positions=2)
    decision = risk.assess(make_opportunity(), ctx(open_position_count=2))
    assert not decision.approved
    assert "concurrent positions" in decision.reason


def test_rejects_duplicate_contract_already_open():
    risk = make_manager()
    decision = risk.assess(
        make_opportunity(), ctx(open_position_count=1, open_contract_names=frozenset({"BTC-1JAN26-60000-P"}))
    )
    assert not decision.approved
    assert "already holding" in decision.reason


def test_allows_non_overlapping_contract():
    risk = make_manager()
    decision = risk.assess(
        make_opportunity(), ctx(open_position_count=1, open_contract_names=frozenset({"BTC-1JAN26-70000-P"}))
    )
    assert decision.approved, decision.reason


def test_rejects_when_expiry_concentration_cap_reached():
    risk = make_manager(max_positions_per_expiry=2)
    decision = risk.assess(make_opportunity(expiry="20260101"), ctx(positions_per_expiry={"20260101": 2}))
    assert not decision.approved
    assert "per-expiry cap" in decision.reason


def test_allows_other_expiries_when_one_is_capped():
    risk = make_manager(max_positions_per_expiry=2)
    decision = risk.assess(make_opportunity(expiry="20260201"), ctx(positions_per_expiry={"20260101": 2}))
    assert decision.approved, decision.reason


# ---- DTE bounds --------------------------------------------------------


def test_rejects_dte_below_minimum():
    risk = make_manager(min_dte=7)
    decision = risk.assess(make_opportunity(dte=0), ctx())
    assert not decision.approved
    assert "below the 7-day minimum" in decision.reason


def test_rejects_dte_above_maximum():
    risk = make_manager(max_dte=60)
    decision = risk.assess(make_opportunity(dte=400), ctx())
    assert not decision.approved
    assert "exceeds the 60-day maximum" in decision.reason


def test_unknown_dte_is_not_rejected():
    """A missing DTE means the expiry string could not be parsed - that is a
    data problem for the scanner to surface, not a reason to treat the trade
    as violating a bound it was never measured against."""
    risk = make_manager(min_dte=7, max_dte=60)
    assert risk.assess(make_opportunity(dte=None), ctx()).approved


# ---- capital & sizing --------------------------------------------------


def test_rejects_when_per_trade_margin_cannot_fit_minimum_size():
    risk = make_manager(max_position_margin=0.01, min_contracts=0.1)
    decision = risk.assess(make_opportunity(margin=1.0), ctx())
    assert not decision.approved
    assert "below the 0.1 minimum" in decision.reason


def test_rejects_when_portfolio_margin_headroom_is_exhausted():
    risk = make_manager(max_position_margin=1.0, max_portfolio_margin=1.0)
    decision = risk.assess(make_opportunity(margin=0.5), ctx(total_margin=1.0))
    assert not decision.approved
    assert "headroom" in decision.reason


def test_sizing_shrinks_to_fit_the_margin_budget():
    # 0.1 margin/contract against a 0.25 budget -> 2.5 contracts, which is
    # already on the 0.1 contract step, so nothing is floored away.
    risk = make_manager(max_position_margin=0.25, max_portfolio_margin=10.0, max_contracts_per_trade=100.0)
    decision = risk.assess(make_opportunity(margin=0.1, max_contracts=100.0), ctx())
    assert decision.approved, decision.reason
    assert decision.sizing.contracts == pytest.approx(2.5)
    assert decision.sizing.total_margin == pytest.approx(0.25)


def test_sizing_is_capped_by_available_liquidity():
    """Budget allows far more than the book is showing - the quoted depth
    has to win, or the engine would try to trade size that is not there."""
    risk = make_manager(max_position_margin=10.0, max_portfolio_margin=10.0, max_contracts_per_trade=100.0)
    decision = risk.assess(make_opportunity(margin=0.001, max_contracts=0.7), ctx())
    assert decision.approved, decision.reason
    assert decision.sizing.contracts == pytest.approx(0.7)
    assert "liquidity" in decision.sizing.reason


# ---- exposure ----------------------------------------------------------


def test_rejects_when_projected_delta_exceeds_cap():
    # short put with delta -0.15 contributes +0.15 delta per contract
    risk = make_manager(max_portfolio_delta=1.0)
    from engine.risk.greeks import PortfolioGreeks

    decision = risk.assess(make_opportunity(delta=-0.15), ctx(greeks=PortfolioGreeks(delta=0.95)))
    assert not decision.approved
    assert "delta" in decision.reason


def test_allows_when_projected_delta_is_within_cap():
    from engine.risk.greeks import PortfolioGreeks

    risk = make_manager(max_portfolio_delta=5.0)
    decision = risk.assess(make_opportunity(delta=-0.15), ctx(greeks=PortfolioGreeks(delta=0.5)))
    assert decision.approved, decision.reason


def test_delta_cap_is_two_sided():
    """A long put (negative delta contribution) must be caught by the same
    absolute cap as a short put - the limit is on exposure magnitude, not
    direction."""
    from engine.risk.greeks import PortfolioGreeks

    risk = make_manager(max_portfolio_delta=1.0)
    decision = risk.assess(make_opportunity(delta=-0.15), ctx(greeks=PortfolioGreeks(delta=-0.95)))
    assert decision.approved  # +0.15 added to -0.95 -> -0.80, inside the cap

    decision = risk.assess(make_opportunity(delta=0.15), ctx(greeks=PortfolioGreeks(delta=-0.95)))
    assert not decision.approved  # -0.15 added to -0.95 -> -1.10, outside


# ---- loss control ------------------------------------------------------


def test_daily_loss_circuit_breaker_blocks_new_entries():
    risk = make_manager(max_daily_loss=0.1)
    assert not risk.daily_loss_breached()
    risk.record_realized_pnl(-0.15)
    assert risk.daily_loss_breached()
    decision = risk.assess(make_opportunity(), ctx())
    assert not decision.approved
    assert "circuit breaker" in decision.reason


def test_no_daily_loss_limit_never_breaches():
    risk = make_manager(max_daily_loss=None)
    risk.record_realized_pnl(-1000.0)
    assert risk.daily_loss_breached() is False


def test_daily_pnl_resets_on_new_utc_day():
    risk = make_manager(max_daily_loss=0.1)
    risk.record_realized_pnl(-0.5)
    assert risk.daily_loss_breached() is True

    # Must be UTC-relative: the engine rolls on the UTC date, so backdating
    # with a local date would be a no-op wherever local time is ahead of UTC.
    yesterday_utc = datetime.now(timezone.utc).date() - timedelta(days=1)
    risk.state.data.pnl_date = yesterday_utc.isoformat()

    assert risk.daily_loss_breached() is False
    assert risk.state.data.realized_today == 0.0


def test_drawdown_breach_halts_the_engine():
    risk = make_manager(max_drawdown=0.5)
    risk.record_realized_pnl(1.0)  # equity peak of 1.0
    breached, drawdown = risk.check_drawdown(unrealized_pnl=0.0)
    assert not breached and drawdown == pytest.approx(0.0)

    breached, drawdown = risk.check_drawdown(unrealized_pnl=-0.6)  # equity 0.4, peak 1.0
    assert breached
    assert drawdown == pytest.approx(0.6)
    assert risk.is_halted

    decision = risk.assess(make_opportunity(), ctx())
    assert not decision.approved
    assert "halted" in decision.reason


def test_drawdown_disabled_never_halts():
    risk = make_manager(max_drawdown=None)
    risk.record_realized_pnl(1.0)
    risk.check_drawdown(unrealized_pnl=0.0)  # establishes the 1.0 equity peak
    # equity is now 1.0 realized - 100.0 unrealized = -99.0, against a 1.0 peak
    breached, drawdown = risk.check_drawdown(unrealized_pnl=-100.0)
    assert not breached
    assert drawdown == pytest.approx(100.0)
    assert not risk.is_halted


# ---- quality gates -----------------------------------------------------


def test_reject_unbounded_loss_flag():
    risk = make_manager(reject_unbounded_loss=True)
    decision = risk.assess(make_opportunity(max_loss="inf"), ctx())
    assert not decision.approved
    assert "unbounded" in decision.reason


def test_min_risk_reward_gate():
    risk = make_manager(min_risk_reward=1.0)
    assert not risk.assess(make_opportunity(risk_reward=0.3), ctx()).approved
    assert risk.assess(make_opportunity(risk_reward=2.0), ctx()).approved


def test_min_risk_reward_does_not_penalize_unbounded_or_missing_rr():
    risk = make_manager(min_risk_reward=1.0)
    assert risk.assess(make_opportunity(risk_reward="inf"), ctx()).approved
    assert risk.assess(make_opportunity(risk_reward=None), ctx()).approved


def test_rejects_missing_underlying_price_when_required():
    risk = make_manager(require_fresh_underlying=True)
    decision = risk.assess(make_opportunity(underlying_price=0.0), ctx())
    assert not decision.approved
    assert "underlying price" in decision.reason


def test_allows_missing_underlying_price_when_not_required():
    risk = make_manager(require_fresh_underlying=False)
    assert risk.assess(make_opportunity(underlying_price=0.0), ctx()).approved
