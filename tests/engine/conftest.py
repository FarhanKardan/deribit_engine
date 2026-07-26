import os
import sys

sys.path.append(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
sys.path.append(os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "Data_Feeder"))

from datetime import datetime, timedelta, timezone

import pytest

from Data_Feeder.deribit_chain_models import (
    DeribitOptionChainExtended,
    DeribitOptionExpiryExtended,
    DeribitOptionStrikeExtended,
)

FIXTURE_DTE = 30
FIXTURE_EXPIRY = (datetime.now(timezone.utc).date() + timedelta(days=FIXTURE_DTE)).strftime("%Y%m%d")
"""Always ~30 days out rather than a hardcoded date.

Deribit's get_instruments only ever returns non-expired instruments, so a
chain snapshot containing an already-expired expiry is not a state the
engine can actually encounter - and a fixture pinned to a fixed date
silently becomes that impossible state the moment the date passes, which is
exactly how a suite starts failing for reasons unrelated to the code."""


def make_strike(
    strike: float,
    *,
    call_bid=None,
    call_ask=None,
    put_bid=None,
    put_ask=None,
    size=1.0,
    call_delta=None,
    put_delta=None,
    call_vega=None,
    put_vega=None,
    call_gamma=None,
    put_gamma=None,
    call_theta=None,
    put_theta=None,
) -> DeribitOptionStrikeExtended:
    has_call = call_bid is not None or call_ask is not None
    has_put = put_bid is not None or put_ask is not None
    return DeribitOptionStrikeExtended(
        strike=strike,
        calls_contract_name=f"TEST-{strike:.0f}-C" if has_call else None,
        puts_contract_name=f"TEST-{strike:.0f}-P" if has_put else None,
        calls_bid_coin=call_bid,
        calls_ask_coin=call_ask,
        puts_bid_coin=put_bid,
        puts_ask_coin=put_ask,
        calls_bid_amount=size if call_bid is not None else None,
        calls_ask_amount=size if call_ask is not None else None,
        puts_bid_amount=size if put_bid is not None else None,
        puts_ask_amount=size if put_ask is not None else None,
        calls_delta=call_delta,
        puts_delta=put_delta,
        calls_vega=call_vega,
        puts_vega=put_vega,
        calls_gamma=call_gamma,
        puts_gamma=put_gamma,
        calls_theta=call_theta,
        puts_theta=put_theta,
    )


def make_expiry(expiry_yyyymmdd: str, strikes) -> DeribitOptionExpiryExtended:
    return DeribitOptionExpiryExtended(expiry_yyyymmdd=expiry_yyyymmdd, strikes=list(strikes))


def make_chain(currency: str, underlying_price: float, expiries) -> DeribitOptionChainExtended:
    return DeribitOptionChainExtended(
        symbol=currency,
        currency=currency,
        underlying_price=underlying_price,
        expiries=list(expiries),
    )


@pytest.fixture
def sample_expiry():
    """A small BTC-like chain around a $65,000 underlying: OTM/ATM/ITM puts
    and calls on both sides, tight liquid spreads, enough strikes to
    exercise spreads/condors/butterflies."""
    strikes = [
        make_strike(55000, put_bid=0.002, put_ask=0.003, put_delta=-0.05),
        make_strike(60000, put_bid=0.006, put_ask=0.008, put_delta=-0.12),
        make_strike(62000, put_bid=0.012, put_ask=0.015, put_delta=-0.20),
        make_strike(
            65000,
            put_bid=0.020, put_ask=0.024, put_delta=-0.45,
            call_bid=0.021, call_ask=0.025, call_delta=0.50,
        ),
        make_strike(68000, call_bid=0.012, call_ask=0.015, call_delta=0.25),
        make_strike(70000, call_bid=0.006, call_ask=0.008, call_delta=0.13),
        make_strike(75000, call_bid=0.002, call_ask=0.003, call_delta=0.05),
    ]
    return make_expiry(FIXTURE_EXPIRY, strikes)


@pytest.fixture
def sample_chain(sample_expiry):
    return make_chain("BTC", 65000.0, [sample_expiry])
