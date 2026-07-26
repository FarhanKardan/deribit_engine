import asyncio
from datetime import date, timedelta

import pytest

from Data_Feeder.deribit_chain_mapper import InstrumentMeta
from Data_Feeder.subscription_filter import SubscriptionFilter, _dte
from test_realtime_feeder_orchestration import _instrument_row, make_feeder

TODAY = date(2026, 7, 1)


def meta(strike=65000.0, expiry="20260801", option_type="call", name=None):
    return InstrumentMeta(name or f"BTC-X-{strike:.0f}-C", "BTC", strike, option_type, expiry)


# ---- filter logic ------------------------------------------------------


def test_unfiltered_keeps_everything():
    f = SubscriptionFilter.unfiltered()
    assert f.is_active is False
    assert f.matches(meta(strike=999999.0, expiry="20991231"), spot=65000.0, today=TODAY)


def test_keeps_strikes_inside_the_window():
    f = SubscriptionFilter(strike_range_pct=0.35, min_dte=None, max_dte=None)
    assert f.matches(meta(strike=65000.0), spot=65000.0, today=TODAY)
    assert f.matches(meta(strike=80000.0), spot=65000.0, today=TODAY)  # +23%
    assert f.matches(meta(strike=45000.0), spot=65000.0, today=TODAY)  # -31%


def test_drops_strikes_outside_the_window():
    f = SubscriptionFilter(strike_range_pct=0.35, min_dte=None, max_dte=None)
    assert not f.matches(meta(strike=200000.0), spot=65000.0, today=TODAY)  # +208%
    assert not f.matches(meta(strike=20000.0), spot=65000.0, today=TODAY)  # -69%


def test_window_is_symmetric_around_spot():
    f = SubscriptionFilter(strike_range_pct=0.10, min_dte=None, max_dte=None)
    assert f.matches(meta(strike=71500.0), spot=65000.0, today=TODAY)  # exactly +10%
    assert not f.matches(meta(strike=71600.0), spot=65000.0, today=TODAY)
    assert f.matches(meta(strike=58500.0), spot=65000.0, today=TODAY)  # exactly -10%
    assert not f.matches(meta(strike=58400.0), spot=65000.0, today=TODAY)


def test_without_spot_nothing_is_dropped_on_strike():
    """No spot means no basis for measuring distance. Guessing would silently
    drop instruments; keeping them just costs bandwidth until spot arrives."""
    f = SubscriptionFilter(strike_range_pct=0.01, min_dte=None, max_dte=None)
    assert f.matches(meta(strike=999999.0), spot=None, today=TODAY)
    assert f.matches(meta(strike=999999.0), spot=0.0, today=TODAY)


def test_dte_bounds():
    f = SubscriptionFilter(strike_range_pct=None, min_dte=2, max_dte=90)
    soon = (TODAY + timedelta(days=1)).strftime("%Y%m%d")
    ok = (TODAY + timedelta(days=30)).strftime("%Y%m%d")
    far = (TODAY + timedelta(days=200)).strftime("%Y%m%d")

    assert not f.matches(meta(expiry=soon), spot=65000.0, today=TODAY)
    assert f.matches(meta(expiry=ok), spot=65000.0, today=TODAY)
    assert not f.matches(meta(expiry=far), spot=65000.0, today=TODAY)


def test_unparseable_expiry_is_kept():
    """A formatting surprise should not silently remove instruments from the
    feed - the strategy layer already handles an unknown DTE safely."""
    f = SubscriptionFilter(strike_range_pct=None, min_dte=1, max_dte=30)
    assert f.matches(meta(expiry="not-a-date"), spot=65000.0, today=TODAY)


def test_dte_helper():
    assert _dte("20260711", TODAY) == 10
    assert _dte("garbage", TODAY) is None


# ---- hysteresis --------------------------------------------------------


