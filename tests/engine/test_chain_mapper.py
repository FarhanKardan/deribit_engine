from Data_Feeder.deribit_chain_mapper import (
    InstrumentMeta,
    _map_side,
    apply_ticker_update,
    build_instrument_index,
    build_option_chain,
    expiry_ms_to_yyyymmdd,
    parse_instrument_name,
)


def test_parse_instrument_name_call():
    parsed = parse_instrument_name("BTC-27DEC24-50000-C")
    assert parsed == {"currency": "BTC", "expiry_label": "27DEC24", "strike": 50000.0, "option_type": "call"}


def test_parse_instrument_name_put_lowercase_suffix():
    parsed = parse_instrument_name("ETH-1JAN26-3000-p")
    assert parsed["option_type"] == "put"


def test_parse_instrument_name_rejects_wrong_shape():
    assert parse_instrument_name("BTC-27DEC24-50000") is None  # missing side
    assert parse_instrument_name("BTC-27DEC24-50000-C-EXTRA") is None  # too many parts


def test_parse_instrument_name_rejects_non_numeric_strike():
    assert parse_instrument_name("BTC-27DEC24-FIFTYK-C") is None


def test_parse_instrument_name_rejects_unknown_side():
    assert parse_instrument_name("BTC-27DEC24-50000-X") is None


def test_expiry_ms_to_yyyymmdd():
    # 2026-01-01 00:00:00 UTC
    assert expiry_ms_to_yyyymmdd(1767225600000) == "20260101"


def test_expiry_ms_to_yyyymmdd_none_and_garbage():
    assert expiry_ms_to_yyyymmdd(None) is None
    assert expiry_ms_to_yyyymmdd("not-a-number") is None


def _instrument_row(name, strike, option_type, expiry_ms, currency="BTC"):
    return {
        "instrument_name": name,
        "strike": strike,
        "option_type": option_type,
        "expiration_timestamp": expiry_ms,
        "base_currency": currency,
    }


def test_build_instrument_index_happy_path():
    raw = [_instrument_row("BTC-1JAN26-60000-C", 60000, "call", 1767225600000)]
    index = build_instrument_index(raw)
    assert "BTC-1JAN26-60000-C" in index
    meta = index["BTC-1JAN26-60000-C"]
    assert meta.strike == 60000.0
    assert meta.option_type == "call"
    assert meta.expiry_yyyymmdd == "20260101"
    assert meta.currency == "BTC"


def test_build_instrument_index_skips_malformed_rows():
    raw = [
        _instrument_row("BTC-1JAN26-60000-C", 60000, "call", 1767225600000),
        {"instrument_name": None, "strike": 1, "option_type": "call", "expiration_timestamp": 1},  # no name
        {"instrument_name": "X", "strike": None, "option_type": "call", "expiration_timestamp": 1},  # no strike
        {"instrument_name": "X", "strike": 1, "option_type": "future", "expiration_timestamp": 1},  # wrong kind
        {"instrument_name": "X", "strike": 1, "option_type": "call", "expiration_timestamp": None},  # no expiry
    ]
    index = build_instrument_index(raw)
    assert list(index.keys()) == ["BTC-1JAN26-60000-C"]


def test_build_instrument_index_handles_none_and_empty():
    assert build_instrument_index(None) == {}
    assert build_instrument_index([]) == {}


def test_apply_ticker_update_writes_nested_state():
    state = {}
    meta = InstrumentMeta("BTC-1JAN26-60000-C", "BTC", 60000.0, "call", "20260101")
    apply_ticker_update(state, meta, {"best_bid_price": 0.02})
    assert state["20260101"][60000.0]["call"]["ticker"]["best_bid_price"] == 0.02
    assert state["20260101"][60000.0]["call"]["meta"] is meta


def test_apply_ticker_update_overwrites_not_duplicates():
    state = {}
    meta = InstrumentMeta("BTC-1JAN26-60000-C", "BTC", 60000.0, "call", "20260101")
    apply_ticker_update(state, meta, {"best_bid_price": 0.02})
    apply_ticker_update(state, meta, {"best_bid_price": 0.03})
    assert state["20260101"][60000.0]["call"]["ticker"]["best_bid_price"] == 0.03
    assert len(state["20260101"][60000.0]) == 1


