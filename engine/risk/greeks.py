"""
Portfolio-level greek aggregation.

Greeks are read live off the current chain rather than stored at entry: an
option's delta is a function of spot, time and vol, so the delta a position
had when it was opened tells you almost nothing about the exposure you are
carrying now. That is the whole point of the aggregate - it has to be
current to be worth checking.

Sign convention: a BUY leg contributes +greek, a SELL leg -greek. So a short
put (SELL, leg delta negative) contributes *positive* net delta, which is
correct - selling puts is a bullish, long-delta position.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, List, Optional

from engine.types import InstrumentType, Side


@dataclass(frozen=True)
class PortfolioGreeks:
    delta: float = 0.0
    gamma: float = 0.0
    vega: float = 0.0
    theta: float = 0.0

    legs_priced: int = 0
    legs_unpriced: int = 0
    """A leg whose strike is no longer quoted on the chain cannot be valued.
    Rather than silently treating it as zero exposure, it is counted here so
    callers can tell 'flat' apart from 'unknown' - the monitoring layer
    surfaces this, and a book with unpriced legs is reported as degraded
    rather than clean."""

    @property
    def is_complete(self) -> bool:
        return self.legs_unpriced == 0

    def as_dict(self) -> dict:
        return {
            "delta": round(self.delta, 6),
            "gamma": round(self.gamma, 8),
            "vega": round(self.vega, 6),
            "theta": round(self.theta, 6),
            "legs_priced": self.legs_priced,
            "legs_unpriced": self.legs_unpriced,
        }


def _strike_lookup(chain, expiry_yyyymmdd: str) -> dict:
    for expiry in chain.expiries:
        if expiry.expiry_yyyymmdd == expiry_yyyymmdd:
            return {s.strike: s for s in expiry.strikes}
    return {}


def compute_portfolio_greeks(positions: Iterable, chain) -> PortfolioGreeks:
    """Aggregate signed, contract-weighted greeks across every open position."""
    delta = gamma = vega = theta = 0.0
    priced = unpriced = 0

    lookups: dict = {}
    for position in positions:
        expiry = position.expiry_yyyymmdd
        if expiry not in lookups:
            lookups[expiry] = _strike_lookup(chain, expiry)
        strikes = lookups[expiry]

        for leg in position.legs:
            strike = strikes.get(leg.strike)
            if strike is None:
                unpriced += 1
                continue

            is_call = leg.leg_type == InstrumentType.CALL.value
            leg_delta = strike.calls_delta if is_call else strike.puts_delta
            if leg_delta is None:
                unpriced += 1
                continue

            sign = 1.0 if leg.side == Side.BUY.value else -1.0
            weight = sign * leg.volume

            delta += weight * leg_delta
            gamma += weight * ((strike.calls_gamma if is_call else strike.puts_gamma) or 0.0)
            vega += weight * ((strike.calls_vega if is_call else strike.puts_vega) or 0.0)
            theta += weight * ((strike.calls_theta if is_call else strike.puts_theta) or 0.0)
            priced += 1

    return PortfolioGreeks(
        delta=delta, gamma=gamma, vega=vega, theta=theta, legs_priced=priced, legs_unpriced=unpriced
    )


def opportunity_greeks(opportunity, contracts: float = 1.0) -> PortfolioGreeks:
    """Greeks a candidate would add if opened at `contracts` size. Uses the
    greeks captured on the opportunity's legs, which came from the same chain
    snapshot the candidate was priced against."""
    delta = gamma = vega = theta = 0.0
    priced = unpriced = 0
    for leg in opportunity.legs:
        if leg.delta is None:
            unpriced += 1
            continue
        sign = 1.0 if leg.side == Side.BUY else -1.0
        delta += sign * contracts * leg.delta
        priced += 1
    return PortfolioGreeks(
        delta=delta, gamma=gamma, vega=vega, theta=theta, legs_priced=priced, legs_unpriced=unpriced
    )
