"""
Exact multi-leg payoff engine for Deribit's COIN-SETTLED (inverse) options.

This is the one piece of math in the engine that genuinely cannot be copied
from solon_stratgey_framework: TSETMC options settle linearly in Rial
(payoff = max(S-K,0)), so a bull put spread's max loss is simply
"width - net_credit", a fixed number. Deribit options settle in the coin
itself, per Deribit's documented mechanics:

    call settlement value (coin, per 1 contract) = max(S_T - K, 0) / S_T
    put  settlement value (coin, per 1 contract) = max(K - S_T, 0) / S_T

Because of that "/ S_T", multi-leg payoffs are NOT simply additive the way
they are in dollar-settled options - a put credit spread's coin-denominated
loss can grow without bound as price crashes toward zero, even though the
"long" leg is supposed to cap the risk, because the higher-strike short
leg's liability blows up faster than the lower-strike long leg protects it.
Mislabeling that as "defined risk" would be a real correctness bug in a
system meant to size positions and set stop losses.

Rather than hand-deriving 14 separate max-profit/max-loss/break-even
formulas (error-prone, and wrong if copied verbatim from a linear-settlement
framework), this module computes them exactly, generically, for any leg
combination:

  * Each leg's payoff-per-contract, as a function of settlement price S, is
    continuous and PIECEWISE MOBIUS (of the form A + B/S) with its only kink
    at S = strike: calls are non-decreasing in S, puts are non-increasing.
  * A sum of such pieces is therefore itself piecewise-monotonic-in-1/S
    between any two consecutive distinct strikes, with no interior extrema -
    extrema of the combined position can only occur exactly at a strike, or
    in the S->0+ / S->inf limits.
  * So: evaluate the net P&L at every distinct strike plus both limits, and
    the max/min over that finite set (with the two limits classified
    analytically, since one or both can be genuinely unbounded) gives the
    exact max profit / max loss. The same piecewise-affine-in-1/S structure
    lets break-even points be solved for exactly, interval by interval.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import List, Optional, Tuple

from engine.models import ExecutionLeg
from engine.settlement import Settlement
from engine.types import InstrumentType, NumberOrInf, Side

_EPS = 1e-12


def _sign(leg: ExecutionLeg) -> float:
    return 1.0 if leg.side == Side.BUY else -1.0


def net_premium(legs: List[ExecutionLeg]) -> float:
    """Positive = net debit paid, negative = net credit received (coin, per 1 contract)."""
    return sum(leg.execution_price if leg.side == Side.BUY else -leg.execution_price for leg in legs)


def _leg_intrinsic_fraction(
    leg: ExecutionLeg, s: float, settlement: Settlement = Settlement.INVERSE
) -> float:
    """One leg's settlement value, in the settlement currency, per contract."""
    if settlement is Settlement.LINEAR:
        if leg.leg_type == InstrumentType.CALL:
            return max(s - leg.strike, 0.0)
        return max(leg.strike - s, 0.0)
    if s <= 0:
        return float("inf") if leg.leg_type == InstrumentType.PUT else 0.0
    if leg.leg_type == InstrumentType.CALL:
        return max(1.0 - leg.strike / s, 0.0)
    return max(leg.strike / s - 1.0, 0.0)


def gross_payoff_at(
    legs: List[ExecutionLeg], s: float, settlement: Settlement = Settlement.INVERSE
) -> float:
    """Sum of signed per-contract settlement payoffs at settlement price s, before premium."""
    return sum(_sign(leg) * _leg_intrinsic_fraction(leg, s, settlement) for leg in legs)


def pnl_at(
    legs: List[ExecutionLeg], s: float, settlement: Settlement = Settlement.INVERSE
) -> float:
    """Net P&L per 1 contract at settlement price s, after the premium already paid/received."""
    return gross_payoff_at(legs, s, settlement) - net_premium(legs)


def _zero_limit_classification(
    legs: List[ExecutionLeg], settlement: Settlement = Settlement.INVERSE
) -> Tuple[Optional[str], float]:
    """As S->0+: calls contribute 0 (intrinsic fraction -> 0), puts dominate.
    coefficient C = sum(sign_i * K_i) over put legs decides the direction;
    C == 0 means the 1/S terms cancel and the limit is the finite value
    -sum(sign_i) over put legs. Returns ('+inf'|'-inf', None) or (None, finite_gross)."""
    put_legs = [leg for leg in legs if leg.leg_type == InstrumentType.PUT]
    if settlement is Settlement.LINEAR:
        # No 1/S term at all: a linear put is worth at most its strike, so the
        # S -> 0 limit is the finite sum of signed strikes. This is precisely
        # why a linear short put has bounded loss where its inverse twin does
        # not.
        return None, sum(_sign(leg) * leg.strike for leg in put_legs)
    coefficient = sum(_sign(leg) * leg.strike for leg in put_legs)
    if coefficient > _EPS:
        return "+inf", 0.0
    if coefficient < -_EPS:
        return "-inf", 0.0
    finite_gross = -sum(_sign(leg) for leg in put_legs)
    return None, finite_gross


