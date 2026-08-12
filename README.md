# Deribit Options Trading Engine

A systematic options trading engine for Deribit: a realtime websocket data feed, 14
option strategies, risk-gated multi-leg execution, and a paper-trading-by-default
safety model.

## How it fits together

```
Data_Feeder/                    realtime market data
  deribit_ws_client.py            reconnecting JSON-RPC websocket client
  deribit_chain_mapper.py         raw Deribit payloads -> normalized chain model
  deribit_chain_models.py         the option chain schema (see below)
  deribit_realtime_feeder.py      ties the above together into a live chain stream
  subscription_filter.py          which instruments are worth streaming
  deribit_rest_client.py          REST: instrument catalogue, index price, order book
  print_option_chain.py           CLI: watch a live chain in the terminal

engine/                         the trading engine
  strategies/                     14 strategies (short_put, iron_condor, ...)
  strategy_base.py                Strategy protocol + leg-extraction helpers
  payoff.py                       exact P&L math for Deribit's coin-settled options
  margin.py                       conservative per-leg margin estimate
  scanner.py                      filter/sort/rank opportunities across strategies
  portfolio.py                    durable (JSON-persisted) position tracking
  execution_gateway.py            multi-leg order placement, paper mode by default
  reconciliation.py               does our book match what Deribit says we hold?
  trading_engine.py               async orchestrator: feed -> risk -> scan -> execute -> monitor

  risk/                         risk management
    limits.py                     every limit in one place
    greeks.py                     live portfolio delta/gamma/vega/theta aggregation
    sizing.py                     risk-budget-driven contract sizing
    context.py                    one consistent per-cycle view of the book
    state.py                      persistent daily P&L, equity peak, kill switch
    manager.py                    the entry gate: assess(opportunity, portfolio)

  monitoring/                   monitoring
    alerts.py                     severity + throttling + pluggable sinks
    health.py                     feed staleness, cycle latency, error streaks
    metrics.py                    portfolio snapshot, P&L, per-strategy, win rate

webui/                          web control panel (stdlib only, no build step)
  server.py                       HTTP + JSON API, explicit route table
  supervisor.py                   runs many engines on one asyncio loop
  bot_config.py                   saved bot definitions -> engine config
  secrets_store.py                write-only API credential storage
  logbuffer.py                    per-bot log routing via contextvars
  static/                         index.html, app.js, styles.css

Execution/                      Deribit REST order placement + validation
config_manager/                 YAML config loading
logger/                         file + console logging
run_engine.py                   CLI entrypoint
run_webui.py                    control panel entrypoint
tests/engine/                   270+ tests, no live network required
```

The data model (`DeribitOptionChainExtended` and friends in
`Data_Feeder/deribit_chain_models.py`) extends the reader-agnostic
`OptionChainGeneric` schema from the wider Solon ecosystem
(`solon_stratgey_framework/solon_strategy/generic_reader.py`), so a chain snapshot
here is structurally the same shape used elsewhere in that ecosystem - just
carrying Deribit-native extras (coin-denominated bid/ask, mark IV, greeks) that a
Rial-settled reader has no fields for. The strategy layer (`engine/strategy_base.py`,
`engine/scanner.py`) mirrors that ecosystem's `Strategy` protocol and
`Opportunity`/`ExecutionLeg` schema, but is otherwise self-contained - nothing here
imports the other Solon repos.

## Why the payoff math is its own thing

Deribit options settle **in the coin itself**, not in dollars:

```
call settlement value (coin, per contract) = max(S_T - K, 0) / S_T
put  settlement value (coin, per contract) = max(K - S_T, 0) / S_T
```

That `/ S_T` changes the risk shape of ordinary strategies in ways that don't show
up in textbook (dollar-settled) options math:

- A **short call**'s loss is *bounded* (~1 coin per contract as price → ∞), not
  the classic "unlimited loss."
- A **long call**'s profit is *bounded* the same way, not "unlimited upside."
- A **put credit spread** (bull put spread) has **unbounded loss** in coin terms
  as price craters, even though the long leg is "supposed" to cap the risk -
  the higher-strike short leg's coin liability grows faster than the
  lower-strike long leg protects it.

