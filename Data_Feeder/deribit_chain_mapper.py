"""
Mapper: raw Deribit REST/websocket payloads -> DeribitOptionChainExtended
(the Solon generic option-chain schema, extended - see deribit_chain_models.py).

Mirrors the pattern used by tsemc_Engine/services/reader_response_mappers.py:
pure functions, no I/O, one mapper per payload shape.
"""

from __future__ import annotations

import os
import sys
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.append(_REPO_ROOT)

# Package path, not a bare sibling import - see the note in
# deribit_realtime_feeder.py about double-loading the same file.
from Data_Feeder.deribit_chain_models import (
    DeribitOptionChainExtended,
    DeribitOptionExpiryExtended,
    DeribitOptionStrikeExtended,
    DeribitOrderbookExtended,
    DeribitOrderbookLevelExtended,
)


def _as_int(v: Any) -> Optional[int]:
    if v is None:
        return None
    try:
        return int(round(float(v)))
    except (TypeError, ValueError):
        return None


def _as_float(v: Any) -> Optional[float]:
    if v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def expiry_ms_to_yyyymmdd(expiration_timestamp_ms: Any) -> Optional[str]:
    ts = _as_float(expiration_timestamp_ms)
    if ts is None:
        return None
    dt = datetime.fromtimestamp(ts / 1000, tz=timezone.utc)
    return dt.strftime("%Y%m%d")


def parse_instrument_name(instrument_name: str) -> Optional[Dict[str, Any]]:
    """'BTC-27DEC24-50000-C' -> {currency, expiry_label, strike, option_type}."""
    parts = instrument_name.split("-")
    if len(parts) != 4:
        return None
    currency, expiry_label, strike_str, cp = parts
    try:
        strike = float(strike_str)
    except ValueError:
        return None
    option_type = "call" if cp.upper() == "C" else "put" if cp.upper() == "P" else None
    if option_type is None:
        return None
    return {
        "currency": currency,
        "expiry_label": expiry_label,
        "strike": strike,
        "option_type": option_type,
    }


def _top_of_book(side: Dict[str, Any]) -> Optional[DeribitOrderbookExtended]:
    """Top-of-book (rank 1) for one option, both sides on a single depth row.

    `bid_price`/`ask_price` are the shared schema's Optional[int], so they get
    the USD-equivalent price already computed for the strike-level fields -
    passing the raw coin premium through int() would round 0.0026 BTC to 0.
    Coin prices and fractional contract amounts are preserved alongside on the
    Deribit-extended fields.
    """
    bid_coin = side.get("bid_coin")
    ask_coin = side.get("ask_coin")
    if bid_coin is None and ask_coin is None:
        return None

    bid_amount = side.get("best_bid_amount")
    ask_amount = side.get("best_ask_amount")
    level = DeribitOrderbookLevelExtended(
        rank=1,
        ins_code=side.get("ins_code"),
        title=side.get("contract_name"),
        bid_price=side.get("bid_usd"),
        bid_quantity=_as_int(bid_amount),
        ask_price=side.get("ask_usd"),
        ask_quantity=_as_int(ask_amount),
        bid_price_coin=bid_coin,
        ask_price_coin=ask_coin,
        bid_amount=bid_amount,
        ask_amount=ask_amount,
    )
    return DeribitOrderbookExtended(
        last_fetched_timestamp=side.get("timestamp_ms"),
        last_changed_timestamp=side.get("timestamp_ms"),
        levels=[level],
    )


class InstrumentMeta:
    __slots__ = ("instrument_name", "currency", "strike", "option_type", "expiry_yyyymmdd")

    def __init__(self, instrument_name: str, currency: str, strike: float, option_type: str, expiry_yyyymmdd: str):
        self.instrument_name = instrument_name
        self.currency = currency
        self.strike = strike
        self.option_type = option_type
        self.expiry_yyyymmdd = expiry_yyyymmdd


def build_instrument_index(raw_instruments: List[Dict[str, Any]]) -> Dict[str, InstrumentMeta]:
    """REST `get_instruments` rows -> {instrument_name: InstrumentMeta} skeleton."""
    index: Dict[str, InstrumentMeta] = {}
    for row in raw_instruments or []:
        name = row.get("instrument_name")
        strike = _as_float(row.get("strike"))
        option_type = row.get("option_type")
        expiry = expiry_ms_to_yyyymmdd(row.get("expiration_timestamp"))
        if not name or strike is None or option_type not in ("call", "put") or not expiry:
            continue
        index[name] = InstrumentMeta(name, row.get("base_currency") or "", strike, option_type, expiry)
    return index


def apply_ticker_update(
    strike_state: Dict[str, Dict[str, Any]],
    meta: InstrumentMeta,
    ticker: Dict[str, Any],
) -> None:
    """Mutates strike_state[expiry][strike]['call'|'put'] = latest raw ticker + meta."""
    expiry_bucket = strike_state.setdefault(meta.expiry_yyyymmdd, {})
    strike_bucket = expiry_bucket.setdefault(meta.strike, {})
    strike_bucket[meta.option_type] = {"meta": meta, "ticker": ticker}