def test_instrument_between_the_bands_is_kept_but_not_added():
    """The whole point of two bands: inside the dead zone, the answer depends
    on what is already streaming."""
    f = SubscriptionFilter(strike_range_pct=0.20, keep_range_pct=0.40, min_dte=None, max_dte=None)
    between = meta(strike=65000 * 1.30)  # +30%: past the add band, inside the keep band

    assert not f.matches(between, spot=65000.0, today=TODAY, already_streaming=False)
    assert f.matches(between, spot=65000.0, today=TODAY, already_streaming=True)


def test_outside_both_bands_is_dropped_even_if_streaming():
    f = SubscriptionFilter(strike_range_pct=0.20, keep_range_pct=0.40, min_dte=None, max_dte=None)
    far = meta(strike=65000 * 1.60)
    assert not f.matches(far, spot=65000.0, today=TODAY, already_streaming=True)


def test_inside_the_add_band_is_kept_either_way():
    f = SubscriptionFilter(strike_range_pct=0.20, keep_range_pct=0.40, min_dte=None, max_dte=None)
    near = meta(strike=65000 * 1.05)
    assert f.matches(near, spot=65000.0, today=TODAY, already_streaming=False)
    assert f.matches(near, spot=65000.0, today=TODAY, already_streaming=True)


def test_keep_band_narrower_than_add_band_is_rejected():
    """That configuration would drop instruments the instant they were added,
    thrashing on every sync - better to fail loudly at construction."""
    with pytest.raises(ValueError, match="keep_range_pct"):
        SubscriptionFilter(strike_range_pct=0.40, keep_range_pct=0.20)


def test_equal_bands_are_allowed():
    f = SubscriptionFilter(strike_range_pct=0.30, keep_range_pct=0.30)
    assert f.is_active


def test_oscillating_spot_causes_no_churn():
    """Regression for the flapping this was built to fix: measured at 268
    subscribe/unsubscribe ops for a +/-1% wobble before hysteresis."""
    feeder = build(SubscriptionFilter(strike_range_pct=0.20, keep_range_pct=0.40, min_dte=None, max_dte=None))
    feeder._spot = 65000.0
    asyncio.run(feeder._sync_subscriptions())
    baseline = sorted(feeder._ws_client.subscribed)
    feeder._ws_client.unsubscribed.clear()

    # A strike at +30% sits in the dead zone; oscillate spot across the add
    # boundary repeatedly.
    for i in range(10):
        feeder._spot = 65000.0 * (1.02 if i % 2 == 0 else 0.98)
        asyncio.run(feeder._sync_subscriptions())

    assert sorted(feeder._ws_client.subscribed) == baseline
    assert feeder._ws_client.unsubscribed == []


def test_a_sustained_move_still_updates_the_window():
    """Hysteresis must damp noise without freezing the window - a real move
    has to eventually drop what is now far away."""
    feeder = build(SubscriptionFilter(strike_range_pct=0.20, keep_range_pct=0.40, min_dte=None, max_dte=None))
    feeder._spot = 65000.0
    asyncio.run(feeder._sync_subscriptions())
    assert "ticker.BTC-NEAR-65000-C.100ms" in feeder._ws_client.subscribed

    # Spot lands on the far strike: 250k is now 0% away (inside the add band)
    # and 65k is 74% away (outside even the keep band).
    feeder._spot = 250000.0
    asyncio.run(feeder._sync_subscriptions())

    assert "ticker.BTC-NEAR-65000-C.100ms" not in feeder._ws_client.subscribed
    assert "ticker.BTC-FAR-250000-C.100ms" in feeder._ws_client.subscribed


# ---- feeder integration ------------------------------------------------


def rows_around(spot=65000.0):
    """One near-the-money strike and one absurdly far one, both live."""
    ms = int((date.today() + timedelta(days=30)).strftime("%Y%m%d"))
    expiry_ms = int(
        (date(int(str(ms)[:4]), int(str(ms)[4:6]), int(str(ms)[6:8])) - date(1970, 1, 1)).days
        * 86400
        * 1000
    )
    return [
        _instrument_row("BTC-NEAR-65000-C", 65000, "call", expiry_ms),
        _instrument_row("BTC-FAR-250000-C", 250000, "call", expiry_ms),
    ]


