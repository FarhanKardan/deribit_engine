"""
Deribit-specific extensions of the Solon generic option-chain models.

`Data_Feeder/generic_reader.py` (vendored from the Solon ecosystem) defines a
reader-agnostic schema so every data source (TSETMC, Deribit, ...) can be
consumed through the same shape: OptionChainGeneric -> OptionExpiryGeneric ->
OptionStrikeGeneric -> OrderbookGeneric -> OrderbookLevelGeneric.

That shared schema stores prices/quantities as Optional[int], which matches
TSETMC's Rial-denominated integers. Deribit quotes option premiums in the
underlying coin (e.g. 0.045 BTC) and also exposes IV/greeks that the generic
model has no fields for. To stay compatible with the shared schema *without
modifying it* (it mirrors a schema owned upstream), we:

  1. Populate the generic int fields (puts_bid/ask, calls_bid/ask) with the
     USD-equivalent premium (coin price * underlying index price), rounded to
     the nearest integer, so the value is meaningful and comparable across
     readers the same way TSETMC's integer Rial prices are.
  2. Subclass the generic models to add Deribit-native, full-precision fields
     (raw coin price, mark price, IV, greeks, open interest, volume) so no
     information is lost. A DeribitOptionStrikeExtended IS-A OptionStrikeGeneric.
"""

from __future__ import annotations

from typing import Optional

from Data_Feeder.generic_reader import (
    OptionChainGeneric,
    OptionExpiryGeneric,
    OptionStrikeGeneric,
    OrderbookGeneric,
    OrderbookLevelGeneric,
)


class DeribitOrderbookLevelExtended(OrderbookLevelGeneric):
    """OrderbookLevelGeneric + full-precision Deribit values.

    The inherited `bid_price`/`ask_price` are Optional[int] because the shared
    schema models Rial-denominated integers. A Deribit premium is a sub-1 coin
    float (0.0026 BTC), which rounds to 0 as an int - so those fields carry the
    USD-equivalent price, exactly the same convention as the strike-level
    `calls_bid`/`puts_bid`. The coin-denominated truth lives here.
    """

    bid_price_coin: Optional[float] = None
    ask_price_coin: Optional[float] = None
    bid_amount: Optional[float] = None
    ask_amount: Optional[float] = None


class DeribitOrderbookExtended(OrderbookGeneric):
    """OrderbookGeneric whose levels carry Deribit's full precision.

    Realtime chains fill exactly one level (rank 1) from the ticker channel's
    best bid/ask - Deribit's `book.*` depth channels are not subscribed, so
    this is top-of-book, not a full ladder.
    """

    levels: list[DeribitOrderbookLevelExtended] = []


class DeribitOptionStrikeExtended(OptionStrikeGeneric):
    """OptionStrikeGeneric + Deribit-native precision fields (coin prices, IV, greeks)."""

    put_orderbook: Optional[DeribitOrderbookExtended] = None
    call_orderbook: Optional[DeribitOrderbookExtended] = None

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

    forward_price: Optional[float] = None
    """The underlying's forward price for THIS expiry - what Deribit reports
    as `underlying_price` on the option tickers. It is the right price for
    valuing this expiry's options, and the wrong one for converting a
    present-day coin amount into dollars (see the chain's `index_price`)."""


class DeribitOptionChainExtended(OptionChainGeneric):
    """OptionChainGeneric for a Deribit currency (e.g. BTC, ETH), realtime-fed."""

    expiries: list[DeribitOptionExpiryExtended] = []
    underlying_price: Optional[float] = None
    """Kept for compatibility, but be careful: this is whichever expiry's
    FORWARD arrived most recently, not spot. Prefer `index_price` for
    anything that means "what is a coin worth right now"."""

    index_price: Optional[float] = None
    """Spot. Deribit's `index_price`, identical across expiries and equal to
    public/get_index_price.

    The distinction matters more than it looks. Forwards run above spot by the
    cost of carry - measured live, +0.05% at 5 days and +1.79% at 5 months -
    and because `underlying_price` was taken from whichever ticker landed
    last, the chain's notion of "the price" silently jumped between expiries.
    Valuing a box's coin credit at a 5-month forward instead of spot turned a
    +101% implied borrow rate into -5%, i.e. turned expensive borrowing into
    an apparent arbitrage."""

    currency: Optional[str] = None
    last_update_timestamp_ms: Optional[int] = None
