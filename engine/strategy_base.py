"""
Strategy contract + shared leg-extraction helpers.

Mirrors solon_stratgey_framework/solon_strategy/interface.py's Strategy
Protocol and the mk_option_leg() helper pattern used by every concrete
strategy there: pull a usable (price, volume) off the correct side of the
book, or signal "not executable" so the caller skips the candidate.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import List, Optional, Protocol

from engine.margin import opportunity_margin_estimate
from engine.models import ExecutionLeg, Opportunity
from engine.payoff import net_premium, summarize_payoff
from engine.types import ExecutionPriceType, InstrumentType, Side, StrategyType, safe_rr

from Data_Feeder.deribit_chain_models import (
    DeribitOptionExpiryExtended,
    DeribitOptionStrikeExtended,
)


@dataclass(frozen=True)
class StrategyContext:
    currency: str
    expiry_yyyymmdd: str
    remaining_days_to_expiry: Optional[int]
    underlying_price: float


@dataclass(frozen=True)
class StrategyConfig:
    min_required_volume: float = 0.1
    day_count: int = 365
    contract_size: float = 1.0
    max_bid_ask_spread_pct: Optional[float] = 0.5  # skip legs quoted wider than 50% of mid, if set
    max_strikes_per_side: Optional[int] = 10  # bound multi-leg combinatorics to N strikes nearest the money


class LegNotExecutable(Exception):
    pass


class Strategy(Protocol):
    type: StrategyType

    def find_opportunities(
        self,
        *,
        ctx: StrategyContext,
        expiry: DeribitOptionExpiryExtended,
        config: StrategyConfig,
    ) -> List[Opportunity]:
        """Return every valid candidate for this (currency, expiry) slice,
        unfiltered and unsorted - filtering/ranking is the scanner's job."""
        ...


def _spread_too_wide(bid: Optional[float], ask: Optional[float], max_pct: Optional[float]) -> bool:
    if bid is None or ask is None or bid <= 0 or ask <= 0:
        return False
    if max_pct is None:
        return False
    mid = (bid + ask) / 2
    return mid > 0 and (ask - bid) / mid > max_pct


def _is_crossed_book(bid: Optional[float], ask: Optional[float]) -> bool:
    """A crossed/locked book (bid >= ask) is never legitimate on a real
    order book - it signals stale or corrupted data, not a real quote."""
    return bid is not None and ask is not None and bid >= ask


def mk_option_leg(
    *,
    strike: DeribitOptionStrikeExtended,
    leg_type: InstrumentType,
    side: Side,
    config: StrategyConfig,
) -> ExecutionLeg:
    """SELL -> take the bid (what you'd receive); BUY -> take the ask (what
    you'd pay). Raises LegNotExecutable if the required side of the book is
    missing, non-positive, zero-volume, or quoted with an unacceptably wide
    spread."""
    is_call = leg_type == InstrumentType.CALL
    contract_name = strike.calls_contract_name if is_call else strike.puts_contract_name
    bid = strike.calls_bid_coin if is_call else strike.puts_bid_coin
    ask = strike.calls_ask_coin if is_call else strike.puts_ask_coin
    bid_amount = strike.calls_bid_amount if is_call else strike.puts_bid_amount
    ask_amount = strike.calls_ask_amount if is_call else strike.puts_ask_amount
    iv = strike.calls_mark_iv if is_call else strike.puts_mark_iv
    delta = strike.calls_delta if is_call else strike.puts_delta

    if not contract_name:
        raise LegNotExecutable(f"No {leg_type.value} contract at strike {strike.strike}")

    if _is_crossed_book(bid, ask):
        raise LegNotExecutable(f"{contract_name} crossed book (bid={bid} >= ask={ask}) - treating as bad data")

    if _spread_too_wide(bid, ask, config.max_bid_ask_spread_pct):
        raise LegNotExecutable(f"{contract_name} spread too wide (bid={bid} ask={ask})")

    if side == Side.SELL:
        price, volume, price_type = bid, bid_amount, ExecutionPriceType.BID
    else:
        price, volume, price_type = ask, ask_amount, ExecutionPriceType.ASK

    if price is None or price <= 0:
        raise LegNotExecutable(f"No usable {price_type.value} price for {contract_name}")
    if volume is None or volume <= 0:
        raise LegNotExecutable(f"No liquidity ({price_type.value} side) for {contract_name}")
    if volume < config.min_required_volume:
        raise LegNotExecutable(
            f"{contract_name} {price_type.value} volume {volume} below min_required_volume {config.min_required_volume}"
        )

    return ExecutionLeg(
        leg_type=leg_type,
        side=side,
        strike=strike.strike,
        contract_name=contract_name,
        execution_price_type=price_type,
        execution_price=price,
        execution_volume=volume,
        iv=iv,
        delta=delta,
    )


