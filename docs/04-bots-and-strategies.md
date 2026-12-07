# 04 — Trading Bots & Strategies

## 1. How real platforms implement bots

There are four main patterns in the industry. Most platforms support more than one.

### A. Broker API: "bring your own bot"
The bot is a program **you** run (on your PC or a cloud server) that talks to the broker over an API.
- **Interactive Brokers** (TWS API / Client Portal API), **Alpaca** (REST + WebSocket), **Tradier**,
  **Schwab API**, **OANDA v20**, every crypto exchange (REST + WebSocket, often with CCXT on top).
- Institutions use **FIX**.
- The platform only sees orders. It has no idea a bot exists.
- Alpaca and IBKR give paper accounts the **same API** as live accounts, so the same bot code runs on both
  by switching a URL/key.

### B. Hosted scripting language inside the platform
The platform gives you a language and an editor, runs your code on its own data, and draws results on charts.
| Platform | Language | Model |
|---|---|---|
| TradingView | **Pine Script** | Bar-by-bar script, `strategy.entry()/exit()`, built-in "Strategy Tester" backtest. Live trading via alerts → webhooks → broker |
| MetaTrader 4/5 | **MQL4/MQL5** (C++-like) | "Expert Advisors" with `OnInit/OnTick/OnDeinit`. Strategy Tester with tick modelling. Huge in forex |
| NinjaTrader | **NinjaScript** (C#) | `OnStateChange/OnBarUpdate/OnOrderUpdate`. Strategy Analyzer + optimiser |
| cTrader | **C#** cBots | `OnStart/OnBar/OnTick/OnStop` |
| thinkorswim | thinkScript | Mostly studies, scans and conditional orders |
| QuantConnect | Python / C# (open-source **LEAN** engine) | `Initialize()` + `OnData(slice)`, cloud backtests, paper and live deployment to many brokers |

### C. Pre-built "bot templates" with parameters
Common on crypto exchanges and retail apps (Binance, Pionex, Kraken, 3Commas, Bitsgap):
**Grid bot**, **DCA bot**, **rebalancing bot**, **TWAP/iceberg** execution, **trailing** take-profit. The user
fills in a form (range, grid count, budget) and the platform runs a fixed algorithm.

### D. No-code / visual builders
Rules such as "IF RSI(14) < 30 AND price > SMA(200) THEN buy 10%", built with dropdowns or blocks.
Examples: Composer, Capitalise.ai, TradingView alert conditions, some brokers' "conditional orders".
Internally these compile to the same event-driven engine.

**VoidTrader will support all four**, in this order: A + B together (they share one SDK), then C, then D.

---

## 2. Anatomy of a bot (what every engine has in common)

Under every syntax, all of these engines share one **event-driven lifecycle**:

```
initialize()            # once: choose symbols, timeframes, indicators, parameters, schedules
   │
   ▼
on_bar(bar) / on_tick(quote|trade)     # every new data point → compute signals → maybe place orders
on_order_update(order) / on_fill(fill) # react to fills, cancels, rejects
on_schedule(...)                       # e.g. "every day 15:55 ET: flatten positions"
   │
   ▼
on_stop()               # cleanup: cancel orders, optionally close positions
```

Parts of a full trading system (whether a bot has all of them shows how serious it is):
1. **Universe selection**: which instruments to trade (fixed list, screener, top-N by volume)
2. **Signal / alpha**: when to buy or sell (indicators, patterns, statistics, ML)
3. **Position sizing**: how much (fixed qty, % of equity, volatility-based, Kelly fraction)
4. **Risk management**: stop-losses, max position, max daily loss, max drawdown, exposure limits
5. **Execution**: order type choice (market vs limit), splitting large orders (TWAP/VWAP), timing

## 3. Common strategy families (good example bots for us to ship)

| Family | Idea | Example |
|---|---|---|
| Trend following | Ride momentum | SMA/EMA crossover, Donchian breakout, MACD |
| Mean reversion | Overextended prices snap back | RSI < 30 buy, Bollinger Band touches |
| Breakout | Trade range escapes | Opening Range Breakout |
| Statistical arbitrage | Related assets diverge, then converge | Pairs trading (e.g. KO/PEP), cointegration |
| Grid | Buy dips, sell rips inside a range | Crypto grid bot |
| DCA | Buy fixed $ at intervals | Weekly BTC/SPY accumulation |
| Rebalancing | Maintain target weights | 60/40, risk parity |
| Market making | Quote both sides, earn spread | Needs L2 + queue model to simulate honestly |
| ML / AI | Model predicts returns | Gradient boosting on features, needs careful validation |

## 4. The professional workflow: research → backtest → paper → live

```
 Idea ─► Backtest (historical) ─► Out-of-sample / walk-forward test ─► Paper trade (live data, fake money) ─► Live (real money, tiny size)
```

**Backtesting** replays history through the strategy. Two styles:
- **Vectorised** (pandas/NumPy over whole arrays): very fast and great for research, but can't model
  order handling realistically.
- **Event-driven** (replays events one at a time through the real OMS + fill engine): slower but realistic,
  and the **same code runs live**. → **We build event-driven**, and may offer a vectorised "quick scan" later.

**Backtest pitfalls our engine must guard against or warn about:**
| Pitfall | What it is | Our guard |
|---|---|---|
| Look-ahead bias | Using data not yet available (e.g. today's close at today's open) | Engine only exposes data ≤ simulated clock. Bars are delivered only after they close |
| Survivorship bias | Testing only on stocks that still exist today | Use datasets that include delisted symbols. Warn when absent |
| Overfitting | Tuning parameters until they fit noise | Walk-forward optimisation, out-of-sample split, show # of trials run |
| Unrealistic fills | Filling at close/mid, no costs | Same conservative fill engine + commissions as live paper |
| Ignoring costs | Fees/spread/borrow ignored | Commission & slippage models on by default |
| Corporate actions | Split looks like a crash | Use adjusted data for signals, raw data for fills |

**Performance metrics** we report (the standard set):
total & annualised return (CAGR), volatility, **Sharpe**, **Sortino**, **max drawdown** & duration, Calmar,
win rate, profit factor, avg win/loss, expectancy, # trades, exposure %, turnover, alpha/beta vs benchmark (SPY),
equity curve, drawdown chart, monthly returns heatmap, trade list.

## 5. VoidTrader's bot design

### 5.1 Strategy SDK (Python) — built in Phase 5a

The SDK lives in `backend/voidtrader/sdk/`; working examples are in `sdk/examples/`. This bot uses most of it:

```python
from voidtrader.sdk import Strategy, Bar, Fill, OrderSide, TimeInForce
from voidtrader.sdk.indicators import SMA, ATR

class SmaCross(Strategy):
    # Parameters are declared → UI auto-generates a form, optimiser can sweep them
    fast: int = 20
    slow: int = 50
    risk_per_trade: float = 0.01      # 1% of equity

    def initialize(self):
        self.symbol = self.add_instrument("AAPL", exchange="XNAS")
        self.subscribe_bars(self.symbol, timeframe="5m")
        self.fast_ma = SMA(self.fast)
        self.slow_ma = SMA(self.slow)
        self.atr = ATR(14)
        self.schedule.every_day("15:55", self.flatten)  # New York time, trading days

    def on_bar(self, bar: Bar):
        self.fast_ma.update(bar.close); self.slow_ma.update(bar.close); self.atr.update(bar)
        if not self.slow_ma.ready:
            return
        pos = self.portfolio.position(self.symbol)
        if self.fast_ma.value > self.slow_ma.value and pos.qty == 0:
            stop_dist = 2 * self.atr.value
            qty = self.sizing.risk_based(self.risk_per_trade, stop_dist)
            self.orders.bracket(self.symbol, OrderSide.BUY, qty,
                                take_profit=bar.close + 3 * stop_dist,
                                stop_loss=bar.close - stop_dist)
        elif self.fast_ma.value < self.slow_ma.value and pos.qty > 0:
            self.orders.close_position(self.symbol)

    def on_fill(self, fill: Fill):
        self.log.info(f"Filled {fill.qty} @ {fill.price}")

    def flatten(self):
        self.orders.cancel_all(); self.orders.close_all()
```

What the SDK gives a strategy (`self.` ...):

| | |
|---|---|
| **Parameters** | Typed class attributes with defaults (`fast: int = 20`). Set with `--param fast=10`; later the UI builds a form and the optimiser sweeps them |
| **Data** | `add_instrument(symbol)`, `subscribe_bars(symbol, "1m"/"5m"/"15m"/"1h"/"1d")` (several symbols and timeframes allowed), `history(symbol, n)`, `price(symbol)`, `now` |
| **Indicators** | `voidtrader.sdk.indicators`: SMA, EMA, RSI, MACD, BollingerBands, ATR, VWAP, Highest, Lowest, Stochastic, ADX. Feed one value or bar at a time; `.value` is None until `.ready` |
| **Orders** | `orders.buy/sell` (market, or limit with `limit=`), `market`, `limit`, `stop`, `stop_limit`, `trailing_stop(percent= / amount=)`, `bracket(take_profit=, stop_loss=)`, `oco`, `cancel`, `cancel_all`, `close_position`, `close_all`, `target_percent`. Each returns an `Order` handle whose `status`, `filled_qty`, `avg_price` update as the broker works it |
| **Account** | `portfolio.cash / equity / buying_power`, `portfolio.position(symbol)` (qty, avg price, unrealized P&L), `portfolio.positions()` |
| **Sizing** | `sizing.percent_of_equity(0.1)`, `sizing.risk_based(0.01, stop_distance)` (fixed-fractional) — both capped by buying power and rounded to the lot size |
| **Time** | `schedule.every_day("15:55", fn)` (New York time, trading days), `schedule.every(minutes=30, fn=...)` |
| **Output** | `log.info(...)`, `plot("name", value)` (custom series in the report) |
| **Events** | `initialize`, `on_start`, `on_bar(bar)`, `on_fill(fill)`, `on_order(order)`, `on_end` |

Handlers are ordinary synchronous methods. An order is a *request*: it's sent when the handler returns
and its fill arrives later through `on_fill` — exactly as with a real broker. Prices and quantities are
floats in the SDK and exact decimals inside the broker (quantities round down to the lot size, prices
to the tick).

### 5.2 Two ways to run a strategy

1. **Hosted** (pattern B): upload/edit the strategy in the VoidTrader UI. The platform runs it in a sandboxed
   worker process attached to a paper account, or in the backtester.
2. **External** (pattern A, Phase 6b): code in any language trades through VoidTrader's **public REST +
   WebSocket API**, which is Alpaca's Trading API v2 and Market Data API served for one paper account per
   API key (`/api/bot`, headers `APCA-API-KEY-ID` / `APCA-API-SECRET-KEY`). alpaca-py and other Alpaca
   clients work by changing the base URL, so a bot practised here can move to a real Alpaca account
   unchanged — a big plus for a practice platform. Keys can be read-only, and carry guardrails (below).

### 5.3 Bot runtime & controls (Phase 6a)
- **One bot = one paper account.** A bot is a strategy's code, class and parameters frozen at creation
  ("Run live on paper" on a backtest report copies exactly what was backtested), bound to its own paper
  account so its P&L is isolated. Only one running bot per account. "Use the strategy's latest code" updates
  a stopped bot.
- **Processes.** The `bots` service (`voidtrader bots`) is a supervisor. It reconciles each bot's *desired*
  state from the database every 5 s (and at once on a Redis `bots:control` message) and runs one child process
  per bot (`python -m voidtrader.bots.child`). The child holds the user code and speaks JSON lines over
  stdin/stdout: it gets `bar`, `order`, `fill` and `account` messages and sends back `submit`, `cancel`, `log`
  and `plot`. Everything trusted (instrument lookups, market-data subscriptions, guardrails, the OMS) stays in
  the supervisor. `print()` in the bot goes to its log.
- **Same timing as the backtester.** Closed bars are delivered at the bar's close plus a 2 s grace, using
  the same bar-span rules (a stock's daily bar closes at 4pm New York; extended hours optional). Before going
  live the bot replays its last N *warm-up* bars (default 200) through `on_bar` with orders ignored
  (`self.is_warming_up` is true), so indicators start ready.
- **Risk guardrails, enforced by the platform**, not the bot: orders per day (default 200), largest order
  and largest position (notional, off by default), daily loss (default 5% of the day's starting equity) and
  drawdown from the bot's P&L peak (default 25% of starting capital). An order over a limit is rejected and
  reported to the bot through `on_order`; a loss limit stops the bot *and closes its positions*; 10
  consecutive rejections stop it. Loss limits are checked every 15 s.
- **Kill switch.** Stop a bot: its working orders are canceled and, if asked, its positions are closed at
  market (orders tagged "close out"). "Stop all bots" does the same for every bot. Close-out runs in the API
  itself, so it works even when the supervisor is down.
- **Bot dashboard.** Status, live P&L and equity curve, custom plots (`self.plot`), positions, the bot's
  orders with their tags, the log, guardrails and run settings, and a staleness warning when the heartbeat
  (every 10 s) stops.
- **Backtest vs live** (Phase 6c). Each start records a *run* (code, class, parameters, warm-up, extended
  hours; ended by a stop, a service shutdown, or, if the service died, at the last heartbeat). A
  consistency check replays a period of those runs in the backtester from the account's state at its start
  (cash, and positions with their cost, from the ledger) with the same warm-up, then matches the replay's
  orders to the bot's live ones and reports what differs and why. The backtester gained two settings for
  this, available to any backtest: `warmup_bars` and `initial_positions`.
- **Crash handling.** An exception in user code stops that bot only; its working orders are canceled, its
  positions kept, and the message with the line number is shown. A handler that runs longer than
  `VT_BOT_HANDLER_TIMEOUT` (30 s) is treated the same. Bad symbols and invalid parameters fail at start.
- **Restart safety.** On SIGTERM the supervisor pauses its bots *without* canceling their orders and leaves
  them desired-running; on start it resumes every such bot, which re-reads its positions and working orders
  from the broker before trading. Orders are re-synced every 30 s in case an update was missed. A bot that
  dies within a minute of starting is retried with backoff (5 s doubling to 5 min).

**What the sandbox is and isn't.** Each child runs as the unprivileged `vtbot` user (when the supervisor is
root, as in Docker) with a scrubbed environment (no API keys or database URLs), a 1 GiB address-space limit,
64 open files and no core dumps. That stops a buggy bot from crashing the platform, eating memory, or reading
secrets from the environment. It is **not** isolation against hostile code: the child can still open network
connections (Postgres and Redis are reachable on the Docker network, guarded only by their passwords) and
read world-readable files. For a single-user, self-hosted v1 running your own code that is acceptable; running
other people's code would need one container per bot with no network (see architecture §9).

### 5.4 Template bots (pattern C) & visual builder (pattern D)
- Templates are just SDK strategies with a parameter form: Grid, DCA, Rebalance and TWAP are built
  (`voidtrader/sdk/examples/`); Trailing-TP is a single order type (a trailing stop) rather than a bot.
- **The reported classics** are templates too, each citing its source and saying honestly what people
  report and where it fails: `trend_filter.py` (hold while above the 200-day average, Faber 2007),
  `dual_momentum.py` (Antonacci's GEM), `momentum_rotation.py` (best N funds by momentum, optional trend
  filter, GTAA-style), `rsi2_pullback.py` (Connors' RSI(2)) and `donchian_breakout.py` (Turtle channels).
  They trade daily bars, where the edges people report live; on 1- to 5-minute bars the same rules mostly
  trade noise and pay fees.
- **Suggested settings.** A strategy can declare `presets = {"label": {"param": value, ...}}` in its class
  (a plain class attribute, not a parameter). The code inspector reads it without running the code, drops
  unknown names and wrong types, and the run form offers the presets in a "Suggested settings" list.
- **Warm-up in backtests.** `warmup_bars` (API, CLI `--warmup`, run form; the form defaults to 300) feeds
  that much history through `on_bar` before the start with orders ignored, exactly as a live bot warms up,
  so a strategy needing a 200-day average or 12 months of momentum trades from day one and its backtest
  starts in the same state as the bot. "Run live" carries the backtest's warm-up over.
- The visual builder produces a rule tree (JSON) that a generic `RuleStrategy` interprets. The same engine,
  backtester and risk controls apply.
- **Webhook signals** (Phase 6b): a secret URL per webhook (`POST /api/hooks/<token>`) accepts
  TradingView-style alerts (`{"symbol":"AAPL","action":"buy","qty":10}`, sent as text/plain, or a text line
  like `buy 10 AAPL`), as real traders use them to bridge Pine Script to brokers. Actions: buy, sell, close
  (cancel the symbol's orders and flatten), cancel; optional order type, limit/stop prices, time in force,
  take-profit/stop-loss (a bracket), extended hours and a client order id against repeats. Symbols may be
  spelled the TradingView way (`COINBASE:BTCUSD`, `NASDAQ:AAPL`). A webhook can have a default quantity and
  an allow-list of symbols, can be paused, and logs every signal with its outcome. 30 signals a minute.
- **Guardrails for API keys and webhooks** are the live-bot ones applied per order: orders per day,
  largest order, largest position, and a daily loss limit after which only orders that reduce a position
  are accepted until the next day (a drawdown limit needs continuous watching, so it is for hosted bots).

### 5.5 Optimisation (Phase 5c)
Grid or random search over parameters, then **walk-forward** analysis: optimise on window N, test on N+1, roll.
Results are shown as a heatmap, with out-of-sample performance next to in-sample results.

- **Search space.** The values to try per parameter (from/to/step, a list, or both booleans); the rest keep
  their base value. *Grid* tries every combination (at most 500); *random* draws `samples` of them, with a fixed
  seed so the same request gives the same sets.
- **Objective.** One metric to maximise: Sharpe (default), Sortino, Calmar, total return, CAGR, profit
  factor, expectancy or max drawdown (closest to zero). Results with fewer than `min_trades` round trips are
  not ranked, since two lucky trades can produce any Sharpe ratio.
- **Windows.** With `folds` = F and `ratio` = R, the period is cut into R + F equal units. Window *i* searches on
  R units (rolling; or from the start when *anchored*) and tests on the next unit. The test units follow each
  other, so chained they cover the last F/(R+F) of the period. Each test starts fresh (starting cash, no
  positions), and indicators warm up inside it.
- **Read-out.** Per window: the winner, its in-sample and out-of-sample objective and return. Overall: the
  chained out-of-sample curve and metrics against the benchmark, and the *walk-forward efficiency* (mean
  out-of-sample CAGR ÷ mean in-sample CAGR; about 50% or more suggests the parameters capture something real,
  near or below zero means the search fitted noise). The last window's winner is what you would trade next.
- **Execution.** One run (`POST /api/v1/optimizations`, `kind = "optimize"`) in the backtest queue. The job
  process downloads the data once, then spreads the backtests over a pool of `VT_OPTIMIZE_WORKERS` processes.
  Each is a full backtest through the simulated broker, but only its metrics are kept. The report is the run's
  JSON report.

### 5.6 The backtester (Phase 5a)

`voidtrader backtest my_bot.py --symbol AAPL --tf 5m --start 2024-12-01 --end 2026-12-01` replays history
through **the same broker code** that live paper trading uses — not a simplified copy:

1. A private in-memory database gets a fresh paper account (cash or `--margin`) and the instruments the bot
   adds. Orders go through the real order checks (buying power, margin, shorting rules, price collars) and
   fill in the real fill engine (fees, ledger, tax lots, bracket/OCO logic, DAY-order expiry).
2. **Bars become ticks.** Each bar of the finest subscribed timeframe is replayed as four moments: open, the
   nearer extreme, the other extreme, close (a bar that closed up is assumed to have dipped first). At each
   moment there's a quote `--spread-bps` wide around the price plus a trade print. A stop inside the bar's range
   triggers; a limit fills if the price traded through it.
3. **No look-ahead.** The bot sees a bar only once it has closed. Orders sent from `on_bar` meet the *next* tick,
   so a market order fills at the next bar's opening ask/bid, never at the close it just saw.
4. **Sessions.** US stocks replay the regular session (09:30–16:00 New York) unless `--extended-hours`; a daily
   stock bar opens at 09:30 and closes at 16:00. Crypto runs around the clock.
5. **Report.** Equity is marked at every bar close. The report has the standard metrics (§4), the round-trip
   trade list, monthly/yearly returns, a benchmark (SPY for stocks, the coin itself for crypto) with alpha and
   beta, and warnings about what the test can't know. `--out report.json` saves everything (equity and drawdown
   curves, trades, fills, plots, logs).

History comes from the same providers as the charts (Alpaca split-adjusted bars, Coinbase) and is cached on
disk as Parquet, one file per symbol/timeframe/month, so only the first run downloads.

**In the browser (Phase 5b).** The Bots page stores strategies in the database and edits them with Monaco.
The server parses the code without running it to build the parameter form and flag syntax errors. Pressing
Run queues a backtest; each one runs in its own process (`python -m voidtrader.backtest.job <id>`, at most
`VT_BACKTEST_MAX_CONCURRENT` at a time) with a snapshot of the code, writes progress to the database every
second and saves the report as JSON under `data/reports/`. REST: `/api/v1/strategies`,
`/api/v1/strategies/inspect`, `/api/v1/strategy-templates`, `/api/v1/backtests` (create, list, get, cancel,
delete) and `/api/v1/backtests/{id}/report`. The strategy is your own code and runs with the server's
permissions, the same as the CLI; proper sandboxing arrives with live bots in Phase 6.

**Read results with suspicion.** Survivorship bias (only today's symbols exist), dividends not credited,
fills from bars instead of real ticks, and above all *overfitting*: if changing `fast` from 20 to 22 turns a
great result into a bad one, the edge was noise. Phase 5c adds walk-forward testing for exactly this reason.
