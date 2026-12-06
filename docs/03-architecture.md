# 03 — Architecture & Tech Stack

## 1. What languages does the industry actually use?

There is no single "trading language". It depends on the layer:

| Layer | Industry standard | Why |
|---|---|---|
| Exchange matching engines, HFT | **C++**, Java, Rust, (FPGAs) | Microsecond/nanosecond latency |
| Broker back-ends, OMS, risk | **Java**, **C#/.NET**, Go, Kotlin | Robust, typed, mature ecosystems |
| Quant research, backtesting, strategy dev | **Python** (pandas, NumPy, Polars) | By far the most used language for strategy work |
| Retail bot platforms | Python (QuantConnect, Alpaca), **C#** (NinjaTrader, cTrader, QuantConnect LEAN), MQL (MetaTrader), Pine Script (TradingView) | |
| Trading UIs (web) | **TypeScript + React** | Nearly every modern web platform |
| Messaging | FIX, WebSocket, Kafka, Redis | |

We are a **simulator**. We don't need nanosecond latency: real retail orders take milliseconds to
travel anyway. What matters is correctness, development speed, and a strategy language that traders
actually use.

## 2. Chosen stack

| Concern | Choice | Reason |
|---|---|---|
| **Backend language** | **Python 3.13+** | One language for the platform *and* the bots. It's the industry's #1 strategy language, has the best data/quant libraries, and is fast enough with asyncio for a simulator |
| Web framework | **FastAPI** (REST + WebSocket) | Async, typed (Pydantic), auto-generated OpenAPI docs, so our API doubles as a "broker API" for bots |
| Money/precision | Python `Decimal`, `NUMERIC` in Postgres | **Never use floats for money or prices** |
| Data processing | **Polars** / pandas, NumPy | Backtests and indicators |
| Database | **PostgreSQL 17 + TimescaleDB** | Transactions for the ledger, hypertables for time series |
| Cache / pub-sub | **Redis** (or Valkey) | Latest quotes, internal fan-out of market data and order events |
| Backtest datasets | **Parquet** + **DuckDB** | Fast columnar historical data |
| **Frontend** | **TypeScript + React + Vite** | Industry standard for trading UIs |
| Charts | **TradingView Lightweight Charts** (open-source, Apache-2.0) | Fast financial charts. We add our own indicator overlays |
| UI state / data | TanStack Query, Zustand | |
| Grids (orders, positions) | TanStack Table (or AG Grid Community) | |
| Bot sandbox | Separate worker **processes**, later **containers** | User code must not be able to crash or tamper with the broker |
| Packaging / dev env | `uv` (Python), `npm` (JS), **Docker Compose** | Runs the same way on Windows/Mac/Linux |
| Testing | pytest, hypothesis (property tests), Vitest, Playwright | |

**If performance ever matters** (thousands of bots, tick-level backtests over years), the hot paths
(fill engine, backtest event loop) can be rewritten in **Rust** behind the same Python interface (via
PyO3). NautilusTrader, a real open-source trading platform, uses exactly this pattern. Don't do it upfront.

**Alternative considered:** C#/.NET end-to-end (like NinjaTrader/cTrader/LEAN). It's very good, but
strategy authors overwhelmingly prefer Python, and splitting the platform language from the bot language
doubles the work.

## 3. Shape of the system: a modular monolith first

Start as **one backend application with strict internal module boundaries**, not microservices. Each
module only talks to others through defined interfaces and events, so it can be split out later if needed.

```
                         ┌──────────────────────────── Web UI (React/TS) ───────────────────────────┐
                         │ charts · watchlists · order ticket · positions · orders · bots · reports │
                         └───────────────────────────────▲──────────────────────────────────────────┘
                                                REST + WebSocket
 External bots ─────────── REST + WebSocket ────────────┐│
 (like Alpaca/IBKR API)                                  ▼▼
┌────────────────────────────────────────── VoidTrader backend (FastAPI) ─────────────────────────────────────────┐
│                                                                                                                 │
│  ┌──────────────┐  quotes/trades/bars   ┌──────────────────────── SIMULATED BROKER ─────────────────────────┐   │
│  │ Market Data  │──────────────────────►│  OMS (orders, state machine) ─► Pre-trade Risk ─► Sim Exchange    │   │
│  │  - adapters  │        (Redis)        │        ▲                         (buying power,    (fill engine)  │   │
│  │  - normalise │                       │        │ execution reports        PDT, limits)          │         │   │
│  │  - fan-out   │                       │        └──────────────────────────────────────────────────┘         │   │
│  │  - history   │                       │  Accounts · Positions · Cash Ledger · P&L · Margin                 │   │
│  └──────▲───────┘                       └──────────────────────────────▲────────────────────────────────────┘   │
│         │                                                              │ same Broker interface                  │
│  Alpaca/Polygon/   ┌────────────────────────── STRATEGY ENGINE ────────┴───────────────┐   ┌──────────────────┐ │
│  Coinbase/OANDA    │ Strategy SDK · Indicators · Live runner (sandboxed) · Backtester  │   │ Scheduler        │ │
│                    └───────────────────────────────────────────────────────────────────┘   │ EOD, corp actions│ │
│                                                                                            │ DAY expiry, swaps│ │
│  Reference data: instruments · exchanges · calendars · fee schedules                       └──────────────────┘ │
└─────────────────────────────────────────────────────────────────────────────────────────────────────────────────┘
          PostgreSQL+Timescale (ledger, orders, bars)  ·  Redis (hot quotes, pub/sub)  ·  Parquet (backtest data)
```

