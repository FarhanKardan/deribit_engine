"""
Deribit-specific extensions of the Solon generic option-chain models.

The Solon ecosystem (see solon_stratgey_framework/solon_strategy/generic_reader.py)
defines a reader-agnostic schema so every data source (TSETMC, Deribit, ...) can be
consumed through the same shape: OptionChainGeneric -> OptionExpiryGeneric ->
OptionStrikeGeneric -> OrderbookGeneric -> OrderbookLevelGeneric.

That shared schema stores prices/quantities as Optional[int], which matches
TSETMC's Rial-denominated integers. Deribit quotes option premiums in the
underlying coin (e.g. 0.045 BTC) and also exposes IV/greeks that the generic
model has no fields for. To stay compatible with the shared schema *without
modifying it* (it is owned by solon_stratgey_framework), we:

  1. Populate the generic int fields (puts_bid/ask, calls_bid/ask) with the
     USD-equivalent premium (coin price * underlying index price), rounded to
     the nearest integer, so the value is meaningful and comparable across
     readers the same way TSETMC's integer Rial prices are.
  2. Subclass the generic models to add Deribit-native, full-precision fields
     (raw coin price, mark price, IV, greeks, open interest, volume) so no
     information is lost. A DeribitOptionStrikeExtended IS-A OptionStrikeGeneric.
"""

from __future__ import annotations

import os
import sys
from typing import Optional

_STRATEGY_FRAMEWORK_PATH = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "solon_stratgey_framework")
)
if _STRATEGY_FRAMEWORK_PATH not in sys.path and os.path.isdir(_STRATEGY_FRAMEWORK_PATH):
    sys.path.append(_STRATEGY_FRAMEWORK_PATH)

from solon_strategy.generic_reader import (
    OptionChainGeneric,
    OptionExpiryGeneric,
    OptionStrikeGeneric,
)


class DeribitOptionStrikeExtended(OptionStrikeGeneric):
    """OptionStrikeGeneric + Deribit-native precision fields (coin prices, IV, greeks)."""

    puts_bid_coin: Optional[float] = None
    puts_ask_coin: Optional[float] = None
    calls_bid_coin: Optional[float] = None
    calls_ask_coin: Optional[float] = None

    puts_bid_amount: Optional[float] = None
    puts_ask_amount: Optional[float] = None
    calls_bid_amount: Optional[float] = None
    calls_ask_amount: Optional[float] = None

    puts_mark_price_coin: Optional[float] = None
    calls_mark_price_coin: Optional[float] = None

    puts_mark_iv: Optional[float] = None
    calls_mark_iv: Optional[float] = None
    puts_bid_iv: Optional[float] = None
    puts_ask_iv: Optional[float] = None
    calls_bid_iv: Optional[float] = None
    calls_ask_iv: Optional[float] = None

    puts_delta: Optional[float] = None
    puts_gamma: Optional[float] = None
    puts_vega: Optional[float] = None
    puts_theta: Optional[float] = None
    puts_rho: Optional[float] = None

    calls_delta: Optional[float] = None
    calls_gamma: Optional[float] = None
    calls_vega: Optional[float] = None
    calls_theta: Optional[float] = None
    calls_rho: Optional[float] = None

    underlying_price: Optional[float] = None
    last_update_timestamp_ms: Optional[int] = None


class DeribitOptionExpiryExtended(OptionExpiryGeneric):
    strikes: list[DeribitOptionStrikeExtended] = []


class DeribitOptionChainExtended(OptionChainGeneric):
    """OptionChainGeneric for a Deribit currency (e.g. BTC, ETH), realtime-fed."""

    expiries: list[DeribitOptionExpiryExtended] = []
    underlying_price: Optional[float] = None
    currency: Optional[str] = None
    last_update_timestamp_ms: Optional[int] = None
