from Data_Feeder.deribit_chain_mapper import InstrumentMeta
from Data_Feeder.deribit_realtime_feeder import DeribitRealtimeOptionChainFeeder


def make_feeder():
    return DeribitRealtimeOptionChainFeeder(currency="BTC")


def test_prune_removes_expiries_no_longer_in_fresh_index():
    feeder = make_feeder()
    feeder._strike_state = {
        "20260101": {60000: {"call": {}}},
        "20260201": {65000: {"put": {}}},
    }
    fresh_index = {
        "BTC-1FEB26-65000-P": InstrumentMeta("BTC-1FEB26-65000-P", "BTC", 65000.0, "put", "20260201"),
    }

    feeder._prune_stale_expiries(fresh_index)

    assert "20260101" not in feeder._strike_state  # expired, gone from fresh index -> pruned
    assert "20260201" in feeder._strike_state  # still live -> kept


def test_prune_is_a_noop_when_nothing_stale():
    feeder = make_feeder()
    feeder._strike_state = {"20260201": {65000: {"put": {}}}}
    fresh_index = {
        "BTC-1FEB26-65000-P": InstrumentMeta("BTC-1FEB26-65000-P", "BTC", 65000.0, "put", "20260201"),
    }

    feeder._prune_stale_expiries(fresh_index)

    assert set(feeder._strike_state.keys()) == {"20260201"}


def test_prune_handles_empty_state():
    feeder = make_feeder()
    feeder._prune_stale_expiries({})
    assert feeder._strike_state == {}
