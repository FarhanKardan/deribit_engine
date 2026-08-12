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

from engine.fees import DEFAULT_SCHEDULE, FeeSchedule, legs_round_trip_fee
from engine.margin import opportunity_margin_estimate
from engine.models import ExecutionLeg, Opportunity
from engine.payoff import net_premium, summarize_payoff
from engine.settlement import BTC_INVERSE, Market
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
    """The FORWARD for this expiry - correct for pricing this expiry's
    options."""

    index_price: float = 0.0
    """Spot. Needed wherever a coin amount has to be turned into dollars
    *today*, which the forward would overstate by the cost of carry. Defaults
    to 0.0 so existing callers keep working; `spot` falls back to the forward
    in that case."""

    @property
    def spot(self) -> float:
        return self.index_price or self.underlying_price


@dataclass(frozen=True)
class StrategyConfig:
    min_required_volume: float = 0.1
    day_count: int = 365
    contract_size: float = 1.0
    max_bid_ask_spread_pct: Optional[float] = 0.5  # skip legs quoted wider than 50% of mid, if set
    max_strikes_per_side: Optional[int] = 10  # bound multi-leg combinatorics to N strikes nearest the money

    max_wing_strikes: Optional[int] = 4
    """How far apart the two strikes of a wing may sit, in strike steps.

    Four-legged strategies are O(n^4) in strikes without this. On the live BTC
    chain, 10 strikes a side produced 15,217 iron condors per scan taking
    1.0s - all of it on the event loop, on a 2s cycle, to pick the 3 the
    engine actually trades.

    It is not only a speed knob. A condor whose wings are eight strikes wide is
    a different, far riskier trade than one two strikes wide, and ranking them
    against each other on max_profit systematically favours the widest - which
    is also the one with the most to lose. None removes the bound."""

    market: Market = BTC_INVERSE
    """Which settlement regime the quotes are in. Everything downstream -
    payoff, margin, fees, P&L denomination - keys off this."""

    fee_schedule: FeeSchedule = DEFAULT_SCHEDULE

    # Rate structures (box, conversion) are judged on the USD interest rate
    # they imply, never on raw profit - see engine/financing.py for why a
    # profit filter marks 210 live boxes as arbitrage when none exist.
    min_lend_apy: float = 0.06
    """Only lend USD (long box, conversion) above this rate. Set with a real
    money-market rate in mind: the best box on the live BTC chain implies
    2.4%, so a threshold below prevailing rates will trade constantly for a
    return worse than leaving the cash alone."""

    max_borrow_apy: float = 0.02
    """Only borrow USD (short box, reversal) below this rate."""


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


class LegCache:
    """Memoizes leg construction across one expiry scan.

    Multi-leg strategies rebuild the same legs over and over: an iron condor
    over 10 strikes a side evaluates ~2000 combinations per expiry, but there
    are only ~40 distinct (strike, type, side) legs among them. Measured on the
    live BTC chain that was 61,000 calls to mk_option_leg - and since
    ExecutionLeg is a pydantic model, 61,000 schema validations - to produce 40
    distinct objects.

    Legs are immutable value objects built from one chain snapshot, so sharing
    an instance between combinations is safe; the cache lives for one
    find_opportunities() call and is discarded with the snapshot.

    Rejections are cached too. A leg with no bid is no-bid for every
    combination that wants it, and re-deriving that (and re-raising) thousands
    of times is the same waste in the other direction."""

    __slots__ = ("_config", "_hits", "_misses", "_cache")

    def __init__(self, config: "StrategyConfig"):
        self._config = config
        self._cache: dict = {}
        self._hits = 0
        self._misses = 0

    def get(self, strike, leg_type: InstrumentType, side: Side) -> ExecutionLeg:
        key = (id(strike), leg_type, side)
        cached = self._cache.get(key)
        if cached is not None:
            self._hits += 1
            if isinstance(cached, LegNotExecutable):
                raise cached
            return cached
        self._misses += 1
        try:
            leg = mk_option_leg(strike=strike, leg_type=leg_type, side=side, config=self._config)
        except LegNotExecutable as exc:
            self._cache[key] = exc
            raise
        self._cache[key] = leg
        return leg

    @property
    def stats(self) -> tuple:
        return self._hits, self._misses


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
    config: Optional[StrategyConfig] = None,
    implied_apy: Optional[float] = None,
) -> Opportunity:
    config = config or StrategyConfig()
    summary = summarize_payoff(legs, config.market.settlement)
    premium = net_premium(legs)
    margin = opportunity_margin_estimate(legs, ctx.underlying_price)

    # Round-trip commission for one contract, in the settlement currency.
    # Carried on every opportunity - not just the arbitrage ones - because a
    # max_profit quoted gross of fees overstates every strategy, and on the
    # cheap far-OTM legs the directional strategies favour, the 12.5% cap
    # means fees are a real fraction of the premium collected.
    fees = legs_round_trip_fee(
        legs,
        market=config.market,
        index_price=ctx.underlying_price,
        contracts=1.0,
        schedule=config.fee_schedule,
    )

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
        fees_estimate=fees,
        settlement=config.market.settlement.value,
        settlement_currency=config.market.settlement_currency,
        implied_apy=implied_apy,
    )
