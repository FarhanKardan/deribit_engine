import pytest

from conftest import FIXTURE_EXPIRY
from Data_Feeder.print_option_chain import parse_currency, render


def test_parse_currency_defaults_to_btc():
    assert parse_currency(["prog"]) == "BTC"


def test_parse_currency_accepts_supported_currencies():
    assert parse_currency(["prog", "eth"]) == "ETH"
    assert parse_currency(["prog", "BTC"]) == "BTC"


def test_help_flag_exits_cleanly_instead_of_calling_the_api():
    with pytest.raises(SystemExit) as exc:
        parse_currency(["prog", "--help"])
    assert exc.value.code == 0


def test_unknown_currency_is_rejected():
    with pytest.raises(SystemExit) as exc:
        parse_currency(["prog", "DOGE"])
    assert exc.value.code == 2


def test_render_empty_chain(sample_chain):
    sample_chain.expiries = []
    assert render(sample_chain) == "No data yet..."


def test_render_shows_underlying_and_expiry(sample_chain):
    output = render(sample_chain)
    assert "BTC" in output
    assert "65,000" in output
    assert FIXTURE_EXPIRY in output


def test_render_includes_strike_rows(sample_chain):
    output = render(sample_chain)
    assert "65,000" in output
    assert "STRIKE" in output


def test_render_respects_max_strikes(sample_chain):
    output = render(sample_chain, max_strikes=2)
    assert "showing 2 nearest ATM" in output


def test_render_handles_missing_quotes_with_dash(sample_chain):
    # fixture's 55000 strike has no calls quoted at all
    output = render(sample_chain, max_strikes=20)
    lines = [l for l in output.splitlines() if l.strip().startswith("55,000")]
    assert lines, "expected a row for strike 55000"
    assert "-" in lines[0]
