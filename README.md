# VoidTrader

A **paper-trading platform** that behaves like a real broker: it streams **real market data** (stocks/ETFs,
crypto, forex, and later options and futures), simulates realistic order execution against live bid/ask
prices, and tracks a **fake balance** that rises and falls with your trades. It includes a full
**bot/strategy framework** with backtesting and live paper deployment, modelled on how real platforms
(QuantConnect/LEAN, NinjaTrader, MetaTrader, Alpaca, IBKR) do it.

No real money is ever involved.

## Status
✅ **Phase 2 (simulated broker) complete.** Live market data (Coinbase crypto, Alpaca US stocks),
watchlists and live charts, plus a paper broker: $100,000 fake balance, market/limit/stop/stop-limit
orders filled against the real bid/ask, positions with FIFO cost basis, realized/unrealized P&L, and
a double-entry ledger that reconciles to the cent.
Next: Phase 3 (the trading UI: order ticket, positions, orders, portfolio). See the [roadmap](docs/05-roadmap.md).

## Getting started

Works on **Linux, macOS and Windows**. You need **Docker** (Docker Desktop on Windows/macOS,
Docker Engine + Compose plugin on Linux) and **git**.

**1. Create your `.env`** (holds your API key; never committed)

Linux / macOS:
```sh
cp .env.example .env
sed -i.bak "s|^VT_API_KEY=.*|VT_API_KEY=$(openssl rand -hex 32)|" .env && rm .env.bak
```
Windows (PowerShell):
```powershell
Copy-Item .env.example .env
(Get-Content .env) -replace '^VT_API_KEY=.*', "VT_API_KEY=$(-join ((48..57)+(97..122) | Get-Random -Count 48 | % {[char]$_}))" | Set-Content -Encoding utf8 .env
```

**2. Start everything**
```sh
docker compose up --build -d
```
First start runs database migrations and downloads the instrument list (falls back to a small
built-in list if offline).

**3. Open** <http://localhost:8080> and sign in with the `VT_API_KEY` from `.env`.
API docs: <http://localhost:8000/api/v1/docs>.

Stop with `docker compose down` (add `-v` to also delete the database).

### Turning on US stock data (optional, free)

Crypto works out of the box. For stocks and ETFs:

1. Create a free account at <https://alpaca.markets> (no deposit needed).
2. In the dashboard, switch to **Paper Trading** and generate an **API key** (key ID + secret).
3. Put them in `.env`:
   ```
   VT_ALPACA_KEY_ID=your-key-id
   VT_ALPACA_SECRET_KEY=your-secret
   ```
4. `docker compose up -d` (restarts the backend and the `marketdata` worker with the keys).

The free plan streams the **IEX** exchange only (real prices, but ~2–3% of US volume, so spreads look
wider and volume smaller than on a real broker). `VT_ALPACA_FEED=sip` switches to the paid
consolidated feed. Details: [docs/02-market-data.md](docs/02-market-data.md).

### Trying the broker before the trading UI exists

Until Phase 3 adds the order ticket, trade from the interactive API docs:

1. Open <http://localhost:8000/api/v1/docs>, click **Authorize**, paste your `VT_API_KEY`.
2. `GET /accounts` → copy the id of the **Paper** account.
3. `GET /instruments?q=BTC-USD` → copy the instrument id.
4. `POST /orders` with e.g. `{"account_id": "…", "instrument_id": "…", "side": "buy", "qty": "0.01"}`.
5. `GET /accounts/{id}`, `/positions`, `/orders`, `/fills`, `/activity` show the result.

Rules worth knowing: market orders fill at the ask (buys) / bid (sells) and are refused when the quote
is stale or the spread is over 5% (use a limit order); crypto pays 0.60% taker / 0.40% maker fees;
cash accounts can't short or borrow; `POST /accounts/{id}/reset` starts over.

### How live data flows

```
Coinbase / Alpaca ──WS──► marketdata worker ──► Redis (latest quotes + pub/sub) ──► API /stream ──WS──► browser
                               └─► closed bars ──► TimescaleDB ◄── history cache ◄── provider REST ◄── API /bars
```
The worker streams every watchlist symbol plus whatever a chart is open on, merges updates
(at most ~5 per second per symbol are forwarded), reconnects with backoff after drops, and the UI
reloads history after a reconnect so gaps fill in.

### Developing without rebuilding containers

Run only Postgres + Redis in Docker, and the app natively with hot reload. Needs
[uv](https://docs.astral.sh/uv/) and Node.js 22+.

```sh
docker compose up -d db redis

# terminal 1 — backend on :8000
cd backend
uv sync
uv run alembic upgrade head
uv run voidtrader seed --if-empty
uv run uvicorn voidtrader.api.app:create_app --factory --reload

# terminal 2 — live market-data worker
cd backend
uv run voidtrader marketdata

# terminal 3 — frontend on :5173 (proxies /api and the WebSocket to :8000)
cd frontend
npm install
npm run dev
```

### Tests & checks
```sh
cd backend  && uv run pytest && uv run ruff check . && uv run mypy voidtrader
cd frontend && npm test && npm run lint && npm run build
```
CI (`.github/workflows/ci.yml`) runs all of these on **Ubuntu and Windows**, then boots the full
Docker stack on Linux as a smoke test.

### Useful commands
| Command | What it does |
|---|---|
| `uv run voidtrader seed --source live` | Refresh instruments from Nasdaq Trader + Coinbase (marks delisted ones inactive) |
| `uv run voidtrader seed --source fixture` | Load the small offline instrument list |
| `uv run voidtrader marketdata` | Run the live market-data worker outside Docker |
| `uv run alembic revision --autogenerate -m "..."` | Create a DB migration after changing models |

## Documentation
| Doc | What's inside |
|---|---|
| [01 — How markets work](docs/01-how-markets-work.md) | Exchanges, order books, brokers, NBBO, sessions, forex/crypto/futures/options, order lifecycle, how paper trading works |
| [02 — Market data](docs/02-market-data.md) | Can we get real data reliably? Providers, costs, reliability, **licensing**, storage |
| [03 — Architecture](docs/03-architecture.md) | Tech stack and why, system design, modules, data model, fill engine, accounting |
| [04 — Bots & strategies](docs/04-bots-and-strategies.md) | How real platforms do bots, strategy lifecycle, backtesting pitfalls, our SDK design |
| [05 — Roadmap](docs/05-roadmap.md) | Phased plan with acceptance criteria. MVP = Phases 0–3 |
| [06 — Glossary](docs/06-glossary.md) | Trading terms in plain English |

## Stack
Python 3.13+ + FastAPI + SQLAlchemy · PostgreSQL/TimescaleDB · Redis · TypeScript + React + Vite ·
Docker Compose. Planned: Parquet/DuckDB (backtests), TradingView Lightweight Charts (Phase 1).

```
backend/    Python: voidtrader/{core,refdata,marketdata,watchlists,api}, Alembic migrations, tests
frontend/   React + TypeScript UI
docs/       planning & reference docs
```

## Guiding principles
1. Real data, simulated broker, simulated venue, kept as separate layers.
2. Fill at **bid/ask**, never "last". Realism is configurable and conservative by default.
3. One engine for backtest and live paper trading (same strategy code, same fill logic).
4. Double-entry ledger, `Decimal` money, UTC timestamps.
5. Order model follows industry (FIX) conventions, so skills and bots transfer to real platforms.