def test_map_side_none_returns_empty_dict():
    assert _map_side(None) == {}


def test_map_side_computes_usd_from_coin_and_underlying():
    meta = InstrumentMeta("BTC-1JAN26-60000-C", "BTC", 60000.0, "call", "20260101")
    ticker = {
        "best_bid_price": 0.02,
        "best_ask_price": 0.025,
        "underlying_price": 65000.0,
        "greeks": {"delta": 0.5, "gamma": 0.001, "vega": 10.0, "theta": -5.0, "rho": 1.0},
        "mark_iv": 55.0,
        "open_interest": 100,
        "stats": {"volume": 42},
        "timestamp": 1700000000000,
    }
    mapped = _map_side({"meta": meta, "ticker": ticker})
    assert mapped["bid_coin"] == 0.02
    assert mapped["bid_usd"] == round(0.02 * 65000.0)
    assert mapped["delta"] == 0.5
    assert mapped["volume"] == 42
    assert mapped["contract_name"] == "BTC-1JAN26-60000-C"


def test_map_side_volume_falls_back_to_top_level_when_stats_volume_is_null():
    """Regression: dict.get(key, default) only falls back when the key is
    MISSING, not when it's present-but-None - `stats: {volume: null}` must
    still resolve to the top-level ticker volume, not silently become None."""
    meta = InstrumentMeta("BTC-1JAN26-60000-C", "BTC", 60000.0, "call", "20260101")
    ticker = {"stats": {"volume": None}, "volume": 17}
    mapped = _map_side({"meta": meta, "ticker": ticker})
    assert mapped["volume"] == 17


def test_map_side_volume_falls_back_when_stats_missing_entirely():
    meta = InstrumentMeta("BTC-1JAN26-60000-C", "BTC", 60000.0, "call", "20260101")
    ticker = {"volume": 9}
    mapped = _map_side({"meta": meta, "ticker": ticker})
    assert mapped["volume"] == 9


def test_map_side_usd_none_without_underlying_price():
    meta = InstrumentMeta("BTC-1JAN26-60000-C", "BTC", 60000.0, "call", "20260101")
    ticker = {"best_bid_price": 0.02}  # no underlying_price
    mapped = _map_side({"meta": meta, "ticker": ticker})
    assert mapped["bid_usd"] is None
    assert mapped["bid_coin"] == 0.02


def _feed(state, meta, ticker):
    apply_ticker_update(state, meta, ticker)


def test_build_option_chain_assembles_call_and_put_at_one_strike():
    state = {}
    call_meta = InstrumentMeta("BTC-1JAN26-60000-C", "BTC", 60000.0, "call", "20260101")
    put_meta = InstrumentMeta("BTC-1JAN26-60000-P", "BTC", 60000.0, "put", "20260101")
    _feed(state, call_meta, {"best_bid_price": 0.03, "best_ask_price": 0.035, "underlying_price": 65000.0, "timestamp": 100})
    _feed(state, put_meta, {"best_bid_price": 0.01, "best_ask_price": 0.012, "underlying_price": 65000.0, "timestamp": 200})

    chain = build_option_chain("BTC", state)

    assert chain.currency == "BTC"
    assert chain.underlying_price == 65000.0
    assert chain.last_update_timestamp_ms == 200  # put processed after call in iteration order
    assert len(chain.expiries) == 1
    expiry = chain.expiries[0]
    assert expiry.expiry_yyyymmdd == "20260101"
    assert len(expiry.strikes) == 1
    strike = expiry.strikes[0]
    assert strike.strike == 60000.0
    assert strike.calls_bid_coin == 0.03
    assert strike.puts_bid_coin == 0.01
    assert strike.calls_contract_name == "BTC-1JAN26-60000-C"
    assert strike.puts_contract_name == "BTC-1JAN26-60000-P"