def build(filter_):
    feeder = make_feeder(rows_around())
    feeder.subscription_filter = filter_
    asyncio.run(feeder._load_instruments())
    return feeder


def test_feeder_streams_only_instruments_inside_the_window():
    feeder = build(SubscriptionFilter(strike_range_pct=0.35, min_dte=None, max_dte=None))
    feeder._spot = 65000.0

    asyncio.run(feeder._sync_subscriptions())

    assert feeder._ws_client.subscribed == ["ticker.BTC-NEAR-65000-C.100ms"]


def test_feeder_streams_everything_when_unfiltered():
    feeder = build(SubscriptionFilter.unfiltered())
    feeder._spot = 65000.0

    asyncio.run(feeder._sync_subscriptions())

    assert len(feeder._ws_client.subscribed) == 2


def test_a_held_position_is_pinned_even_when_far_outside_the_window():
    """The safety property that makes this filter acceptable: an instrument
    we hold must keep streaming, or it cannot be marked to market and its
    stop-loss would never fire again."""
    feeder = build(SubscriptionFilter(strike_range_pct=0.05, min_dte=None, max_dte=None))
    feeder._spot = 65000.0
    feeder.pin_instruments(["BTC-FAR-250000-C"])

    asyncio.run(feeder._sync_subscriptions())

    assert "ticker.BTC-FAR-250000-C.100ms" in feeder._ws_client.subscribed


def test_unpinning_lets_a_position_drop_out_after_it_closes():
    feeder = build(SubscriptionFilter(strike_range_pct=0.05, min_dte=None, max_dte=None))
    feeder._spot = 65000.0
    feeder.pin_instruments(["BTC-FAR-250000-C"])
    asyncio.run(feeder._sync_subscriptions())
    assert "ticker.BTC-FAR-250000-C.100ms" in feeder._ws_client.subscribed

    feeder.pin_instruments([])  # position closed
    asyncio.run(feeder._sync_subscriptions())

    assert "ticker.BTC-FAR-250000-C.100ms" not in feeder._ws_client.subscribed
    assert "ticker.BTC-FAR-250000-C.100ms" in feeder._ws_client.unsubscribed


def test_dropped_instruments_are_purged_from_chain_state():
    """An unsubscribed channel stops updating. Leaving its last tick in the
    chain would serve an ever-staler price as though it were live."""
    feeder = build(SubscriptionFilter.unfiltered())
    feeder._spot = 65000.0
    asyncio.run(feeder._sync_subscriptions())

    asyncio.run(
        feeder._on_notification("ticker.BTC-FAR-250000-C.100ms", {"best_bid_price": 0.001, "underlying_price": 65000.0})
    )
    assert any(250000.0 in strikes for strikes in feeder._strike_state.values())

    feeder.subscription_filter = SubscriptionFilter(strike_range_pct=0.05, min_dte=None, max_dte=None)
    asyncio.run(feeder._sync_subscriptions())

    assert not any(250000.0 in strikes for strikes in feeder._strike_state.values())


def test_subscription_set_follows_spot_as_it_moves():
    feeder = build(SubscriptionFilter(strike_range_pct=0.20, min_dte=None, max_dte=None))
    feeder._spot = 65000.0
    asyncio.run(feeder._sync_subscriptions())
    assert feeder._ws_client.subscribed == ["ticker.BTC-NEAR-65000-C.100ms"]

    # A hypothetical melt-up brings the far strike into range and pushes the
    # near one out.
    feeder._spot = 240000.0
    asyncio.run(feeder._sync_subscriptions())

    assert feeder._ws_client.subscribed == ["ticker.BTC-FAR-250000-C.100ms"]
