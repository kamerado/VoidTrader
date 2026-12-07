# 05 — Roadmap

Each phase ends with something **usable**. "Done when" lists the acceptance criteria.
Asset-class order: **crypto first** (free, real-time, 24/7, easy to test), then **US stocks/ETFs**,
then **forex**, then **options/futures**.

---

## Phase 0: Foundations ✅ (done 2026-11-30)
- Repo layout, `uv` + `npm`, Docker Compose (Postgres+TimescaleDB, Redis), CI on Ubuntu + Windows (lint, type-check, tests, Linux compose smoke test)
- `core`: Decimal money/price types, UTC clock abstraction (`LiveClock` / `SimClock`), event bus, IDs, config/secrets
- `refdata`: Exchange + Instrument tables. Seeded from Nasdaq Trader (all US-listed stocks/ETFs) and Coinbase (crypto pairs), with an offline fixture fallback
  - *Moved to Phase 4:* trading calendar/session tables, which only matter once orders depend on market hours
- FastAPI skeleton with health check, OpenAPI docs, API-key auth. React app shell with routing and dark theme

**Done when:** `docker compose up` starts everything, and the UI shows an instrument search backed by the DB. ✔ Verified on Windows and in Linux containers.

**Known follow-ups:** search ranking uses heuristics until Phase 1 brings volume data to rank by popularity. The
UI signs in with the API key stored in the browser, which is fine for single-user self-hosting; real
session auth arrives with multi-user (Phase 9). `shortable`/`marginable` flags are defaults until a broker feed (Alpaca assets) supplies real ones (done in 4c).

## Phase 1: Real market data ✅ (done 2026-11-30)
- Market-data adapter interface + normalised `Quote / Trade / Reference / Bar` events
- Adapters: **Coinbase** (crypto: `ticker` for quotes, `matches` for every trade, REST candles), **Alpaca** (stocks: IEX free tier or SIP, REST bars + snapshots + WS)
- Separate `marketdata` worker: subscription manager (watchlists + `md:want` keys from open charts), Redis fan-out with conflation, feed status/staleness, reconnect with backoff + jitter
- Bars: built live for 1m/5m/15m/1h/1d from trades. The history endpoint is a read-through cache over provider REST with coverage tracking (only gaps are fetched; this also backfills after outages). Stored in a TimescaleDB hypertable
  - *Changed from plan:* every timeframe is fetched from the provider rather than aggregated from 1m, because providers serve all of them and it avoids heavy aggregation queries
- UI: **watchlists** (add/remove, live last/change/bid/ask with tick flashes), **candlestick chart** (Lightweight Charts) with 5 timeframes, live forming bar, SMA 20 / EMA 50 / VWAP / RSI 14 / volume, OHLC readout, feed-status badges, history reload after reconnect

**Done when:** I can watch BTC-USD and AAPL tick live on a chart and in a watchlist, and history loads instantly.
✔ Verified live for crypto (Coinbase). Stocks verified with real Alpaca keys on 2026-11-30 (after the close): IEX
quotes, previous close, 1m/1h/1d history, and live trade/quote streaming via Alpaca's 24/7 test stream. Regular-hours
IEX ticks not yet observed (IEX trades 08:00–17:00 ET).