`engine/payoff.py` computes `max_profit`/`max_loss`/break-evens exactly, for any
leg combination, rather than assuming the linear-settlement formulas most options
literature (and most other options-strategy code) uses. See that file's docstring
for the derivation. `engine/margin.py`'s per-trade margin estimate is a
conservative approximation of Deribit's real margin engine - confirm actual
required margin via `private/get_account_summary` before sizing a real position.

## Safety model

**Paper mode is the default and requires no opt-in.** Real market data drives
everything, but every "fill" is simulated at the quoted price - no order ever
reaches Deribit.

Going live requires two independent, explicit flags:

```bash
python3 run_engine.py --live --confirm-live ...
```

`ExecutionGateway` itself refuses `ExecutionMode.LIVE` without `confirm_live=True`
at construction, so a single flag (CLI typo, stray env var, copy-pasted command)
can't silently enable real trading.

### Risk limits

Checked before every entry, in `engine/risk/`. `run_engine.py --help` lists
the flag for each.

| Limit | Default | What it stops |
|---|---|---|
| per-trade margin | 0.3 coin | one oversized trade; also the **sizing budget** |
| portfolio margin | 1.5 coin | total capital committed across the book |
| max positions | 5 | unbounded position count |
| positions per expiry | 3 | the whole book landing on one settlement date |
| **net portfolio delta** | ±5.0 | quiet directional accumulation across many "small" trades |
| net portfolio vega | off | opt-in; see the units note below |
| DTE range | 1–365 days | same-day settlement risk, and dead far-dated strikes |
| daily realized loss | 0.5 coin | a bad day compounding |
| **drawdown** | 2.0 coin | peak-to-trough decline incl. *unrealized* — trips a persistent halt |
| duplicate contracts | — | doubling up on a contract already held |
| crossed/locked books | — | stale or corrupt quotes treated as real |

Two of these are worth calling out:

**Position sizing is risk-driven, not book-driven.** Size comes from the
per-trade margin budget (`max_position_margin / margin_per_contract`), then
gets capped by available liquidity — not the other way round. Before this,
size was whatever the shallowest leg's top-of-book depth happened to be,
which meant the *market* picked the trade size; observed live, that opened
an 8-contract short put purely because the bid was 8 deep.

**The drawdown halt survives restarts.** A circuit breaker that forgets it
tripped when the process restarts is not a circuit breaker — and a
crash-restart loop is exactly when it matters most. Clearing one is always
a deliberate operator action:

```bash
python3 run_engine.py --reset-risk-halt
```

### Markets and settlement

Deribit runs two option books with genuinely different mathematics, and the
engine now trades both:

| `market` | Quoted / settled in | Call payoff per contract |
| --- | --- | --- |
| `BTC`, `ETH` | the coin (inverse) | `max(S-K,0) / S` |
| `BTC_USDC`, `ETH_USDC` | USDC (linear) | `max(S-K,0)` |

That `/S` is not a detail. A short put's loss is unbounded in coin terms under
inverse settlement and capped at the strike under linear; a long call's profit
is capped at one coin under inverse and unbounded under linear. `engine/payoff.py`
computes both exactly rather than assuming either.

**There are no USDT options on Deribit** - checked against the live API,
`currency=USDT, kind=option` returns nothing while USDC returns 2624. Asking
for `BTC_USDT` raises and points at `BTC_USDC` rather than quietly trading a
market you did not pick.

### Fees

Every opportunity is costed. Deribit charges 0.03% of the underlying per option
contract, capped at 12.5% of the option's own price, and the engine books the
round trip up front and nets it out of realized P&L. This is not a rounding
correction: on a typical far-OTM short put the commission is a quarter of the
maximum profit, and on the rate structures below it is the difference between a
real trade and a guaranteed loss.

### Rate structures: box spreads

`long_box` and `short_box` are not directional trades. A box pays a fixed
number of *dollars* at expiry under both settlement regimes, which makes it a
zero-coupon bond: a long box lends USD, a short box borrows it. So they are
filtered on the interest rate they imply (`--min-lend-apy` / `--max-borrow-apy`),
never on profit.

