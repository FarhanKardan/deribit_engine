"""
Reader-agnostic option-chain schema.

Vendored from the Solon ecosystem's `solon_strategy/generic_reader.py` so this
repo builds and runs standalone - no sibling checkout, no sys.path juggling.
Only the classes this engine actually consumes are carried over:

    OptionChainGeneric -> OptionExpiryGeneric -> OptionStrikeGeneric
                                                     -> OrderbookGeneric
                                                          -> OrderbookLevelGeneric

The upstream module also defines `InstrumentStateGeneric` and
`UnderlyingSnapshotGeneric`; nothing here reads them, so they are omitted.

Field shapes are kept byte-for-byte identical to upstream on purpose. The
integer price/quantity fields match TSETMC's Rial-denominated integers - that
is the whole point of the shared schema, and Deribit's coin-denominated
full-precision values live on the subclasses in `deribit_chain_models.py`
rather than changing anything here. If upstream's schema changes, this file
has to be re-synced by hand.
"""

from __future__ import annotations

from typing import List, Optional

from pydantic import BaseModel, Field


class OrderbookLevelGeneric(BaseModel):
    """Single depth row (bid/ask side) normalized from provider bestLimits."""

    rank: Optional[int] = Field(default=None, description="1-based depth level")
    bid_quantity: Optional[int] = None
    bid_order_count: Optional[int] = None
    bid_price: Optional[int] = None
    ask_price: Optional[int] = None
    ask_order_count: Optional[int] = None
    ask_quantity: Optional[int] = None
    title: Optional[str] = None
    ins_code: Optional[str] = None


class OrderbookGeneric(BaseModel):
    last_fetched_timestamp: Optional[int] = None
    last_fetched_datetime: Optional[str] = None
    last_changed_timestamp: Optional[int] = None
    last_changed_datetime: Optional[str] = None
    levels: List[OrderbookLevelGeneric] = Field(default_factory=list)


class OptionStrikeGeneric(BaseModel):
    strike: float
    puts_contract_name: Optional[str] = None
    calls_contract_name: Optional[str] = None
    puts_open_interests: Optional[int] = None
    calls_open_interests: Optional[int] = None
    puts_volume: Optional[int] = None
    calls_volume: Optional[int] = None
    puts_ins_code: Optional[str] = None
    calls_ins_code: Optional[str] = None
    puts_bid: Optional[int] = None
    puts_ask: Optional[int] = None
    calls_bid: Optional[int] = None
    calls_ask: Optional[int] = None
    put_orderbook: Optional[OrderbookGeneric] = None
    call_orderbook: Optional[OrderbookGeneric] = None


class OptionExpiryGeneric(BaseModel):
    expiry_yyyymmdd: str
    strikes: List[OptionStrikeGeneric] = Field(default_factory=list)


class OptionChainGeneric(BaseModel):
    """Normalized option chain for one underlying symbol."""

    symbol: Optional[str] = None
    expiries: List[OptionExpiryGeneric] = Field(default_factory=list)