**Known follow-ups:** stock trade-condition filtering (odd lots, out-of-sequence prints shouldn't move OHLC); a Coinbase
`level2` book for depth/DOM (Phase 9); 1d bars for stocks include extended hours on the IEX feed; bar retention/compression policies.

## Phase 2: Simulated broker core ⭐ ✅ (done 2026-11-30)
- `accounts`: paper accounts with starting balance, **double-entry ledger** (cash / securities-at-cost / realized P&L / fees / capital), positions, FIFO tax lots (buy commissions in cost basis), realized/unrealized P&L, equity, buying power
- `oms`: FIX-style order model and states, `client_order_id` idempotency, full `OrderEvent` audit trail (rejected orders kept with reason)
- Order types: **market, limit, stop, stop-limit**. TIF: **DAY, GTC, IOC, FOK**
- Fill engine (`broker/engine.py`, runs inside the market-data worker so it sees every tick): market at bid/ask; limits taker-on-arrival / maker-at-limit when resting, trade-through rule; stops trigger on quote or trade; account-level locking so cancels and fills never race
- Fees: US stocks $0, crypto 0.60% taker / 0.40% maker (configurable `VT_BROKER_*`)
- `risk`: buying power (incl. working orders), no short selling (cash account), tick/lot validation, **market orders refused on stale quotes or spreads > 5%** (e.g. IEX after the close)
- API: accounts (create/deposit/withdraw/reset), orders (place/cancel/replace/list/detail), fills, positions, activity. Stream: `subscribe_account` for order/fill/balance updates
- DAY expiry: 16:00 New York for stocks (weekends skipped), midnight UTC for crypto

**Done when:** I can buy 0.1 BTC and 10 AAPL, see the fill at the real ask, see the position's P&L move
with the live market, sell it, and see realised P&L and the balance change correctly. Ledger sums reconcile
exactly (automated test).
✔ Automated scenario test reconciles to the cent. Verified live on 2026-11-30 against Coinbase (fill at the exact
ask, sell at the bid, ledger = cash). Stock fills await a market-hours check (IEX was closed; the stale-quote guard
correctly refused the order).

*Changed from plan / known gaps (most land in Phase 4):* no partial fills (orders fill completely);
market orders outside market hours are refused rather than queued for the open; USD-quoted
instruments only (no FX conversion yet); holidays not modelled for DAY expiry; no fat-finger price collars.

## Phase 3: Trading UI → 🎯 MVP ✅ (done 2026-11-30)
- Order ticket: buy/sell, market/limit/stop/stop-limit, quantity or $ amount, Bid/Ask/Last quick-fill, TIF, live
  estimate of price, fee (same rounding as the server), cost/proceeds and buying power; mirrors every server check
  (lot/tick multiples, stale quote, wide spread, short selling, buying power) before you submit
- Chart: working orders as BUY/SELL LMT/STP lines and the position's average cost; **drag an order line to move it**;
  **Alt+click** the chart to put that price in the ticket
- Account panel under the chart (resizable): Positions (live P&L at the bid, one-click Close with confirm), Orders
  (cancel, click a price to edit it), History (with reject reasons), Fills; live summary strip
- Toasts for fills, rejections, expiries and system cancels (from the account stream)
- Portfolio page: summary cards, P&L curve (1D–All, from one-a-minute equity snapshots), allocation, account manager
  (create, rename, deposit/withdraw, reset, delete)
- Top bar account switcher with live equity and today's P&L; keyboard shortcuts B / S (side) and / (symbol search)

**Done when:** practicing trading feels like a real platform for crypto and US stocks. **This is the MVP.**
✔ Verified live on 2026-11-30 with Coinbase prices: market buy from the ticket → fill toast, position with live P&L
and average-cost line; Alt+click limit order → order line; dragged the line → order replaced; canceled; closed the
position from the panel → realized P&L; Portfolio page and account switching.

*Not yet / follow-ups:* extended-hours shading for stocks (needs the Phase 4 calendar); bracket/OCO orders from the
ticket (Phase 4 order types); keyboard-driven order entry beyond B/S.

## Phase 4: Realism pack (in four parts) ✅ (done 2026-12-05)

### 4a: Market hours & fill realism ✅ (done 2026-12-03)
- **US market calendar** computed for any year (NYSE Rule 7.2 holidays incl. observed days and Good Friday;
  13:00 early closes; `VT_MARKET_EXTRA_CLOSURES` for unscheduled closures). Sessions: pre 04:00, regular 09:30-16:00,
  after-hours until 20:00 ET. Matches the published 2025-2027 calendars (tests)
- **Session-aware orders**: stock orders only execute in regular hours unless they're limit orders flagged
  `extended_hours`; market orders placed while closed are **queued for the open** (like real brokers); IOC/FOK while
  closed are canceled; DAY orders expire at the regular close (or 20:00 for extended-hours orders), skipping holidays
- **Size-limited fills** (`VT_BROKER_FILL_MODEL=size_limited`, default): a fill takes no more than the displayed size
  at the bid/ask, or the size of the trade that crossed a resting limit, rounded down to the lot size — large orders
  fill in pieces; FOK needs the whole size, IOC takes what's there. The same displayed size is never used twice.
- **Quote-based fills require a live quote** (no filling against a stale after-hours quote); zero prices from the feed
  mean "no quote on that side"
- **Regulatory fees** on stock sales (SEC Section 31 + FINRA TAF, configurable — verify current rates)
- **Price guards**: limits more than 10% through the market and stops on the wrong side of the market are refused
- UI: market-status badge (chart + ticket), Extended-hours option in the ticket, explanations when an order will
  wait, pre/after-hours candle shading on intraday stock charts, EXT tag on orders

*Not covered:* trading halts / LULD (needs Alpaca's status channel); early-close days aren't shaded differently.

### 4b: Advanced orders ✅ (done 2026-12-03)
- **Trailing stop** (by amount or %): the stop follows the bid (sells) / ask (buys), never moves back, rounds to the
  tick in the safe direction, triggers into a market order. The moving stop is saved at most once a second and
  shown live on the chart
- **Bracket** (entry + take-profit + stop-loss), **OTO** (entry + one exit), **OCO** (limit + stop exits for a position
  you hold). Exit legs are `held` until the entry fills, then activate for the filled quantity (a partially filled
  entry that's canceled activates them for what filled); an entry that never fills cancels them. OCO members cancel
  each other on any fill or cancel, and share one reservation of shares
- Validation mirrors Alpaca's rules (take-profit above / stop-loss below the entry for buys, DAY/GTC only, no
  extended hours); held legs can be modified before the entry fills
- UI: Trail order type with a starting-stop preview, Exits section (bracket/OTO) and OCO stop for sell limits,
  TP/SL/TRAIL lines on the chart (held legs grey), order-class tags and leg markers in the Orders tab

*Deferred:* MOC/LOC (needs official closing-auction prices); fractional / notional stock orders (needs each stock's
fractionable flag from a broker feed).

### 4c: Margin & short selling ✅ (done 2026-12-05)
- **Margin accounts** (create one, or switch a cash account in Portfolio). Reg-T: positions held overnight need 50%
  (2x). Maintenance: 25% of longs / 30% of shorts (FINRA 4210, incl. $5 / $2.50-per-share minimums for cheap shorts),
  or the broker's per-stock rate. Below $2,000 equity a margin account can't borrow. Crypto is never marginable
- **Day-trading rules** (`VT_BROKER_DAY_TRADING_RULES`): `intraday` (default) — FINRA's 2026 intraday margin standard,
  which replaced the pattern-day-trader rule on 2026-06-04: intraday positions only need maintenance margin (~4x);
  `pdt` — the old rule (4x only with $25,000+, otherwise a 4th day trade in 5 trading days is refused), which brokers
  may keep until 2027-10-20; `none` — Reg-T 2x only. Day trades are flagged on fills and counted either way
- **Short selling**: signed positions and FIFO lots (a short lot's cost is minus its net proceeds); proceeds credited
  to cash; shorts marked at the ask. One order can't flip long↔short (Alpaca's rule); crypto and non-borrowable stocks
  are refused. **Real flags** (shortable, easy-to-borrow, marginable, per-stock maintenance %) come from Alpaca's assets
  API on every API start (`voidtrader assets`)
- **Margin desk** (in the worker): maintenance call when equity < requirement (due in 2 trading days); immediate
  liquidation below 75% of it; Reg-T call at the close for intraday leverage still held (3 trading days); liquidation
  cancels working orders and closes the positions that free the most margin (+10%) with market orders
- **Financing** charged daily: margin interest on borrowed cash (7%/yr, /360) and borrow fees on shorts
  (0.3%/yr easy-to-borrow, 15%/yr hard-to-borrow) — all configurable
- UI: account type (create / switch), margin stats (leverage, maintenance, excess, day trades), margin-call banner and
  toasts, "Sell short" / "Buy to cover" labels, margin requirement in the ticket, short tags, SHORT/COVER chart lines

*Simplified:* intraday leverage uses live equity (brokers use the previous close); no locates or Rule 201 short-sale
restriction; real HTB borrow rates vary daily per stock (we use one rate). Dividends owed while short came with 4d.

### 4d: Corporate actions ✅ (done 2026-12-05)
- **Announcements** from Alpaca's corporate actions API (same free keys), refreshed every 6 hours for the past week
  and the next 45 days: splits, reverse splits, stock dividends, cash dividends, symbol changes, cash / stock /
  stock-and-cash mergers, spin-offs and worthless removals (`voidtrader corporate-actions` fetches them by hand)
- **Applied by the worker** just after midnight New York on the ex/effective date, before pre-market trading. Only
  positions held before that day's open (by tax lot) and orders entered before it are affected, so a late run
  can't double-apply
- **Splits / stock dividends**: shares scale, total cost stays; stock fractions are paid as *cash in lieu* at the
  post-split price. **Cash dividends**: earned on the ex-date as a receivable (counted in equity), paid on the
  payable date; **shorts owe them**. **Mergers**: cash deals close the position at the deal price; stock deals swap
  it for the acquirer's shares, carrying cost basis and holding period (cash parts split the basis by value).
  **Spin-offs**: new shares with the basis split by market value. **Symbol changes** keep the position and history.
  **Worthless removals** write the position off
- **Open orders (FINRA Rule 5330)**: dividends lower buy limits and sell stops by the dividend; forward splits scale
  quantity up and prices down; reverse splits, mergers and delistings cancel open orders
- **Prices on split day**: quotes and trades from before the ex-date are scaled to post-split terms until new
  trades arrive, so P&L, margin and the fill engine never see a 10x jump. Stock charts are now **split-adjusted**
  (the cached history is refetched after each split)
- UI: "Corp. actions" tab (what each event did to the account, pending dividends with their pay date), "Dividends
  due" in the account summary, upcoming ex-dividend dates / splits / mergers in the order ticket, toasts

*Simplified:* no dividend withholding tax or DRIP; "do not reduce" orders aren't offered; rights offerings, unit
splits and redemptions aren't simulated; when an acquirer or spun-off company isn't listed here its shares are
valued at $0 (mergers) or the event is skipped (spin-offs).

**Done when:** a margin account behaves the way IBKR/Schwab paper accounts do on the cases we document
in tests (short, margin call, split, dividend, DAY order expiry at close).

## Phase 5: Strategy SDK + backtester

### 5a: SDK + backtester ✅ (done 2026-12-05)
- **Strategy SDK** (`voidtrader.sdk`): a `Strategy` base class with typed parameters (`fast: int = 20` — later the UI
  builds a form from them and the optimiser sweeps them), hooks (`initialize`, `on_start`, `on_bar`, `on_fill`,
  `on_order`, `on_end`), order helpers (market, limit, stop, stop-limit, trailing stop, bracket/OTO, OCO, cancel,
  close position, target percent), portfolio access (cash, equity, buying power, positions), sizing helpers
  (percent of equity, fixed-fractional risk), a scheduler (`every_day("15:55", ...)`, `every(minutes=30, ...)`),
  logging and custom plot series. Multi-symbol and multi-timeframe
- **Indicators**, streaming and O(1) per bar, matching TradingView's formulas: SMA, EMA, RSI, MACD, Bollinger Bands,
  ATR, VWAP, Highest/Lowest, Stochastic, ADX
- **Event-driven backtester** that reuses the real order system and fill engine on a private in-memory database:
  the same validation, buying-power and margin checks, fees, ledger and tax lots as live paper trading. Each bar
  becomes four ticks (open → low/high → close) with a configurable spread, so stops and limits inside a bar's range
  fill realistically. A strategy sees a bar only after it closes and its orders fill from the next tick — **no
  look-ahead**. US stocks trade in the regular session only (or with extended hours); daily stock bars map to the
  open and close. Cash or margin accounts (margin calls, interest and borrow fees are applied)
- **Historical data** cached as Parquet, one file per symbol/timeframe/month (`data/bars/...`): finished months are
  downloaded once, so repeated backtests don't touch the network
- **Report**: total return, CAGR, volatility, Sharpe, Sortino, max drawdown and its duration, Calmar, best/worst day,
  round-trip trades with win rate, profit factor, average win/loss, expectancy and holding time, time in market,
  turnover, fees, benchmark comparison (SPY for stocks) with alpha/beta/correlation, monthly and yearly returns, and
  warnings about what the test can't know (survivorship bias, dividends). JSON for tools and a text summary
- **CLI**: `voidtrader backtest my_bot.py --symbol AAPL --tf 5m --start 2024-12-01 --end 2026-12-01 --out report.json`
- Examples: `sdk/examples/sma_cross.py` (trend following), `sdk/examples/rsi_reversion.py` (mean reversion with a
  risk-sized bracket stop)
- Ledger balances are now kept as running totals (migration 0009), so balance checks don't slow down as an account's
  history grows. This took a 2-year backtest from 24 to 16 seconds, and it speeds up long-lived live accounts too

**Result:** SMA cross on 2 years of AAPL 5-minute bars (38,675 bars, 448 round trips): 16–19 seconds once the data
is cached (Windows and the Linux container give identical results), about 30 seconds on the first run including the
download.

*Simplified:* fills come from bars, not ticks (the path inside a bar is assumed); dividends aren't credited (bars are
split-adjusted); margin checks run hourly in a backtest (live: every few seconds); the strategy file runs as ordinary
Python, so only load strategies you trust.

### 5b: Backtests in the UI ✅
- **Bots page** (`/bots`): strategies are saved in the database and edited in the browser with Monaco (Python
  highlighting, completions for the SDK, Ctrl+S). New strategies start from a blank template or the examples
- **Parameter form generated from the class**: the code is parsed on the server (never run) to find strategy
  classes, typed parameters, their defaults and `#:` help comments, and syntax errors, which are marked in the
  editor as you type
- **Runs from the UI**: period presets, cash or margin account, spread, fill model, benchmark. Each run executes in
  its own Python process (a slow or crashing bot can't affect the server and can be canceled), at most two at a
  time with the rest queued; progress is shown live. Runs keep a copy of the code they ran, survive a server
  restart (queued runs resume) and store their report under `data/reports/`. A failing run reports the error with
  only the strategy's own traceback lines and points the editor at the line (migration 0010)
- **Report page**: headline metrics, equity vs the benchmark with a drawdown pane, price candles with buy/sell
  markers, custom `self.plot()` lines, monthly returns heatmap, all metrics with explanations, trade list, open
  positions, log and warnings
- **Compare** up to six runs: overlaid return curves and a metrics table with the better value highlighted

### 5c: Optimisation and more examples ✅
- **Optimise** mode in the run form: tick parameters to vary (from / to / step for numbers, a list for text, both
  values for booleans), search every combination or a random sample, rank by Sharpe, Sortino, Calmar, return,
  CAGR, profit factor, expectancy or smallest drawdown, and skip results with too few trades. Up to 500
  parameter sets and 2,000 backtests per optimisation
- **Walk-forward analysis** (on by default): the period is cut into windows; each searches on an in-sample stretch
  and tests the winner on the out-of-sample stretch right after it (rolling or anchored). The report shows each
  window's in-sample vs out-of-sample result side by side, the out-of-sample curves chained into one equity
  curve against the benchmark, and the walk-forward efficiency (out-of-sample ÷ in-sample return per year),
  with a plain-language verdict on overfitting. Plain optimisations are labelled as in-sample
- Report extras: a sensitivity heatmap (objective by two parameters) to tell a broad good region from a lucky
  spike, every parameter set ranked, and **Backtest these parameters** for a full report of the winner
- An optimisation is a run like any other (same queue, cancel, restart recovery; migration 0011). Its backtests
  are spread over `VT_OPTIMIZE_WORKERS` processes (default 4): 21 one-hour backtests of two years of AAPL took 9
  seconds. Canceling stops the workers too. Data is downloaded once up front so workers don't fetch the same
  months, and the current month is kept in memory for five minutes instead of being refetched by every run
- **Example strategies**: opening-range breakout (intraday, flat every night), pairs trading (KO/PEP z-score,
  margin), dollar-cost averaging (weekly/monthly), grid trading (limit-order ladder); seven templates in all
- *Deferred:* tick/quote history. The free data feeds don't provide historical quotes in a usable volume, and
  the four-ticks-per-bar replay is adequate for the strategies above; it returns if a real need appears

**Done when:** I write an SMA-cross bot, backtest it on 2 years of AAPL 5-min bars in under a minute, and get a full
report. ✅ (5a), and do the same from the browser. ✅ (5b), and can check whether its parameters are overfitted. ✅ (5c)

## Phase 6: Live paper bots
- ✅ (6a) Sandboxed bot runner (separate processes, resource limits), bound to dedicated paper (sub-)accounts
- ✅ (6a) Platform-enforced risk guardrails, kill switch, auto-stop on errors/limits
- ✅ (6a) Bot dashboard: status, P&L, equity, orders, logs, custom plots. State persistence + reconciliation on restart
- ✅ (6b) **Public bot API** (REST + WS, Alpaca-style) so external bots in any language can trade the paper accounts
- ✅ (6b) Webhook signal endpoint (TradingView-alert style)
- ✅ (6c) Template bots: Grid and DCA (5c examples), Rebalance, TWAP
- ✅ (6c) Backtest-vs-live consistency check: replay a bot's live period in the backtester and compare the fills

**6a as built:** a supervisor service (`bots` container) runs one child process per bot. The child holds the
user code and talks to the supervisor over stdin/stdout only (no database or Redis access); the supervisor
feeds it closed bars at the same moment the backtester would, places its orders through the normal OMS after
the guardrail checks, and records which orders are the bot's. The API only records the desired state
(running/stopped), so the kill switch's close-out works even when the supervisor is down.

**6b as built:** the public API *is* Alpaca's Trading API v2 and Market Data API (REST and both WebSocket
streams, JSON or msgpack), served under `/api/bot` for one paper account per API key — so alpaca-py and
other Alpaca clients work by changing the base URL, and a bot can later move to a real Alpaca account. A
test drives the real alpaca-py SDK against a running server. Webhooks accept TradingView-style JSON or a
one-line text command at a secret URL. Both apply guardrails as a gate on each order (order count and size,
and a daily loss limit after which only reducing orders pass).

**6c as built:** every live run is recorded with the exact code, parameters, warm-up and session setting it
ran (migration 0014). A check is a backtest run of kind "replay" (same queue, process isolation and report
as any backtest) that starts from the bot account's cash and positions at the period's start, rebuilt from
the ledger and fills, warms up on the same number of bars with orders ignored, and replays the period. Its
fills are then grouped per order and matched to the bot's live orders (same symbol and side, first fills
within one bar plus two minutes; closest pairs first). The report adds the side-by-side table, fill price
differences in basis points, the P&L of each set valued at the same final prices, the account's live
equity against the replay's, gaps when the bot wasn't running (orders there are "bot was off", not
differences), and a verdict (consistent / mostly / different / no trades yet) with reasons and, when live
fills are consistently worse, a suggested backtest spread. Templates: **Rebalance** (target weights,
daily to quarterly, with a drift band; sells first, buys once they fill) and **TWAP** (a quantity or dollar
amount in equal slices over a period, with an optional price limit, reported against the arrival price and
the period's average).
Replaying real live runs exposed three backtester edge cases, now fixed for every backtest: a bar that
opened before the start but closes after it is part of the run; an order sent on the last close still fills
on the ticks up to the end; and when several instruments get a quote at the same moment, handlers run after
all of them (an order sent when the first fills is no longer checked against the others' stale quotes).

**Done when:** the same SMA-cross code that was backtested runs live on paper for a week, unattended,
and its fills are consistent with what the backtester would have produced for that week.

**After 6c: strategy library.** Five daily-bar templates of the strategies people most often report working
(trend filter, dual momentum, momentum rotation, RSI(2) pullback, Donchian breakout), each with
"Suggested settings" (`presets` in the class, read by the code inspector); presets for the SMA crossover
(daily golden cross) and Rebalance (60/40, three-fund, permanent portfolio). Backtests take a warm-up like
live bots (form default 300 bars). Fixed on the way: daily benchmark closes were stamped at the bar's start
and so compared with the strategy's previous day, which made beta, alpha and correlation meaningless;
history downloads now fetch consecutive missing months in one request and retry rate-limit (429) answers;
the multi-asset templates size buys by what the broker holds back for fees and price moves (crypto buys
were being rejected). Stock history now comes from Alpaca's SIP feed (free for data older than 15 minutes; back to 2016
instead of IEX's mid-2020), with the newest minutes from IEX and an automatic fallback to IEX.

## Phase 7: Forex
- OANDA practice-account adapter (streaming prices + history)
- Forex account type: leverage, margin per position, pip value, lots, P&L conversion to base currency
- Daily **swap/rollover** at 17:00 NY, weekend gap handling, 24/5 sessions
- Spread-based commission model. Forex-specific order-ticket UI (lots, pips, SL/TP in pips)

**Done when:** EUR/USD, GBP/JPY etc. can be traded with leverage, and swaps/margin match a real broker's
published calculations in tests.

## Phase 8: Options & futures
- **Futures**: contract specs (multiplier, tick value, expiry), continuous-contract charts, daily mark-to-market, initial/maintenance margin, roll helper
- **Options**: option chains, Greeks & IV (Black-Scholes/Bjerksund-Stensland), multi-leg orders (verticals, iron condors), exercise/assignment/expiry processing, risk graphs
- Data adapters: Polygon/Massive options, Databento CME/OPRA

## Phase 9: Platform extras (pick and choose)
- Screeners / scanners, price & indicator **alerts**, news & fundamentals panel
- Level 2 / depth-of-market ladder (crypto first), time & sales
- **Visual (no-code) strategy builder**
- Replay mode: "trade a past day as if it were live" (uses the backtest engine, which makes good practice)
- Journal & analytics: tag trades, notes, stats by setup/time-of-day/symbol
- Desktop wrapper (Tauri), mobile-friendly layout
- **Multi-user / public**: auth, per-user accounts, leaderboards, **data licensing workstream** (see `02-market-data.md` §5),
  bring-your-own-API-key, per-bot containers, horizontal scaling

---

## Suggested order of work inside the MVP (Phases 0–3)

1. `core` money/time types + tests
2. Instrument master + Coinbase adapter → see live prices in a terminal
3. Ledger + accounts + positions (pure logic, heavily unit-tested)
4. OMS state machine + fill engine (pure logic, replay-tested with recorded quotes)
5. FastAPI endpoints + WebSocket streams
6. Frontend: watchlist → chart → order ticket → positions/orders panels
7. Alpaca stock adapter + basic US session check

Steps 3 and 4 are **pure logic without network access**, so they're the best place to invest in tests:
record a few minutes of real quotes once, then replay them in tests forever.