The distinction is worth the extra machinery. Scanning the live BTC 25DEC26
chain, "does the payoff exceed the debit?" flags 362 boxes as profitable and
210 survive fees - while the implied-rate view shows the best of them yielding
2.4% APY and none above 15%. Every one of those 210 was money having time
value, and trading them would have paid eight legs of commission for the
privilege of lending at below-market rates.

**The local book is checked against Deribit's.** `positions.json` is the
engine's entire notion of what it holds, and it can drift from reality in
ordinary ways: the process dies between placing an order and recording the
fill, someone trades the account by hand, an order partially fills, or a
multi-leg rollback leaves a stray leg behind. Every one of those ends with
the engine sizing, stopping-out and risk-limiting against a book that does
not exist — and in the worst case carrying exposure no limit can see.

So a **live** engine asks Deribit for its own positions at startup and every
`--reconcile-interval` seconds after that, and compares:

| Finding | Meaning |
| --- | --- |
| `ORPHAN` | the exchange holds something the engine has no record of |
| `MISSING` | the engine expects a position the exchange does not have |
| `SIZE_MISMATCH` | both agree it exists, but disagree on size |

Any of the three halts new entries by default, because all three mean the
engine is reasoning about the wrong book; the findings name the exact
instrument, in the logs and in the dashboard's health panel. Paper bots skip
this entirely — they have no exchange positions, so every position they
opened would read as `MISSING`.

**On greek units:** delta is the one greek this engine treats as a hard
limit, because its scale is unambiguous — Deribit reports it on the standard
[-1, +1] convention (verified against live data), so signed delta × contracts
is genuinely "how many coin of directional exposure am I carrying". Vega,
gamma and theta are aggregated and reported, but their caps default to
**off**: Deribit reports them in its own units, and turning one into a hard
rejection means committing to a unit interpretation this engine has not
independently verified. That stays an explicit opt-in rather than a default.

### What gets streamed

All pricing comes from the websocket (`ticker.<instrument>.100ms`): bid/ask,
sizes, mark IV, greeks, underlying. REST is used only for things that aren't
prices — the instrument catalogue (startup + every 5 min), a one-off index
price to bootstrap the strike filter, and order placement.

Deribit lists ~870 BTC options; the engine streams the subset it could
plausibly trade, using two bands:

| Flag | Default | Meaning |
|---|---|---|
| `--stream-strike-pct` | `0.35` | add strikes within ±35% of spot |
| `--stream-keep-pct` | `0.45` | keep already-streaming strikes out to ±45% |
| `--stream-max-dte` | `400` | skip far-dated expiries |

Measured on the live book: ~34% less message volume (567 → 373 msg/s), and
identical trades in a live A/B — same strikes, same sizes.

Two details worth knowing before tuning these:

**±35% is the tightest *safe* add band, not a conservative one.** Strategies
scan the ~20 strikes nearest the money, which on the widest-spaced expiries
reaches 31% from spot. Narrowing to ±25% would start cutting into the
strategy's own window and silently change which trades exist.

**The gap between the bands is hysteresis, not slack.** With one boundary, a
strike sitting on it is added and dropped every sync as spot jitters across —
measured at 268 subscribe/unsubscribe ops from a ±1% wobble that ended where
it started. Two bands cut that by 97–99%, at the cost of carrying a slightly
larger subscription set (the steady state drifts toward the keep band).

**Anything you hold a position in is always streamed**, filter regardless. An
unsubscribed leg can't be marked to market, so its stop-loss would silently
stop firing.

### Monitoring

`engine/monitoring/` runs off the same per-cycle portfolio view the risk
decisions use, so what gets reported is exactly what the engine acted on.

- **Health** — feed staleness (on a monotonic clock), cycle latency, and
  consecutive-error streaks. The failure this exists to catch is the quiet
  one: socket still connected, loop still running, but the book stopped
  updating ten minutes ago and every strategy is now pricing against a
  frozen chain.
- **Alerts** — severity-tagged and throttled per code, because a *condition*
  (stale feed, halted book) re-fires every cycle and unthrottled would bury
  everything else. Suppression counts ride along on the next delivery.
  `CRITICAL` is never throttled. Sinks are pluggable (`LogSink` by default,
  `CallableSink` for webhooks).
