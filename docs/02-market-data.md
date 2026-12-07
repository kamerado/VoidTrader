# 02 — Market Data: Can We Get All the Real Data, Reliably?

**Short answer:** Yes, for a personal practice platform. You can get real, reliable data for US stocks/ETFs,
forex and crypto for free or a modest monthly fee. You can **not** cheaply get *every* market in the world
in real time with full depth. And if you ever let **other people** use the app, the data licensing rules
change completely (see §5).

> Provider names, plans and prices change often. Treat the numbers below as rough orders of magnitude
> and check each vendor's current pricing page before committing.

---

## 1. Kinds of data we need

| Data | What it is | Used for |
|---|---|---|
| **Reference data** | List of instruments: symbol, name, exchange, asset class, currency, tick size, lot size, shortable?, etc. | Search, validation, order rules |
| **Real-time quotes (L1)** | Best bid/ask + sizes | **Fills**, order ticket, watchlists |
| **Real-time trades** | Each print: price, size, time, venue, conditions | Charts, last price, limit-order trade-through |
| **Depth (L2)** | Book price levels | Depth-of-market UI, realistic slippage |
| **Bars / candles (OHLCV)** | Aggregated: 1s/1m/5m/1h/1d | Charts, indicators, bot signals |
| **Historical data** | All of the above, in the past | Backtesting, chart history |
| **Calendars** | Trading days, sessions, holidays, early closes | Order validity, DAY expiry, bots |
| **Corporate actions** | Splits, dividends, symbol changes, delistings | Adjust positions and history |
| **Fundamentals / news** (optional) | Earnings, financials, headlines | Screeners, context |

---

## 2. Free vs delayed vs real-time

- **Delayed (15 min)**: free almost everywhere. Useless for a trading sim, because you'd be filling
  orders against stale prices.
- **Free real-time, partial**: some brokers give free real-time data from **one exchange** only. For
  example, Alpaca's free tier streams **IEX** quotes and trades. IEX is a real exchange, but it carries
  only about 2–3% of US volume, so its bid/ask is often wider than the true NBBO and its volume numbers
  look tiny. It's fine for learning and development, but slightly unrealistic.
- **Real-time consolidated (SIP / NBBO)**: the "true" US price across all exchanges. Costs money
  (roughly tens to a couple hundred $/month for a personal, non-professional plan).
