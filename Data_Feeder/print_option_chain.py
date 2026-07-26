"""
CLI: print a live, human-readable Deribit option chain (nearest expiry) in the terminal.

Usage:
    python3 Data_Feeder/print_option_chain.py [CURRENCY]

Example:
    python3 Data_Feeder/print_option_chain.py BTC
"""

from __future__ import annotations

import asyncio
import sys
import os

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from Data_Feeder.deribit_realtime_feeder import DeribitRealtimeOptionChainFeeder


def render(chain, max_strikes: int = 12) -> str:
    if not chain.expiries:
        return "No data yet..."

    expiry = chain.expiries[0]
    strikes = sorted(expiry.strikes, key=lambda s: abs(s.strike - (chain.underlying_price or 0)))[:max_strikes]
    strikes.sort(key=lambda s: s.strike)

    lines = []
    lines.append(f"{chain.currency}  underlying=${chain.underlying_price:,.2f}  expiry={expiry.expiry_yyyymmdd}  "
                  f"({len(expiry.strikes)} strikes total, showing {len(strikes)} nearest ATM)")
    lines.append("-" * 110)
    header = f"{'STRIKE':>10} | {'C-BID':>8} {'C-ASK':>8} {'C-IV%':>7} {'C-DELTA':>8} || {'P-BID':>8} {'P-ASK':>8} {'P-IV%':>7} {'P-DELTA':>8}"
    lines.append(header)
    lines.append("-" * 110)
    for s in strikes:
        c_bid = f"{s.calls_bid_coin:.4f}" if s.calls_bid_coin is not None else "-"
        c_ask = f"{s.calls_ask_coin:.4f}" if s.calls_ask_coin is not None else "-"
        c_iv = f"{s.calls_mark_iv:.1f}" if s.calls_mark_iv is not None else "-"
        c_delta = f"{s.calls_delta:.4f}" if s.calls_delta is not None else "-"
        p_bid = f"{s.puts_bid_coin:.4f}" if s.puts_bid_coin is not None else "-"
        p_ask = f"{s.puts_ask_coin:.4f}" if s.puts_ask_coin is not None else "-"
        p_iv = f"{s.puts_mark_iv:.1f}" if s.puts_mark_iv is not None else "-"
        p_delta = f"{s.puts_delta:.4f}" if s.puts_delta is not None else "-"
        lines.append(
            f"{s.strike:>10,.0f} | {c_bid:>8} {c_ask:>8} {c_iv:>7} {c_delta:>8} || "
            f"{p_bid:>8} {p_ask:>8} {p_iv:>7} {p_delta:>8}"
        )
    return "\n".join(lines)


SUPPORTED_CURRENCIES = ("BTC", "ETH")
USAGE = "Usage: python3 Data_Feeder/print_option_chain.py [BTC|ETH]"


def parse_currency(argv) -> str:
    """Validate up front rather than passing anything through to the API,
    which otherwise turns `--help` into a 400 against get_instruments."""
    if len(argv) <= 1:
        return "BTC"
    arg = argv[1].strip().upper()
    if arg in ("-H", "--HELP", "HELP"):
        print(USAGE)
        raise SystemExit(0)
    if arg not in SUPPORTED_CURRENCIES:
        print(f"Unknown currency '{argv[1]}'. {USAGE}")
        raise SystemExit(2)
    return arg


async def main() -> None:
    currency = parse_currency(sys.argv)
    feeder = DeribitRealtimeOptionChainFeeder(currency=currency, publish_interval_sec=2.0)
    try:
        async for chain in feeder.stream():
            os.system("clear")
            print(render(chain))
            print("\n(Ctrl+C to stop)")
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        await feeder.stop()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
