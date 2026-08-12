"""
Orchestrates strategy scans across an option chain, then filters/sorts/ranks
the resulting Opportunities - mirroring
solon_stratgey_framework/solon_strategy/scanner.py's FilterRule/SortRule/
apply_filters/apply_sort/apply_top_n/DEFAULT_SORT pattern. Strategies stay
"pure": they return every valid candidate, unranked; all comparison logic
lives here.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, List, Optional, Sequence, Tuple

from engine.models import Opportunity
from engine.strategy_base import Strategy, StrategyConfig, StrategyContext
from engine.types import Moneyness

from Data_Feeder.deribit_chain_models import DeribitOptionChainExtended

ATM_PCT = 0.02
DEEP_PCT = 0.05


def classify_moneyness(underlying_price: float, strike_prices: List[float]) -> Optional[Moneyness]:
    if not strike_prices or underlying_price <= 0:
        return None
    reference = sum(strike_prices) / len(strike_prices)
    distance_pct = (reference - underlying_price) / underlying_price
    abs_pct = abs(distance_pct)
    if abs_pct <= ATM_PCT:
        return Moneyness.ATM
    if distance_pct > 0:
        return Moneyness.DEEP_OTM if abs_pct >= DEEP_PCT else Moneyness.OTM
    return Moneyness.DEEP_ITM if abs_pct >= DEEP_PCT else Moneyness.ITM


@dataclass(frozen=True)
class FilterRule:
    field: str
    op: str  # "gte" | "lte" | "eq" | "in"
    value: Any


@dataclass(frozen=True)
class SortRule:
    field: str
    desc: bool = True
    nulls_last: bool = True


DEFAULT_SORT: Tuple[SortRule, ...] = (
    SortRule("risk_reward", desc=True, nulls_last=True),
    SortRule("max_profit_percent", desc=True, nulls_last=True),
    SortRule("max_contracts", desc=True, nulls_last=True),
)


def _field_value(opp: Opportunity, field: str):
    return getattr(opp, field, None)


def _sortable(value):
    if value is None:
        return None
    if value == "inf":
        return float("inf")
    return value


def apply_filters(opportunities: List[Opportunity], rules: Sequence[FilterRule]) -> List[Opportunity]:
    out = opportunities
    for rule in rules:
        def matches(opp: Opportunity, rule: FilterRule = rule) -> bool:
            value = _sortable(_field_value(opp, rule.field))
            if value is None:
                return False
            if rule.op == "gte":
                return value >= rule.value
            if rule.op == "lte":
                return value <= rule.value
            if rule.op == "eq":
                return value == rule.value
            if rule.op == "in":
                return value in rule.value
            raise ValueError(f"Unknown filter op: {rule.op}")

        out = [o for o in out if matches(o)]
    return out


def apply_sort(opportunities: List[Opportunity], rules: Sequence[SortRule] = DEFAULT_SORT) -> List[Opportunity]:
    def sort_key(opp: Opportunity):
        key = []
        for rule in rules:
            value = _sortable(_field_value(opp, rule.field))
            if value is None:
                # missing values always rank before/after ALL present values,
                # regardless of desc - they aren't "zero", they're unknown
                key.append((1 if rule.nulls_last else -1, 0.0))
            else:
                key.append((0, -value if rule.desc else value))
        return key

    return sorted(opportunities, key=sort_key)


def apply_top_n(opportunities: List[Opportunity], top_n: Optional[int]) -> List[Opportunity]:
    if top_n is None:
        return opportunities
    return opportunities[:top_n]


def scan_expiry(
    strategy: Strategy,
    *,
    ctx: StrategyContext,
    expiry,
    config: StrategyConfig,
) -> List[Opportunity]:
    opportunities = strategy.find_opportunities(ctx=ctx, expiry=expiry, config=config)
    for opp in opportunities:
        opp.moneyness = classify_moneyness(ctx.underlying_price, opp.strike_prices)
    return opportunities


def scan_chain(
    strategy: Strategy,
    chain: "DeribitOptionChainExtended",
    config: StrategyConfig,
    *,
    filters: Sequence[FilterRule] = (),
    sort: Sequence[SortRule] = DEFAULT_SORT,
    top_n: Optional[int] = None,
) -> List[Opportunity]:
    all_opportunities: List[Opportunity] = []
    for expiry in chain.expiries:
        ctx = StrategyContext(
            currency=chain.currency or chain.symbol or "",
            expiry_yyyymmdd=expiry.expiry_yyyymmdd,
            remaining_days_to_expiry=_days_to_expiry(expiry.expiry_yyyymmdd),
            # This expiry's own forward when the feed supplies it, rather than
            # whichever expiry's forward happened to arrive last.
            underlying_price=expiry.forward_price or chain.underlying_price or 0.0,
            index_price=chain.index_price or chain.underlying_price or 0.0,
        )
        all_opportunities.extend(scan_expiry(strategy, ctx=ctx, expiry=expiry, config=config))

    filtered = apply_filters(all_opportunities, filters)
    sorted_opps = apply_sort(filtered, sort)
    return apply_top_n(sorted_opps, top_n)


def _days_to_expiry(expiry_yyyymmdd: str) -> Optional[int]:
    from datetime import date

    try:
        y, m, d = int(expiry_yyyymmdd[:4]), int(expiry_yyyymmdd[4:6]), int(expiry_yyyymmdd[6:8])
        return (date(y, m, d) - date.today()).days
    except (ValueError, IndexError):
        return None
