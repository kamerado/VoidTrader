# VoidTrader

A **paper-trading platform** that behaves like a real broker: it streams **real market data** (stocks/ETFs,
crypto, forex, and later options and futures), simulates realistic order execution against live bid/ask
prices, and tracks a **fake balance** that rises and falls with your trades. It includes a full
**bot/strategy framework** with backtesting and live paper deployment, modelled on how real platforms
(QuantConnect/LEAN, NinjaTrader, MetaTrader, Alpaca, IBKR) do it.

No real money is ever involved.

## Status
✅ **Phase 0 (foundations) complete.** The stack runs, the instrument master holds ~13.7k real US
stocks/ETFs and Coinbase crypto pairs, and the UI can search it. Next: Phase 1 (live market data).
See the [roadmap](docs/05-roadmap.md).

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

# terminal 2 — frontend on :5173 (proxies /api to :8000)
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
backend/    Python API (voidtrader/core, refdata, api), Alembic migrations, tests
frontend/   React + TypeScript UI
docs/       planning & reference docs
```

## Guiding principles
1. Real data, simulated broker, simulated venue, kept as separate layers.
2. Fill at **bid/ask**, never "last". Realism is configurable and conservative by default.
3. One engine for backtest and live paper trading (same strategy code, same fill logic).
4. Double-entry ledger, `Decimal` money, UTC timestamps.
5. Order model follows industry (FIX) conventions, so skills and bots transfer to real platforms.
