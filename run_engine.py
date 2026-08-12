#!/usr/bin/env python3
"""
CLI entrypoint for the systematic options trading engine.

Safety model (defense in depth - see engine/execution_gateway.py):
  * Defaults to PAPER mode: real market data drives the feeder and strategy
    scans, but every "fill" is simulated at the quoted price, no order ever
    touches Deribit.
  * Going live requires BOTH --live and --confirm-live on the command line.
    ExecutionGateway independently refuses ExecutionMode.LIVE without its
    own confirm_live=True, so a single flag can't accidentally enable
    trading - and live mode authenticates against config_manager's stored
    API credentials, so make sure config_manager/config.yaml's `testnet`
    flag matches what you intend before ever passing --live.

Examples:
    python3 run_engine.py --currency BTC --strategies short_put,iron_condor
    python3 run_engine.py --currency BTC --strategies short_put --live --confirm-live --testnet
"""

from __future__ import annotations

import argparse
import asyncio
import sys

from engine.execution_gateway import ExecutionMode
from Data_Feeder.subscription_filter import SubscriptionFilter
from engine.risk import RiskLimits, RiskState
from engine.settlement import market_for
from engine.scanner import FilterRule
from engine.strategy_base import StrategyConfig
from engine.trading_engine import EngineConfig, TradingEngine
from engine.types import StrategyType
from logger import get_logger, setup_logging

STRATEGY_NAME_MAP = {t.value.lower(): t for t in StrategyType}