### Modules

| Module | Responsibility |
|---|---|
| `refdata` | Instruments, exchanges, asset classes, tick/lot sizes, trading calendars & sessions, fee schedules |
| `marketdata` | Provider adapters → normalised `Quote/Trade/Bar/BookUpdate`. Subscription manager, staleness detection, history/backfill |
| `oms` | Order intake, validation, FIX-style state machine, order modifications, linked orders (bracket/OCO/OTO), trailing stops |
| `risk` | Pre-trade checks: buying power, max position, PDT, short-locate, price collars, kill switches |
| `simexchange` | **Fill engine**: decides when and at what price orders fill, from live quotes/trades (or historical ones in backtests). Pluggable slippage/fill models |
| `accounts` | Accounts, **double-entry cash ledger**, positions, cost basis, realised/unrealised P&L, margin, multi-currency |
| `corpactions` | Applies splits/dividends/symbol changes to positions and open orders |
| `strategy` | Strategy SDK, indicator library, live bot runner, backtester, performance analytics |
| `api` | REST + WebSocket for the UI and external bots. Auth, API keys |
| `scheduler` | Time-based jobs: session open/close, DAY order expiry, EOD snapshots, FX swaps, margin interest, borrow fees |

## 4. Core design principles

1. **Same interfaces for live and backtest.** The fill engine, OMS and accounts take a `Clock` and a
   `MarketDataSource`. In live mode those are wall-clock time and real feeds; in backtest mode they are
   simulated time and historical replay. **One set of trading logic and two drivers**, so the backtest and
   live-paper results agree. Professional platforms like LEAN and NautilusTrader are built this way.
2. **Event-driven.** Everything is an event: `QuoteEvent`, `OrderSubmitted`, `OrderAccepted`, `Fill`,
   `PositionChanged`. Components subscribe to events and never poll each other.
3. **The ledger is the source of truth for money.** Balances are never `balance = balance + x` on a row.
   Every cash movement is an immutable ledger entry (trade cost, commission, fee, dividend, interest, swap,
   deposit/reset), and balances are sums. This makes P&L auditable and bugs fixable. Real brokers work this way.
4. **Decimal everywhere for money and prices.** Floats produce rounding errors.
5. **UTC everywhere.** Exchange-local time only for session logic and the UI.
6. **Idempotency.** Every order has a `client_order_id`, so a retried request never places a duplicate order.
7. **Deterministic replay.** Given the same event stream, the system reaches the same state. That gives
   us tests and debugging, and powers the backtester.
8. **Realism is configurable, conservative by default** (see fill models below).

## 5. Core data model (first cut)

```
Exchange(id, mic, name, timezone, calendar_id)                -- MIC = ISO 10383 code, e.g. XNAS, XNYS
Instrument(id, symbol, exchange_id, asset_class, currency,
           tick_size, lot_size, multiplier, min_qty,
           shortable, marginable, status, expiry?, strike?, right?, underlying_id?)
TradingCalendar / Session(calendar_id, date, session_type, open_utc, close_utc)

Account(id, name, base_currency, account_type[cash|margin|forex],
        leverage, created_at, settings_json)
LedgerEntry(id, account_id, ts, currency, amount, type, ref_order_id?, ref_fill_id?, memo)
Position(account_id, instrument_id, qty, avg_cost, realized_pnl, opened_at)
PositionLot(account_id, instrument_id, qty, cost, opened_at)  -- for FIFO tax-lot accounting

Order(id, client_order_id, account_id, instrument_id, side, type, qty, limit_price?, stop_price?,
      trail_amount?, tif, status, filled_qty, avg_fill_price, parent_id?, oco_group?,
      source[ui|bot|api], strategy_run_id?, created_at, updated_at, reject_reason?)
OrderEvent(id, order_id, ts, exec_type, status, details_json)  -- full audit trail
Fill(id, order_id, ts, qty, price, liquidity[maker|taker], commission, fees)

Strategy(id, name, language, code/ref, params_schema)
StrategyRun(id, strategy_id, mode[backtest|paper], account_id, params, status, started_at, stopped_at)
EquitySnapshot(account_id, ts, equity, cash, margin_used)       -- for equity curves
```