def max_contracts(legs: List[ExecutionLeg]) -> float:
    return min((leg.execution_volume for leg in legs), default=0.0)


def nearest_strikes(strikes, underlying_price: float, limit: Optional[int]):
    """Bound combinatorial search to the N strikes closest to the money.
    A full options chain can have 30-40+ strikes per expiry; naive
    all-pairs (let alone all-quadruples for iron condor/butterfly) search
    is O(n^2)/O(n^4) and becomes a real bottleneck (seconds per scan) with
    no practical benefit, since far-OTM/ITM combinations are never the
    economically sensible choice anyway."""
    ordered = sorted(strikes, key=lambda s: abs(s.strike - underlying_price))
    if limit is not None:
        ordered = ordered[:limit]
    return sorted(ordered, key=lambda s: s.strike)


def iter_strike_pairs(expiry: "DeribitOptionExpiryExtended", underlying_price: float = 0.0, limit: Optional[int] = None):
    """Yield every (lower, higher) pair of strikes in ascending order,
    matching solon_stratgey_framework's approach of generating all valid
    combinatorial strike pairs for spreads and letting the scanner rank them.
    When `limit` is set, restricts to the nearest-the-money strikes first."""
    strikes = nearest_strikes(expiry.strikes, underlying_price, limit) if limit else sorted(expiry.strikes, key=lambda s: s.strike)
    for i, lower in enumerate(strikes):
        for higher in strikes[i + 1 :]:
            yield lower, higher


def build_opportunity(
    *,
    strategy_type: StrategyType,
    legs: List[ExecutionLeg],
    ctx: StrategyContext,
) -> Opportunity:
    summary = summarize_payoff(legs)
    premium = net_premium(legs)
    margin = opportunity_margin_estimate(legs, ctx.underlying_price)

    break_even = None
    break_even_lower = None
    break_even_upper = None
    if len(summary.break_evens) == 1:
        break_even = summary.break_evens[0]
    elif len(summary.break_evens) >= 2:
        break_even_lower = summary.break_evens[0]
        break_even_upper = summary.break_evens[-1]

    return Opportunity(
        strategy_type=strategy_type,
        currency=ctx.currency,
        underlying_price=ctx.underlying_price,
        max_profit=summary.max_profit,
        max_loss=summary.max_loss,
        # net_debit/net_credit are a deliberate mutually-exclusive pair - the
        # one that's None (rather than 0) signals "this is the other kind of
        # trade", which is useful, intentional information for a caller
        # filtering on one of them specifically.
        net_debit=premium if premium > 0 else None,
        net_credit=-premium if premium < 0 else None,
        legs=legs,
        break_even=break_even,
        break_even_lower=break_even_lower,
        break_even_upper=break_even_upper,
        max_contracts=max_contracts(legs),
        # Unlike net_debit/net_credit, margin_estimate has no "other side" -
        # 0.0 (a pure-long position needs no margin beyond the premium
        # already paid) is a real, meaningful value, not a missing one.
        # Reporting it as None here would make apply_filters() (which
        # rejects any None field outright) silently exclude every
        # zero-margin opportunity from any margin-based FilterRule.
        margin_estimate=margin,
        risk_reward=safe_rr(summary.max_profit, summary.max_loss),
        expiry_yyyymmdd=ctx.expiry_yyyymmdd,
        remaining_days_to_expiry=ctx.remaining_days_to_expiry,
    )
