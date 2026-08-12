"""
Scan cost.

The engine runs one scan per chain snapshot, on a 2s cycle, sharing a process
with a websocket that must stay drained. CPU spent here is not free even
though the scan runs in an executor - the GIL means a busy scan thread still
steals time from the event loop, and a frozen loop cannot read tickers or
answer Deribit's heartbeat.

Two things are pinned here, both measured against a synthetic chain the size
of a real BTC one:

  * the combinatorial bound, which is exact and machine-independent
  * a generous wall-clock ceiling, which is not a benchmark - it exists to
    catch an accidental return to O(n^4), not to police milliseconds
"""

import time

import pytest

from engine.registry import build_default_registry
from engine.scanner import scan_chain
from engine.strategy_base import LegCache, StrategyConfig, StrategyContext
from engine.types import InstrumentType, Side, StrategyType

from conftest import FIXTURE_EXPIRY, make_chain, make_expiry, make_strike

SPOT = 64_000.0


def big_chain(n_strikes=40, n_expiries=8):
    """Roughly the shape of the live BTC book: ~420 strikes over 11 expiries."""
    expiries = []
    for e in range(n_expiries):
        strikes = [
            make_strike(
                SPOT - (n_strikes // 2) * 1000 + i * 1000,
                call_bid=0.02, call_ask=0.021, put_bid=0.02, put_ask=0.021, size=5.0,
            )
            for i in range(n_strikes)
        ]
        expiries.append(make_expiry(FIXTURE_EXPIRY, strikes))
    return make_chain("BTC", SPOT, expiries)


@pytest.fixture(scope="module")
def chain():
    return big_chain()


def cfg(**kw):
    base = {"max_strikes_per_side": 10}
    base.update(kw)
    return StrategyConfig(**base)


# ---- the combinatorial bound -------------------------------------------


def test_bounding_the_wing_cuts_the_condor_candidate_set():
    """Unbounded, an iron condor over 10 strikes a side is every pair of puts
    against every pair of calls - O(n^4). On the live chain that was 15,217
    candidates and 1.0s per scan, to select the 3 the engine actually trades."""
    condor = build_default_registry().get(StrategyType.IRON_CONDOR)
    c = big_chain()

    unbounded = len(scan_chain(condor, c, cfg(max_wing_strikes=None)))
    bounded = len(scan_chain(condor, c, cfg(max_wing_strikes=4)))

    assert bounded < unbounded / 2, f"{bounded} vs {unbounded} - the bound is not biting"


def test_a_tighter_wing_bound_cuts_further():
    condor = build_default_registry().get(StrategyType.IRON_CONDOR)
    c = big_chain()
    assert len(scan_chain(condor, c, cfg(max_wing_strikes=2))) < len(
        scan_chain(condor, c, cfg(max_wing_strikes=4))
    )


def test_the_wing_bound_does_not_change_what_a_condor_is():
    """Narrowing the search must not produce malformed structures - every
    survivor is still 4 legs, long-short-short-long, puts below calls."""
    condor = build_default_registry().get(StrategyType.IRON_CONDOR)
    for opp in scan_chain(condor, big_chain(), cfg())[:20]:
        assert len(opp.legs) == 4
        puts = sorted(l.strike for l in opp.legs if l.leg_type is InstrumentType.PUT)
        calls = sorted(l.strike for l in opp.legs if l.leg_type is InstrumentType.CALL)
        assert len(puts) == 2 and len(calls) == 2
        assert puts[1] <= calls[0], "put wing must sit below the call wing"


# ---- leg caching -------------------------------------------------------


def test_the_leg_cache_collapses_repeated_construction():
    """ExecutionLeg is a pydantic model, so every rebuild is a schema
    validation. A condor scan asked for the same ~40 legs tens of thousands of
    times."""
    strike = make_strike(SPOT, call_bid=0.02, call_ask=0.021, put_bid=0.02, put_ask=0.021, size=5.0)
    cache = LegCache(cfg())

    first = cache.get(strike, InstrumentType.CALL, Side.BUY)
    for _ in range(500):
        assert cache.get(strike, InstrumentType.CALL, Side.BUY) is first

    hits, misses = cache.stats
    assert misses == 1
    assert hits == 500


def test_the_cache_keeps_sides_and_types_apart():
    """A cache that confused BUY with SELL would fill every leg at the wrong
    side of the book."""
    strike = make_strike(SPOT, call_bid=0.02, call_ask=0.021, put_bid=0.03, put_ask=0.031, size=5.0)
    cache = LegCache(cfg())
    buy = cache.get(strike, InstrumentType.CALL, Side.BUY)
    sell = cache.get(strike, InstrumentType.CALL, Side.SELL)
    put = cache.get(strike, InstrumentType.PUT, Side.BUY)

    assert buy.execution_price == pytest.approx(0.021)   # pays the ask
    assert sell.execution_price == pytest.approx(0.02)   # takes the bid
    assert put.execution_price == pytest.approx(0.031)


def test_rejections_are_cached_too():
    """A leg with no bid is unusable for every combination that wants it;
    re-deriving and re-raising that thousands of times is the same waste."""
    from engine.strategy_base import LegNotExecutable

    strike = make_strike(SPOT, call_bid=0.02, call_ask=0.021, size=5.0)  # no put quotes
    cache = LegCache(cfg())
    for _ in range(50):
        with pytest.raises(LegNotExecutable):
            cache.get(strike, InstrumentType.PUT, Side.BUY)

    hits, misses = cache.stats
    assert misses == 1, "the rejection should have been derived once"
    assert hits == 49


# ---- wall clock --------------------------------------------------------


@pytest.mark.parametrize("strategy_type", [StrategyType.IRON_CONDOR, StrategyType.IRON_BUTTERFLY])
def test_four_legged_scans_stay_under_a_cycle(chain, strategy_type):
    """Deliberately loose. The engine's cycle is 2s and this must fit inside it
    with room for risk checks, execution and the websocket; 1.5s on CI-grade
    hardware is a smoke alarm for an algorithmic regression, not a benchmark."""
    strategy = build_default_registry().get(strategy_type)
    started = time.perf_counter()
    scan_chain(strategy, chain, cfg())
    elapsed = time.perf_counter() - started
    assert elapsed < 1.5, f"{strategy_type.value} scan took {elapsed:.2f}s"