- **Crypto**: real-time, full order book, **free**, straight from the exchange's public WebSocket.
- **Forex**: free real-time streaming prices from a broker practice account (e.g. OANDA's demo API),
  or paid aggregator feeds.

---

## 3. Candidate providers (by asset class)

### US stocks & ETFs
| Provider | Real-time | History | Notes |
|---|---|---|---|
| **Alpaca Market Data** | Free: IEX only. Paid: full SIP | Years of bars, trades and quotes | Also a broker with its own paper trading API, so its API is a good model to copy. **Recommended starting point.** |
| **Polygon.io** (rebranded **Massive** in 2025) | Paid tiers, SIP, WebSocket | Deep tick history, flat files | Developer favourite. Also covers options, forex, crypto and indices |
| **Databento** | Direct exchange feeds, very high quality | Tick-level, usage-based pricing | Professional grade. Great for serious backtests |
| **Interactive Brokers API** | Real-time with a funded account + data subscriptions | Limited history pacing | Needs a real IBKR account |
| **Tiingo / Finnhub / Twelve Data / Alpha Vantage** | Varies, often IEX-based or limited | Daily/intraday bars | Cheap or free. Good for daily data, fundamentals and backups |
| **Yahoo Finance (yfinance)** | No (unofficial, delayed) | Daily bars | **Not an official API.** Can break or be blocked anytime. OK for quick experiments only |

### Forex
| Provider | Notes |
|---|---|
| **OANDA v20 API (practice account)** | Free demo account, real-time streaming bid/ask, history. **Recommended.** |
| Polygon/Massive, Twelve Data, Finnhub | Aggregated FX quotes, paid tiers |
| Dukascopy | Free historical tick data, popular for FX backtesting |

### Crypto
| Provider | Notes |
|---|---|
| **Coinbase Advanced Trade / Exchange WebSocket** | Free, real-time, L2. US-friendly. **Recommended.** |
| Kraken, Binance (geo-restricted in the US; use Binance.US), Bybit, OKX | All free public WebSockets |
| CCXT (library) | Unified API over 100+ exchanges. Handy for REST/history |

### Futures & options (later)
| Provider | Notes |
|---|---|
| Databento | CME futures and OPRA options, usage-based |
| Polygon/Massive | Options (OPRA) plans |
| IBKR | With a funded account |

---

## 4. Reliability: what goes wrong and how we handle it

Real data feeds fail in predictable ways. Our ingestion layer must expect these:

| Problem | Mitigation |
|---|---|
| WebSocket disconnects | Auto-reconnect with backoff. Re-subscribe. Mark data **stale** in the UI and **reject new fills** on stale quotes |
| Gaps after reconnect | Backfill missed bars via REST |
| Rate limits (REST) | Central rate limiter per provider, caching, batching |
| Bad ticks / outliers | Sanity filters (price jumps beyond X%, crossed/locked quotes) |
| Provider outage | Provider abstraction lets us **fail over** to a secondary source |
| Corporate actions | Daily job pulls splits/dividends and adjusts positions and cached history |
| Survivorship bias in backtests | Use datasets that include **delisted** symbols. Otherwise backtests only see the "winners" |
| Look-ahead bias | Backtester only exposes data with timestamp ≤ simulated now |
| Timezones | Store everything in **UTC** with nanosecond/microsecond timestamps. Convert only in the UI |

**Design rule: provider adapters.** All providers sit behind one internal interface
(`subscribe_quotes`, `subscribe_trades`, `get_bars`, `get_instruments`, ...) and emit our own normalised
`Quote` / `Trade` / `Bar` objects. Nothing outside the adapter knows which vendor we use, so switching
from free IEX to paid SIP is a config change.

**History vs live (as built).** Alpaca's free plan streams IEX only, but it may *query* SIP history for
anything older than 15 minutes. So the Alpaca adapter has two settings: `VT_ALPACA_FEED` (live stream and
snapshots, default `iex`) and `VT_ALPACA_HISTORY_FEED` (bars for backtests, charts and bot warm-up,
default `sip`). A history request is split: bars that ended more than 16 minutes ago come from SIP, the
rest from the live feed, so a bar is never stored half-built from delayed data. If Alpaca answers 403 to
SIP, the adapter switches history to the live feed for good and logs it. The backtest cache keeps SIP
history apart from IEX history (`bars/alpaca-sip/...` vs `bars/alpaca/...`). SIP daily bars start in
2016; IEX's start in mid-2020. A consequence for backtest-vs-live checks on stocks: live bots trade on
IEX prices while the replay uses SIP bars, which typically differ by a basis point or two.

**Fan-out:** we connect to each provider **once** and redistribute internally (via Redis pub/sub or similar)
to the UI, the fill simulator and all bots. Most vendors limit concurrent connections and subscriptions.

---

## 5. Licensing: the gap most people miss

Exchange data is **licensed property**. Every exchange (and the SIP plans) charges fees and sets rules for
how its data can be displayed or redistributed. Vendors pass these rules on to you in their terms of service.

- **Personal use (just you, your own API key):** the vendor's personal/non-professional plan covers you. ✅
- **Showing real-time data to other users** (friends, a public website): this is **redistribution**. It
  usually needs a business plan with the vendor and exchange agreements, per-user fees, and tracking each
  user's **professional vs non-professional** status. This is where real platforms spend serious money. ⚠️
- **Delayed data** (15 min+) has much looser redistribution rules, but it's useless for a trading sim.
- **Crypto exchange data** is generally much more permissive, but read each exchange's terms.

**Decision for VoidTrader:** v1 is a **single-user, self-hosted** app (runs on your machine/server with your
own API keys). If it ever goes multi-user/public, licensing becomes a separate workstream (see Roadmap
Phase 9). A common workaround real "social" sim platforms use is **bring-your-own-API-key**: each user
connects their own data subscription.

---

## 6. Storage

| Data | Store | Why |
|---|---|---|
| Bars, trades, quotes (time series) | **PostgreSQL + TimescaleDB** (hypertables, compression) | SQL + fast time-range queries, one DB to run |
| Bulk historical datasets for backtests | **Parquet files** (queried with DuckDB / Polars) | Columnar, extremely fast, cheap |
| Hot latest quote per symbol | **Redis** | Microsecond reads for the fill engine and UI |
| Accounts, orders, fills, ledger | **PostgreSQL** | ACID transactions. Money must never be lost |

Quote volume estimate: a full US SIP stream is billions of messages per day, so **don't store every
quote for every symbol**. Store bars for everything, and ticks only for the watchlist and the symbols our
bots trade.

---

## 7. Recommended data plan by phase

| Phase | Stocks | Crypto | Forex | Cost |
|---|---|---|---|---|
| Dev / MVP | Alpaca free (IEX real-time + historical bars) | Coinbase public WS | OANDA practice | **$0** |
| Realism upgrade | Alpaca paid SIP *or* Polygon/Massive stocks plan | same | same | ~$ tens–low hundreds/mo |
| Serious backtesting | Databento or Polygon/Massive flat files (tick history incl. delisted) | Exchange archives / Tardis-style vendors | Dukascopy | usage-based |
| Options/futures | Polygon/Massive options or Databento OPRA/CME | — | — | more |