def _infinity_limit_gross(
    legs: List[ExecutionLeg], settlement: Settlement = Settlement.INVERSE
) -> Optional[float]:
    """As S->inf.

    Inverse: a call's payoff fraction tends to 1, so the limit is the signed
    count of call legs - finite. Linear: a call's payoff is S - K, which grows
    without bound, so the limit is genuinely infinite unless the call legs net
    to flat. None signals "unbounded in the direction of the net call sign"."""
    call_legs = [leg for leg in legs if leg.leg_type == InstrumentType.CALL]
    if settlement is Settlement.INVERSE:
        return sum(_sign(leg) for leg in call_legs)
    net_calls = sum(_sign(leg) for leg in call_legs)
    if abs(net_calls) < _EPS:
        # Calls cancel; the surviving constant is -sum(sign*K) over calls.
        return -sum(_sign(leg) * leg.strike for leg in call_legs)
    return None


@dataclass(frozen=True)
class PayoffSummary:
    max_profit: NumberOrInf
    max_loss: NumberOrInf  # positive number, or "inf"
    break_evens: List[float]


def summarize_payoff(
    legs: List[ExecutionLeg], settlement: Settlement = Settlement.INVERSE
) -> PayoffSummary:
    if not legs:
        return PayoffSummary(max_profit=0.0, max_loss=0.0, break_evens=[])

    premium = net_premium(legs)
    strikes = sorted({leg.strike for leg in legs})

    zero_class, zero_finite_gross = _zero_limit_classification(legs, settlement)
    inf_gross = _infinity_limit_gross(legs, settlement)

    candidates: List[float] = [gross - premium for gross in ((zero_finite_gross,) if zero_class is None else ())]
    if inf_gross is not None:
        candidates.append(inf_gross - premium)
    for k in strikes:
        candidates.append(pnl_at(legs, k, settlement))

    # Unbounded upside (linear net-long calls) or downside (linear net-short
    # calls) at the S -> inf end.
    inf_class: Optional[str] = None
    if inf_gross is None:
        net_calls = sum(_sign(leg) for leg in legs if leg.leg_type == InstrumentType.CALL)
        inf_class = "+inf" if net_calls > 0 else "-inf"

    if zero_class == "+inf" or inf_class == "+inf":
        max_profit: NumberOrInf = "inf"
        max_loss: NumberOrInf = "inf" if (zero_class == "-inf" or inf_class == "-inf") else -min(candidates)
    elif zero_class == "-inf" or inf_class == "-inf":
        max_profit = max(candidates)
        max_loss = "inf"
    else:
        max_profit = max(candidates)
        max_loss = -min(candidates)

    if isinstance(max_loss, float) and max_loss < 0:
        max_loss = 0.0  # guaranteed-profit combination (e.g. arbitrage/box); no downside candidate exceeded premium

    break_evens = _find_break_evens(legs, strikes, settlement)
    return PayoffSummary(max_profit=max_profit, max_loss=max_loss, break_evens=break_evens)


def _find_break_evens(
    legs: List[ExecutionLeg], strikes: List[float], settlement: Settlement = Settlement.INVERSE
) -> List[float]:
    # Build ordered breakpoints, then within each consecutive pair solve
    # pnl(S) = A + B/S = 0 exactly using two interior sample points (pnl is
    # affine in 1/S on any open interval between consecutive strikes).
    xs = [0.0] + strikes + [float("inf")]
    evens: List[float] = []

    for lo, hi in zip(xs[:-1], xs[1:], strict=False):
        if hi - lo < _EPS:
            continue
        s1 = lo * 1.25 if lo > 0 else (hi * 0.5 if hi != float("inf") else max(strikes, default=1.0) * 0.5)
        s2 = hi * 0.8 if hi != float("inf") else (lo * 4.0 if lo > 0 else max(strikes, default=1.0) * 4.0)
        if s1 <= 0:
            s1 = (hi if hi != float("inf") else max(strikes, default=1.0)) * 0.1
        if s2 <= s1:
            s2 = s1 * 2.0

        y1 = pnl_at(legs, s1, settlement)
        y2 = pnl_at(legs, s2, settlement)

        # Inverse P&L is affine in 1/S; linear P&L is affine in S. Solving in
        # the wrong variable finds roots that are not there.
        x1, x2 = (s1, s2) if settlement is Settlement.LINEAR else (1.0 / s1, 1.0 / s2)
        if abs(x1 - x2) < _EPS:
            continue
        b = (y1 - y2) / (x1 - x2)
        a = y1 - b * x1
        if abs(b) < _EPS:
            continue
        x0 = -a / b
        if x0 <= 0:
            continue
        s0 = x0 if settlement is Settlement.LINEAR else 1.0 / x0
        if lo < s0 < hi:
            if not any(abs(s0 - e) < max(1e-6, s0 * 1e-6) for e in evens):
                evens.append(round(s0, 6))

    return sorted(evens)
