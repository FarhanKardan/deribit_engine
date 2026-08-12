"""
How an option pays out, and in what.

Deribit lists options under two settlement regimes, and the difference is not
cosmetic - it changes the payoff function itself:

  INVERSE (coin-settled) - BTC-28JUL26-57000-C
      quoted in coin, settles in coin
      call payoff per contract = max(S - K, 0) / S      [coin]
      put  payoff per contract = max(K - S, 0) / S      [coin]

  LINEAR (stablecoin-settled) - BTC_USDC-28JUL26-57000-C
      quoted in USDC, settles in USDC
      call payoff per contract = max(S - K, 0)          [USDC]
      put  payoff per contract = max(K - S, 0)          [USDC]

That `/ S` is the whole story. Under inverse settlement a payoff that is a
fixed number of dollars becomes a *variable* number of coin, so positions
that are textbook risk-free in a linear market are not risk-free in coin
terms. A box spread is the clearest case: it pays exactly (K2 - K1) USDC
under linear settlement - a genuine zero-coupon bond - but (K2 - K1) / S coin
under inverse settlement, which is a fixed USD amount delivered in coin. The
inverse box is therefore a USD financing trade, not a coin-risk-free one, and
anything that treats the two identically is mispricing one of them.

There are no USDT-settled options on Deribit. Checked against the live API:
BTC has 836 coin-settled options and USDC has 2624 linear ones (514 of them
on BTC), while `currency=USDT, kind=option` returns an empty set. USDC is the
stablecoin regime.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Optional


class Settlement(str, Enum):
    INVERSE = "INVERSE"
    """Quoted and settled in the underlying coin (BTC, ETH)."""

    LINEAR = "LINEAR"
    """Quoted and settled in a stablecoin (USDC on Deribit)."""


@dataclass(frozen=True)
class Market:
    """One tradable option market, with everything the engine needs to price,
    size and cost a trade in it.

    `contract_size` and `min_trade_amount` are per-instrument on Deribit and
    differ sharply between regimes - BTC options trade in 0.1-coin steps,
    BTC_USDC options in 0.01 steps - so they are carried rather than assumed.
    """

    base: str                       # BTC, ETH, SOL, ...
    settlement: Settlement
    settlement_currency: str        # BTC / ETH / USDC - what P&L is denominated in
    contract_size: float = 1.0
    min_trade_amount: float = 0.1
    tick_size: float = 0.0001

    @property
    def is_linear(self) -> bool:
        return self.settlement is Settlement.LINEAR

    @property
    def is_inverse(self) -> bool:
        return self.settlement is Settlement.INVERSE

    @property
    def instrument_prefix(self) -> str:
        """How instrument names for this market begin: `BTC-...` for inverse,
        `BTC_USDC-...` for linear."""
        return self.base if self.is_inverse else f"{self.base}_{self.settlement_currency}"

    @property
    def name(self) -> str:
        return self.instrument_prefix

    def __str__(self) -> str:
        return f"{self.name} ({self.settlement.value.lower()}, settles {self.settlement_currency})"


# The markets the engine trades by default. Others exist (SOL_USDC, XRP_USDC,
# ...) and are constructible via `market_for`, but these are the two liquid
# option books on each side of the settlement divide.
BTC_INVERSE = Market("BTC", Settlement.INVERSE, "BTC", 1.0, 0.1, 0.0001)
ETH_INVERSE = Market("ETH", Settlement.INVERSE, "ETH", 1.0, 1.0, 0.0001)
BTC_USDC = Market("BTC", Settlement.LINEAR, "USDC", 1.0, 0.01, 5.0)
ETH_USDC = Market("ETH", Settlement.LINEAR, "USDC", 1.0, 0.1, 0.5)

_KNOWN = {m.name: m for m in (BTC_INVERSE, ETH_INVERSE, BTC_USDC, ETH_USDC)}


def market_for(spec: str) -> Market:
    """Resolve a market from a user-facing string: `BTC`, `ETH`, `BTC_USDC`,
    `ETH_USDC`. Raises on anything unrecognised rather than guessing, since a
    silently-wrong settlement regime would mis-price every position in it."""
    key = spec.strip().upper()
    if key in _KNOWN:
        return _KNOWN[key]
    if key.endswith("_USDT"):
        raise ValueError(
            f"'{spec}': Deribit has no USDT-settled options. Its stablecoin "
            f"options settle in USDC - use '{key[:-5]}_USDC'."
        )
    raise ValueError(
        f"Unknown market '{spec}'. Known: {', '.join(sorted(_KNOWN))}"
    )


def market_from_instrument(row: dict) -> Optional[Market]:
    """Build a Market from a `public/get_instruments` row, so per-instrument
    contract sizes and tick sizes come from the exchange rather than from
    constants that can drift out of date."""
    settlement_currency = (row.get("settlement_currency") or "").upper()
    base = (row.get("base_currency") or "").upper()
    if not settlement_currency or not base:
        return None
    settlement = Settlement.INVERSE if settlement_currency == base else Settlement.LINEAR
    return Market(
        base=base,
        settlement=settlement,
        settlement_currency=settlement_currency,
        contract_size=float(row.get("contract_size") or 1.0),
        min_trade_amount=float(row.get("min_trade_amount") or 0.1),
        tick_size=float(row.get("tick_size") or 0.0001),
    )


# ---- payoff -------------------------------------------------------------


def call_payoff(strike: float, spot: float, settlement: Settlement) -> float:
    """Settlement value of one long call, in the settlement currency."""
    intrinsic = max(spot - strike, 0.0)
    if settlement is Settlement.LINEAR:
        return intrinsic
    if spot <= 0:
        return 0.0
    return intrinsic / spot


def put_payoff(strike: float, spot: float, settlement: Settlement) -> float:
    """Settlement value of one long put, in the settlement currency.

    Under inverse settlement the S -> 0 limit is genuinely unbounded: the
    payoff K/S - 1 grows without limit as the coin approaches zero, which is
    why a short put has unbounded coin loss where its linear counterpart's
    loss is capped at the strike."""
    intrinsic = max(strike - spot, 0.0)
    if settlement is Settlement.LINEAR:
        return intrinsic
    if spot <= 0:
        return float("inf")
    return intrinsic / spot