def test_build_option_chain_handles_call_only_strike():
    state = {}
    call_meta = InstrumentMeta("BTC-1JAN26-70000-C", "BTC", 70000.0, "call", "20260101")
    _feed(state, call_meta, {"best_bid_price": 0.01, "underlying_price": 65000.0})

    chain = build_option_chain("BTC", state)
    strike = chain.expiries[0].strikes[0]
    assert strike.calls_bid_coin == 0.01
    assert strike.puts_bid_coin is None
    assert strike.puts_contract_name is None


def test_build_option_chain_sorts_expiries_and_strikes():
    state = {}
    _feed(state, InstrumentMeta("A", "BTC", 70000.0, "call", "20260201"), {"underlying_price": 65000.0})
    _feed(state, InstrumentMeta("B", "BTC", 60000.0, "call", "20260101"), {"underlying_price": 65000.0})
    _feed(state, InstrumentMeta("C", "BTC", 55000.0, "call", "20260101"), {"underlying_price": 65000.0})

    chain = build_option_chain("BTC", state)

    assert [e.expiry_yyyymmdd for e in chain.expiries] == ["20260101", "20260201"]
    assert [s.strike for s in chain.expiries[0].strikes] == [55000.0, 60000.0]


def test_build_option_chain_empty_state_returns_empty_chain():
    chain = build_option_chain("BTC", {})
    assert chain.expiries == []
    assert chain.underlying_price is None


# --- top-of-book ------------------------------------------------------------
# The book used to be built bid-only and stored the raw coin premium in the
# schema's Optional[int] price field, so a 0.0026 BTC bid rounded to 0 and the
# ask side was never populated at all.

def _one_book(bid=0.0026, ask=0.003, bid_amt=2.3, ask_amt=6.7, underlying=65000.0):
    state = {}
    meta = InstrumentMeta("BTC-1JAN26-60000-C", "BTC", 60000.0, "call", "20260101")
    _feed(state, meta, {
        "best_bid_price": bid, "best_ask_price": ask,
        "best_bid_amount": bid_amt, "best_ask_amount": ask_amt,
        "underlying_price": underlying, "timestamp": 1234,
    })
    return build_option_chain("BTC", state).expiries[0].strikes[0].call_orderbook


def test_top_of_book_populates_both_sides():
    level = _one_book().levels[0]
    assert level.rank == 1
    assert level.bid_price_coin == 0.0026
    assert level.ask_price_coin == 0.003
    assert level.ask_price is not None and level.ask_quantity is not None


def test_top_of_book_price_is_usd_not_rounded_coin():
    """0.0026 BTC * 65000 = 169 USD - it must not round to 0 as an int."""
    level = _one_book().levels[0]
    assert level.bid_price == 169
    assert level.ask_price == 195


def test_top_of_book_matches_strike_level_fields():
    state = {}
    meta = InstrumentMeta("BTC-1JAN26-60000-C", "BTC", 60000.0, "call", "20260101")
    _feed(state, meta, {
        "best_bid_price": 0.0026, "best_ask_price": 0.003,
        "best_bid_amount": 2.3, "best_ask_amount": 6.7,
        "underlying_price": 65000.0, "timestamp": 1234,
    })
    strike = build_option_chain("BTC", state).expiries[0].strikes[0]
    level = strike.call_orderbook.levels[0]
    assert (level.bid_price_coin, level.ask_price_coin) == (strike.calls_bid_coin, strike.calls_ask_coin)
    assert (level.bid_price, level.ask_price) == (strike.calls_bid, strike.calls_ask)


def test_top_of_book_preserves_fractional_amounts():
    level = _one_book().levels[0]
    assert level.bid_amount == 2.3 and level.ask_amount == 6.7
    assert level.bid_quantity == 2 and level.ask_quantity == 7  # generic ints stay rounded


def test_top_of_book_is_none_when_no_quotes_at_all():
    state = {}
    meta = InstrumentMeta("BTC-1JAN26-60000-C", "BTC", 60000.0, "call", "20260101")
    _feed(state, meta, {"underlying_price": 65000.0})
    assert build_option_chain("BTC", state).expiries[0].strikes[0].call_orderbook is None


def test_top_of_book_survives_one_sided_quote():
    book = _one_book(ask=None, ask_amt=None)
    level = book.levels[0]
    assert level.bid_price_coin == 0.0026
    assert level.ask_price_coin is None and level.ask_price is None