- **Metrics** — a `PortfolioSnapshot` with realized/unrealized P&L, equity,
  drawdown, greeks, per-strategy and per-expiry breakdowns, and win rate.
  Logged as a one-line status every `--status-interval` seconds:

```
BTC@66,540 | pos=3 margin=0.4200 | unreal=+0.0031 real_today=+0.0000 equity=+0.0031 dd=0.0000 | delta=+0.412 vega=+0.00 | closed=1 win=100%
```

## Quickstart

Install dependencies:

```bash
pip install -r requirements.txt
```

Start the web control panel, then open <http://127.0.0.1:8787>:

```bash
python3 run_webui.py
```

Or drive a single engine from the terminal:

```bash
python3 run_engine.py --currency BTC --strategies short_put,iron_condor
```

List the available strategy names:

```bash
python3 run_engine.py --list-strategies
```

Watch a live option chain in the terminal (read-only, never trades):

```bash
python3 Data_Feeder/print_option_chain.py BTC
```

## Control panel

`run_webui.py` serves a browser UI for everything the CLI does, plus the
things a terminal is bad at — running several bots at once, watching their
logs side by side, and seeing performance without grepping.

- **Bots** — each one is a saved config (strategy set, risk limits, market,
  execution mode). Start and stop them independently; they run concurrently
  in one process, each with **its own position and risk-state files**.
- **Configuration** — every risk limit and scan parameter as a form. The form
  is generated from `FIELD_SPECS` in `webui/bot_config.py`, so adding a
  setting is a dataclass field plus one line in that table — no frontend
  change.
- **Logs** — live per-bot tail, filterable by level. Bots are separated by a
  context variable rather than logger name, since they all share the engine's
  loggers.
- **Overview / Positions** — health, cycle latency, alerts, open legs,
  realized and unrealized P&L, win rate.

Two deliberate frictions carry over from the CLI:

**Live trading needs a typed confirmation.** Switching a bot to `LIVE` is not
enough; starting it opens a dialog that requires typing `LIVE`, and the API
rejects the start without an explicit `confirm_live` flag (HTTP 428). The
engine's own `confirm_live` guard still applies underneath.

**Credentials are write-only.** Keys are stored `0600` under `state/`, and
*no* endpoint returns them — the UI only ever shows a masked hint. A panel
that re-displays an API secret turns any future XSS into key theft.

The server binds to `127.0.0.1` and has **no authentication**. It can start
live trading and reach the credential store, so only expose it beyond
localhost behind an authenticating proxy or an SSH tunnel — `--host` warns
loudly when you do.

It is stdlib-only (`http.server`, vanilla JS, no build step). For a
single-user localhost panel that is entirely sufficient, and it means no
framework version to keep in step with the engine.

Useful flags (`python3 run_engine.py --help` for the full list):

| Flag | Default | Meaning |
|---|---|---|
| `--currency` | `BTC` | `BTC` or `ETH` |
| `--strategies` | short_put,short_call,bull_put_spread,bear_call_spread,iron_condor | comma-separated |
| `--max-positions` | `5` | concurrent position cap |
| `--max-positions-per-expiry` | `3` | concentration cap per settlement date |
| `--max-position-margin` | `0.3` | per-trade margin cap **and sizing budget**, in coin |
| `--max-portfolio-margin` | `1.5` | total open margin cap, in coin |
| `--max-daily-loss` | `0.5` | daily realized-loss breaker, in coin |
| `--max-drawdown` | `2.0` | peak-to-trough equity halt, in coin |
| `--max-delta` | `5.0` | absolute net portfolio delta cap |
| `--max-vega` | off | absolute net portfolio vega cap (opt-in) |
| `--min-dte` / `--max-dte` | `1` / `365` | days-to-expiry bounds |
| `--max-contracts-per-trade` | `5.0` | hard size ceiling regardless of budget |
| `--status-interval` | `60` | seconds between one-line status logs (0 disables) |
| `--reconcile-interval` | `300` | seconds between position checks against Deribit (0 = startup only, live only) |
| `--no-halt-on-mismatch` | — | report a book that disagrees with Deribit instead of halting |
| `--reset-risk-halt` | — | clear a persisted halt and exit |
| `--reject-unbounded-loss` | off | refuse any strategy whose max_loss is unbounded |
| `--testnet` | off | use `test.deribit.com` |
| `--live --confirm-live` | off | **place real orders** (see Safety model above) |