def _parse_strategies(raw: str):
    names = [s.strip().lower() for s in raw.split(",") if s.strip()]
    unknown = [n for n in names if n not in STRATEGY_NAME_MAP]
    if unknown:
        valid = ", ".join(sorted(STRATEGY_NAME_MAP))
        raise argparse.ArgumentTypeError(f"Unknown strategy name(s): {unknown}. Valid: {valid}")
    return [STRATEGY_NAME_MAP[n] for n in names]


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Deribit systematic options trading engine")
    parser.add_argument("--currency", default="BTC",
                        choices=["BTC", "ETH", "BTC_USDC", "ETH_USDC"],
                        help="Market, not just a coin: BTC/ETH settle in coin, _USDC in USDC")
    parser.add_argument("--testnet", action="store_true", help="Use Deribit's test.deribit.com endpoint")
    parser.add_argument(
        "--strategies",
        default="short_put,short_call,bull_put_spread,bear_call_spread,iron_condor",
        help="Comma-separated strategy names, e.g. short_put,iron_condor. See --list-strategies.",
    )
    parser.add_argument("--list-strategies", action="store_true", help="Print available strategy names and exit")
    parser.add_argument("--publish-interval", type=float, default=2.0, help="Seconds between chain snapshots")
    parser.add_argument("--min-volume", type=float, default=0.1, help="Minimum executable size per leg (coin)")
    parser.add_argument("--max-strikes-per-side", type=int, default=10, help="Bounds multi-leg combinatorics")
    parser.add_argument("--max-spread-pct", type=float, default=0.5, help="Reject legs quoted wider than this (0.5=50%% of mid)")
    parser.add_argument("--candidates-per-cycle", type=int, default=3, help="Top-N ranked opportunities considered per strategy per cycle")
    parser.add_argument("--stream-strike-pct", type=float, default=0.35,
                        help="Only stream strikes within +/- this fraction of spot (0 = stream everything). "
                             "Deliberately wider than the strategy scan window; instruments you hold are "
                             "always streamed regardless.")
    parser.add_argument("--stream-keep-pct", type=float, default=0.45,
                        help="Keep already-streaming strikes out to this fraction of spot. The gap "
                             "over --stream-strike-pct is hysteresis: it stops strikes on the "
                             "boundary flapping in and out as spot jitters.")
    parser.add_argument("--stream-max-dte", type=int, default=400,
                        help="Only stream expiries within this many days (0 = no limit)")

    rates = parser.add_argument_group("rate structures (box spreads)")
    rates.add_argument("--min-lend-apy", type=float, default=0.06,
                       help="Long box only trades above this implied USD rate. Live BTC boxes imply ~2.4%%")
    rates.add_argument("--max-borrow-apy", type=float, default=0.02,
                       help="Short box only trades below this implied USD rate")

    risk = parser.add_argument_group("risk limits")
    risk.add_argument("--max-positions", type=int, default=5)
    risk.add_argument("--max-positions-per-expiry", type=int, default=3, help="Concentration cap per expiry date")
    risk.add_argument("--max-position-margin", type=float, default=0.3,
                      help="Per-trade margin cap, in coin. Doubles as the sizing budget.")
    risk.add_argument("--max-portfolio-margin", type=float, default=1.5, help="Total open margin cap, in coin")
    risk.add_argument("--max-daily-loss", type=float, default=0.5, help="Daily realized-loss breaker, in coin")
    risk.add_argument("--max-drawdown", type=float, default=2.0,
                      help="Peak-to-trough equity drawdown (realized+unrealized) that trips a persistent halt, in coin")
    risk.add_argument("--max-delta", type=float, default=5.0,
                      help="Absolute net portfolio delta cap, in coin-equivalent units")
    risk.add_argument("--max-vega", type=float, default=None,
                      help="Absolute net portfolio vega cap (off by default - Deribit's vega units are provider-defined)")
    risk.add_argument("--min-dte", type=int, default=1, help="Minimum days to expiry (1 excludes same-day settlement)")
    risk.add_argument("--max-dte", type=int, default=365, help="Maximum days to expiry")
    risk.add_argument("--max-contracts-per-trade", type=float, default=5.0)
    risk.add_argument("--min-contracts", type=float, default=0.1, help="Deribit's minimum tradable option size")
    risk.add_argument("--min-risk-reward", type=float, default=None)
    risk.add_argument("--reject-unbounded-loss", action="store_true", help="Refuse strategies whose max_loss is 'inf'")

    exits = parser.add_argument_group("exits")
    exits.add_argument("--take-profit-pct", type=float, default=0.6)
    exits.add_argument("--stop-loss-multiplier", type=float, default=2.0)

    ops = parser.add_argument_group("operations")
    ops.add_argument("--state-path", default=None, help="Override the JSON position-store path")
    ops.add_argument("--risk-state-path", default=None, help="Override the persistent risk-state path")
    ops.add_argument("--status-interval", type=float, default=60.0,
                     help="Seconds between one-line portfolio status logs (0 disables)")
    ops.add_argument("--reconcile-interval", type=float, default=300.0,
                     help="Seconds between position checks against Deribit (0 = startup only). "
                          "Live mode only; paper bots have no exchange positions to compare.")
    ops.add_argument("--no-halt-on-mismatch", action="store_true",
                     help="Report a book that disagrees with Deribit instead of halting on it")
    ops.add_argument("--reset-risk-halt", action="store_true",
                     help="Clear a persisted risk halt and exit. Halts survive restarts on purpose, "
                          "so clearing one is always a deliberate operator action.")

    live = parser.add_argument_group("live trading")
    live.add_argument("--live", action="store_true", help="Enable real order placement (see module docstring)")
    live.add_argument("--confirm-live", action="store_true", help="Required alongside --live as a second opt-in")

    return parser