## 6. The fill engine (most important component for realism)

Inputs: open orders + each new `Quote` / `Trade` / `BookUpdate` for that instrument.

**Default ("conservative") model:**

| Order | Fills when | Fill price |
|---|---|---|
| Market buy | Immediately if market open & quote fresh | **Ask** (+ slippage model if qty > ask size) |
| Market sell | Same | **Bid** (− slippage) |
| Limit buy @ L | Ask ≤ L (marketable) → fill now; or a trade prints **strictly below** L (trade-through) | min(L, ask) for marketable; L for resting |
| Limit sell @ L | Mirror image | |
| Stop buy @ S | Ask ≥ S (or trade ≥ S) → becomes market | as market |
| Stop-limit | Trigger as stop, then behaves as limit | |
| Trailing stop | Stop price ratchets with best price; then as stop | |

**Pluggable models** (configurable per account):
- `FillModel`: `TouchFill` (optimistic, like most retail sims) / `TradeThroughFill` (default) / `QueuePositionFill` (with L2: estimates queue ahead of you)
- `SlippageModel`: none / fixed bps / spread-proportional / **book-walk** (with L2) / volume-participation
- `PartialFillModel`: none / cap at X% of displayed size per update
- `LatencyModel`: add N ms between submission and eligibility to fill (real orders aren't instant)
- `CommissionModel`: zero / per-share (IBKR-style) / percentage (crypto maker/taker) / spread-markup (forex)
- Regulatory fees (SEC fee, FINRA TAF on sells), borrow fees, margin interest, FX swap: scheduler jobs/ledger entries

**Market-state rules:** reject or queue orders when the session is closed, the instrument is halted,
the quote is stale, or the price violates a collar (for example a limit price 50% away from the market).

## 7. Accounting rules

- **Equity** = cash + Σ(position market value) (for margin/forex: cash + unrealised P&L).
- **Unrealised P&L** marks longs at the **bid** and shorts at the **ask** (conservative), with a `last`/`mid` option.
- **Realised P&L** comes from **FIFO lots** by default (average-cost optional).
- **Buying power** depends on account type: cash (settled cash only), Reg-T margin (2×/4×), forex (leverage per pair).
- **Multi-currency:** positions in non-base currencies are converted at live FX rates for equity/margin.
  Realised P&L is booked in the instrument currency and optionally auto-converted.
- **Account reset / deposits:** a paper account can be reset or topped up (ledger entry `DEPOSIT`/`RESET`).
  That's the "fake balance".

## 8. Repository layout (planned)

```
VoidTrader/
├─ docs/                       # these documents
├─ backend/
│  ├─ pyproject.toml
│  └─ voidtrader/
│     ├─ refdata/  marketdata/  oms/  risk/  simexchange/  accounts/
│     ├─ corpactions/  strategy/  scheduler/  api/
│     └─ core/                 # events, clock, money/decimal types, ids, config
│  └─ tests/
├─ sdk/                        # pip-installable `voidtrader-sdk` for writing bots (local + remote)
├─ frontend/                   # React + TS + Vite
├─ strategies/examples/        # sample bots (SMA cross, RSI mean-reversion, grid, DCA, pairs)
├─ data/                       # local Parquet datasets (git-ignored)
└─ docker-compose.yml          # postgres+timescale, redis, backend, frontend
```

## 9. Security & safety (even for a sim)

- API keys for data vendors live in `.env` / a secrets store, **never** in git or sent to the browser.
- User bot code runs in a separate process per bot (Phase 6a): unprivileged `vtbot` user, scrubbed
  environment (no secrets), memory/open-file limits, a per-handler time limit, and no database or Redis
  client — it talks to the supervisor over stdin/stdout only. It is *not* yet network- or
  filesystem-isolated, so it guards against bugs, not hostile code. Later: one container per bot with no
  network, if VoidTrader ever runs code the owner didn't write.
- Platform API uses API keys (for bots) and session auth (for UI) from day one, even single-user.
- External bots (Phase 6b) get their own key pair per paper account (`VK…` id + secret), separate from the
  platform key: it can only see and trade that account, can be read-only, is rate-limited (200/min) and is
  revoked by deleting it. Secrets and webhook URL tokens are random, shown once, and stored only as SHA-256
  hashes. The webhook URL is public by design (TradingView can't send headers), so its token is the
  credential: rotate it if it leaks, and when exposing VoidTrader for webhooks, publish only `/api/hooks/`
  over HTTPS (tokens appear in reverse-proxy access logs unless those are configured not to log paths).

## 10. Open questions (decide when we reach them)

- Web app only, or also a desktop wrapper (Tauri/Electron)? → Default: web app, which works in a browser on any OS.
- Multi-user? → v1 single-user self-hosted (see data licensing in `02-market-data.md`).
- Options/futures margin model complexity → decide in Phase 8.