def _map_side(side: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Extract the fields we need from one side's {'meta', 'ticker'} bundle."""
    if side is None:
        return {}
    meta: InstrumentMeta = side["meta"]
    ticker: Dict[str, Any] = side["ticker"]
    underlying_price = _as_float(ticker.get("underlying_price"))
    index_price = _as_float(ticker.get("index_price"))
    greeks = ticker.get("greeks") or {}
    ts_ms = ticker.get("timestamp")

    bid_coin = _as_float(ticker.get("best_bid_price"))
    ask_coin = _as_float(ticker.get("best_ask_price"))
    mark_coin = _as_float(ticker.get("mark_price"))

    bid_usd = bid_coin * underlying_price if bid_coin is not None and underlying_price else None
    ask_usd = ask_coin * underlying_price if ask_coin is not None and underlying_price else None

    stats_volume = (ticker.get("stats") or {}).get("volume")
    volume = stats_volume if stats_volume is not None else ticker.get("volume")

    return {
        "contract_name": meta.instrument_name,
        "ins_code": meta.instrument_name,
        "open_interest": _as_int(ticker.get("open_interest")),
        "volume": _as_int(volume),
        "bid_usd": _as_int(bid_usd),
        "ask_usd": _as_int(ask_usd),
        "bid_coin": bid_coin,
        "ask_coin": ask_coin,
        "mark_coin": mark_coin,
        "mark_iv": _as_float(ticker.get("mark_iv")),
        "bid_iv": _as_float(ticker.get("bid_iv")),
        "ask_iv": _as_float(ticker.get("ask_iv")),
        "delta": _as_float(greeks.get("delta")),
        "gamma": _as_float(greeks.get("gamma")),
        "vega": _as_float(greeks.get("vega")),
        "theta": _as_float(greeks.get("theta")),
        "rho": _as_float(greeks.get("rho")),
        "underlying_price": underlying_price,
        "index_price": index_price,
        "timestamp_ms": ts_ms,
        "best_bid_amount": _as_float(ticker.get("best_bid_amount")),
        "best_ask_amount": _as_float(ticker.get("best_ask_amount")),
    }


def build_option_chain(
    currency: str,
    strike_state: Dict[str, Dict[str, Dict[str, Any]]],
) -> DeribitOptionChainExtended:
    """Assemble the current in-memory strike_state into a DeribitOptionChainExtended snapshot."""
    expiries: List[DeribitOptionExpiryExtended] = []
    latest_underlying_price: Optional[float] = None
    latest_index_price: Optional[float] = None
    latest_ts: Optional[int] = None

    for expiry_key in sorted(strike_state.keys()):
        strikes_bucket = strike_state[expiry_key]
        strikes: List[DeribitOptionStrikeExtended] = []
        for strike_val in sorted(strikes_bucket.keys()):
            sides = strikes_bucket[strike_val]
            call = _map_side(sides.get("call"))
            put = _map_side(sides.get("put"))

            for side_data in (call, put):
                if side_data.get("underlying_price") is not None:
                    latest_underlying_price = side_data["underlying_price"]
                if side_data.get("index_price") is not None:
                    latest_index_price = side_data["index_price"]
                if side_data.get("timestamp_ms") is not None:
                    latest_ts = side_data["timestamp_ms"]

            call_ob = _top_of_book(call) if call else None
            put_ob = _top_of_book(put) if put else None

            strikes.append(
                DeribitOptionStrikeExtended(
                    strike=strike_val,
                    calls_contract_name=call.get("contract_name"),
                    puts_contract_name=put.get("contract_name"),
                    calls_ins_code=call.get("ins_code"),
                    puts_ins_code=put.get("ins_code"),
                    calls_open_interests=call.get("open_interest"),
                    puts_open_interests=put.get("open_interest"),
                    calls_volume=call.get("volume"),
                    puts_volume=put.get("volume"),
                    calls_bid=call.get("bid_usd"),
                    calls_ask=call.get("ask_usd"),
                    puts_bid=put.get("bid_usd"),
                    puts_ask=put.get("ask_usd"),
                    call_orderbook=call_ob,
                    put_orderbook=put_ob,
                    calls_bid_coin=call.get("bid_coin"),
                    calls_ask_coin=call.get("ask_coin"),
                    puts_bid_coin=put.get("bid_coin"),
                    puts_ask_coin=put.get("ask_coin"),
                    calls_bid_amount=call.get("best_bid_amount"),
                    calls_ask_amount=call.get("best_ask_amount"),
                    puts_bid_amount=put.get("best_bid_amount"),
                    puts_ask_amount=put.get("best_ask_amount"),
                    calls_mark_price_coin=call.get("mark_coin"),
                    puts_mark_price_coin=put.get("mark_coin"),
                    calls_mark_iv=call.get("mark_iv"),
                    puts_mark_iv=put.get("mark_iv"),
                    calls_bid_iv=call.get("bid_iv"),
                    calls_ask_iv=call.get("ask_iv"),
                    puts_bid_iv=put.get("bid_iv"),
                    puts_ask_iv=put.get("ask_iv"),
                    calls_delta=call.get("delta"),
                    calls_gamma=call.get("gamma"),
                    calls_vega=call.get("vega"),
                    calls_theta=call.get("theta"),
                    calls_rho=call.get("rho"),
                    puts_delta=put.get("delta"),
                    puts_gamma=put.get("gamma"),
                    puts_vega=put.get("vega"),
                    puts_theta=put.get("theta"),
                    puts_rho=put.get("rho"),
                    underlying_price=call.get("underlying_price") or put.get("underlying_price"),
                    last_update_timestamp_ms=call.get("timestamp_ms") or put.get("timestamp_ms"),
                )
            )

        # The forward for THIS expiry - every strike in the bucket shares it,
        # so the first one that has it is the expiry's forward.
        expiry_forward = next(
            (st.underlying_price for st in strikes if st.underlying_price is not None), None
        )
        expiries.append(
            DeribitOptionExpiryExtended(
                expiry_yyyymmdd=expiry_key, strikes=strikes, forward_price=expiry_forward
            )
        )

    return DeribitOptionChainExtended(
        symbol=currency,
        currency=currency,
        expiries=expiries,
        underlying_price=latest_underlying_price,
        index_price=latest_index_price,
        last_update_timestamp_ms=latest_ts,
    )