def main(argv=None) -> int:
    args = build_arg_parser().parse_args(argv)

    if args.list_strategies:
        for name in sorted(STRATEGY_NAME_MAP):
            print(name)
        return 0

    setup_logging(module_name="run_engine")
    logger = get_logger("run_engine")

    if args.reset_risk_halt:
        state = RiskState(args.risk_state_path) if args.risk_state_path else RiskState()
        if state.clear_halt():
            logger.info("Risk halt cleared. Start the engine again to resume trading.")
        else:
            logger.info("No risk halt was set - nothing to clear.")
        return 0

    strategy_types = _parse_strategies(args.strategies)

    execution_mode = ExecutionMode.LIVE if args.live else ExecutionMode.PAPER
    executor = None
    if execution_mode == ExecutionMode.LIVE:
        if not args.confirm_live:
            logger.error("--live requires --confirm-live as an explicit second opt-in. Aborting.")
            return 2
        from Execution.deribit_executor import OptionsExecutionModule

        logger.warning("=" * 70)
        logger.warning("LIVE TRADING MODE - real orders will be placed on Deribit")
        logger.warning("=" * 70)
        executor = OptionsExecutionModule()

    scan_config = StrategyConfig(
        min_required_volume=args.min_volume,
        max_bid_ask_spread_pct=args.max_spread_pct,
        max_strikes_per_side=args.max_strikes_per_side,
        # Picks the settlement regime, and with it the payoff maths, the fee
        # denomination and what P&L is quoted in.
        market=market_for(args.currency),
        min_lend_apy=args.min_lend_apy,
        max_borrow_apy=args.max_borrow_apy,
    )
    risk_limits = RiskLimits(
        max_concurrent_positions=args.max_positions,
        max_positions_per_expiry=args.max_positions_per_expiry,
        max_position_margin=args.max_position_margin,
        max_portfolio_margin=args.max_portfolio_margin,
        max_daily_loss=args.max_daily_loss,
        max_drawdown=args.max_drawdown,
        max_portfolio_delta=args.max_delta,
        max_portfolio_vega=args.max_vega,
        min_dte=args.min_dte,
        max_dte=args.max_dte,
        min_contracts=args.min_contracts,
        max_contracts_per_trade=args.max_contracts_per_trade,
        min_risk_reward=args.min_risk_reward,
        reject_unbounded_loss=args.reject_unbounded_loss,
    )
    # Pre-filter the ranked candidate list on per-contract margin so the
    # scanner is not ranking trades the sizer would reject anyway. This is a
    # display/ordering convenience - the real gate is RiskManager.assess().
    filters = (FilterRule("margin_estimate", "lte", args.max_position_margin),)

    try:
        subscription_filter = SubscriptionFilter(
            strike_range_pct=args.stream_strike_pct or None,
            keep_range_pct=args.stream_keep_pct or None,
            min_dte=0,
            max_dte=args.stream_max_dte or None,
        )
    except ValueError as exc:
        logger.error(str(exc))
        return 2

    engine_config = EngineConfig(
        currency=args.currency,
        testnet=args.testnet,
        publish_interval_sec=args.publish_interval,
        subscription_filter=subscription_filter,
        strategy_types=strategy_types,
        scan_config=scan_config,
        filters=filters,
        candidates_per_cycle=args.candidates_per_cycle,
        take_profit_pct=args.take_profit_pct,
        stop_loss_multiplier=args.stop_loss_multiplier,
        execution_mode=execution_mode,
        confirm_live=args.confirm_live,
        state_path=args.state_path,
        risk_state_path=args.risk_state_path,
        status_interval_sec=args.status_interval,
        reconcile_interval_sec=args.reconcile_interval,
        halt_on_reconcile_mismatch=not args.no_halt_on_mismatch,
    )

    engine = TradingEngine(engine_config, risk_limits=risk_limits, executor=executor)

    logger.info(f"Mode: {execution_mode.value} | Currency: {args.currency} | Testnet: {args.testnet}")
    logger.info(f"Strategies: {[t.value for t in strategy_types]}")
    logger.info(
        f"Capital: position_margin<={risk_limits.max_position_margin} "
        f"portfolio_margin<={risk_limits.max_portfolio_margin} "
        f"contracts<={risk_limits.max_contracts_per_trade}"
    )
    logger.info(
        f"Exposure: |delta|<={risk_limits.max_portfolio_delta} |vega|<={risk_limits.max_portfolio_vega} "
        f"dte={risk_limits.min_dte}-{risk_limits.max_dte} "
        f"positions<={risk_limits.max_concurrent_positions} ({risk_limits.max_positions_per_expiry}/expiry)"
    )
    logger.info(
        f"Loss control: daily_loss<={risk_limits.max_daily_loss} drawdown<={risk_limits.max_drawdown}"
    )

    try:
        asyncio.run(engine.run())
    except KeyboardInterrupt:
        logger.info("Interrupted by user")
    return 0


if __name__ == "__main__":
    sys.exit(main())