## Available strategies

Directional: `short_put`, `short_call`, `long_call`, `long_put`
Vertical spreads: `bull_call_spread`, `bear_put_spread`, `bull_put_spread`, `bear_call_spread`
Volatility: `straddle`, `short_straddle`, `strangle`, `short_strangle`
Wings: `iron_condor`, `iron_butterfly`

Every strategy implements the same contract (`engine/strategy_base.py`):

```python
class Strategy(Protocol):
    type: StrategyType
    def find_opportunities(self, *, ctx, expiry, config) -> List[Opportunity]: ...
```

Strategies return every valid candidate, unranked - filtering/sorting/ranking is
the scanner's job (`engine/scanner.py`), not the strategy's. This keeps strategies
trivial to add: implement `find_opportunities`, register the class in
`engine/strategies/__init__.py`, done. Everything downstream (scanner, risk
manager, execution, portfolio) is strategy-agnostic.

**Known scope limit**: every current strategy operates on a single expiry.
Calendar/diagonal spreads (different expiries) would need a new protocol variant
taking the whole chain instead of one expiry slice - not built, since nothing here
needs it yet, but the seam is clean.

## Testing

```bash
pip install -r requirements-dev.txt
pytest tests/engine/
```

230+ tests, all synthetic/mocked - no live network calls, no API keys required.
Covers strategy P&L math (including the coin-settlement edge cases above), the
scanner's filter/sort logic, every risk limit and the sizing arithmetic, greek
aggregation signs, kill-switch persistence across restarts, alert throttling,
health-status transitions, portfolio metrics, mark-to-market, execution
rollback on partial multi-leg failure, and the websocket client's
reconnect/heartbeat logic (via a fake `websockets.connect`).

Test fixtures date their expiries relative to *now* rather than pinning a
literal date - a fixed expiry silently becomes an impossible state (Deribit
never serves expired instruments) the moment that date passes, which is a
tidy way to have a suite fail for reasons unrelated to the code.

If your environment has a broken pytest plugin fighting for autoload (e.g. an
unrelated `langsmith` install), run with `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1`.

For a coverage report:
```bash
pytest tests/engine/ -p pytest_cov --cov=engine --cov=Data_Feeder --cov-report=term-missing
```

## Configuration

`config_manager/config.yaml` holds Deribit API credentials (only needed for
`--live`) and a `testnet` flag. **Treat this file as a secret** - make sure it
stays out of version control if it has real keys in it (see `.gitignore`).

Everything else - which strategies run, risk limits, currency, execution mode -
is CLI-driven via `run_engine.py`, not YAML, so `run_engine.py --help` is always
the authoritative reference for what's configurable.

## Credentials

`config_manager/config.yaml` holds Deribit API credentials and is **read only
when placing a real order** — paper mode never touches it, so you can run the
whole engine without filling it in.

```bash
cp config_manager/config.example.yaml config_manager/config.yaml
```

It is gitignored. If it was tracked before, untrack it once:

```bash
git rm --cached config_manager/config.yaml
```

The control panel keeps its own credential store (`state/credentials.json`,
mode `0600`, never returned by any endpoint) — that's the better place for
keys if you're using the UI.

## Deploying to a server

See [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) for the full runbook - sizing
measured against a live feed, a one-command installer, systemd unit, log
rotation, and how to reach the panel safely over an SSH tunnel.

```bash
sudo git clone https://github.com/FarhanKardan/deribit_engine.git /opt/deribit-engine
sudo /opt/deribit-engine/deploy/install.sh
```

## Docker

```bash
docker compose up
```

Starts the control panel on <http://127.0.0.1:8787>. `state/` is mounted so
bots, positions and risk halts survive a restart.

The port is bound to `127.0.0.1` deliberately: the panel has no
authentication and can start live trading, so publishing it network-wide
would hand those capabilities to anything that can reach the host.

For a single headless engine instead of the UI:

```bash
docker compose --profile headless up engine
```

The image's default `CMD` runs paper mode. Override `command:` to change
strategies or risk limits — never bake `--live` into an image default.
