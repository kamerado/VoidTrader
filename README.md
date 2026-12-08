# VoidTrader

A **paper-trading platform** that behaves like a real broker: it streams **real market data** (stocks/ETFs,
crypto, forex, and later options and futures), simulates realistic order execution against live bid/ask
prices, and tracks a **fake balance** that rises and falls with your trades. It includes a full
**bot/strategy framework** with backtesting and live paper deployment, modelled on how real platforms
(QuantConnect/LEAN, NinjaTrader, MetaTrader, Alpaca, IBKR) do it.

No real money is ever involved.

## Status
🎯 **MVP reached — Phase 3 (trading UI) complete.** Live market data (Coinbase crypto, Alpaca US stocks),
live charts with indicators, and a full paper-trading workflow: order ticket with exact cost/fee estimates,
orders drawn on the chart (drag to modify), positions with live P&L, order history and fills, toasts,
portfolio page with a P&L curve, and multiple paper accounts.
**Phase 4 (realism pack) is complete:** market hours and extended hours, size-limited fills and
regulatory fees (4a), trailing stops and bracket / OCO / OTO orders (4b), margin accounts, short selling
and margin calls (4c), and corporate actions — splits, dividends, mergers (4d).
**Phase 5 (strategy SDK and backtester) is complete:** write a bot in Python, in the browser or in
your own editor, replay years of history through the same simulated broker in seconds with a full
report, and optimise its parameters with walk-forward testing to see whether they hold up on unseen data.
**Phase 6 (live paper bots) is built:** run a backtested strategy live on its own paper account,
unattended, with platform-enforced guardrails, a kill switch, a live dashboard and restart recovery (6a);
let bots written in any language trade through an Alpaca-compatible API, and turn TradingView alerts into
orders with webhooks (6b); rebalancing and TWAP templates, and a backtest-vs-live check that replays a
bot's live period in the backtester and compares the fills (6c). What's left is its acceptance test: a
week of unattended live trading that the check finds consistent.
See the [roadmap](docs/05-roadmap.md).

## Hosting a public demo

The **`demo` branch** (releases tagged `v*-demo`) is a multi-user edition for putting VoidTrader on
a server for other people: username/password sign-in, per-user data, an **Admin** page with a
sign-up on/off switch, user management, per-user limits and an activity log, plus hardened
Docker settings (`docker-compose.demo.yml`). Strategy code is limited to the built-in library unless
the admin allows a user to write their own. See [docs/07-hosting-a-demo.md](docs/07-hosting-a-demo.md).

On the demo branch the web UI signs in with a username and password (the first admin is created on
first start; see the guide) instead of `VT_API_KEY`.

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

**3. Open** <http://localhost:8080> and sign in as `admin` with the password from `VT_ADMIN_PASSWORD`
in `.env`, or, if you left it empty, the one printed once by `docker compose logs backend | grep -A3 "Created the admin"`.
(`VT_API_KEY` still works for scripts, as the admin.)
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
consolidated feed. History is different: the free plan may read the consolidated (**SIP**) feed for
anything older than 15 minutes, so backtests, charts and bot warm-ups use it by default
(`VT_ALPACA_HISTORY_FEED=sip`): the whole market's bars back to 2016, where IEX history only starts in
mid-2020. The newest 15 minutes still come from IEX, and if Alpaca refuses SIP the app falls back to IEX
by itself. Details: [docs/02-market-data.md](docs/02-market-data.md).

### Trading

Open <http://localhost:8080>. The **Trade** page has the chart, the order ticket (right), your watchlist,
and the account panel (bottom: positions, orders, history, fills).

- **Place orders** from the ticket. Market orders fill at the ask (buy) / bid (sell); they're refused when the
  quote is stale or the spread is over 5% — use a limit order then. Crypto pays 0.60% taker / 0.40% maker;
  stock sales pay small regulatory fees.
- **US market hours** follow the NYSE calendar (holidays, early closes). Stock orders trade 09:30–16:00 ET;
  tick **Extended hours** on a limit order to also trade 04:00–09:30 and 16:00–20:00. Market orders placed
  while the market is closed wait for the open. Pre/after-hours candles are shaded on the chart.
- **Fills are size-limited**: an order takes no more than the size shown at the bid/ask, so big orders fill
  in pieces (set `VT_BROKER_FILL_MODEL=full` for instant full fills).
- **Advanced orders**: *Trail* (a stop that follows the price by an amount or %), and **Exits** on a buy —
  take-profit and/or stop-loss that activate when the entry fills and cancel each other (bracket / OTO).
  On a sell limit you can add a stop-loss to make an OCO pair protecting a position you hold.
- **Margin & short selling**: create a *margin* account (or switch one in Portfolio) to borrow against your
  positions — about 4x during the day, 2x for what you hold overnight — and to **sell short** (sell shares you
  don't own, buy them back later; you profit if the price falls). Shortable / easy-to-borrow flags are real
  (from Alpaca). If equity drops below the maintenance requirement you get a **margin call** with a deadline;
  ignore it (or fall far enough) and positions are sold for you. Margin interest and borrow fees are charged
  daily. Crypto can't be bought on margin or shorted, as at US brokers.
- **Corporate actions** happen to your positions as at a real broker: stock splits, dividends (paid on the
  payable date; short positions owe them), symbol changes, mergers, spin-offs and delistings, from Alpaca's
  corporate actions feed. Working orders are adjusted the way FINRA requires. The order ticket shows upcoming
  ex-dividend dates and splits, and the **Corp. actions** tab lists what each event did to your account.
- **Alt+click** the chart to use that price in the ticket. **Drag** an order line on the chart to move the order.
- **B** / **S** switch the ticket between buy and sell; **/** jumps to symbol search.
- **Portfolio** shows your P&L curve and allocation, and manages paper accounts (create cash or margin, switch
  type, deposit, reset, delete).
- Everything is also available through the REST API (<http://localhost:8000/api/v1/docs>).

### Backtesting a bot

Open **Bots** in the web UI, pick a template and edit the code in the browser. The templates include the
strategies people most often report working, each from its original source: a 200-day **trend filter**
(Faber), **dual momentum** (Antonacci), **momentum rotation** across asset classes or sectors, the
**RSI(2) pullback** (Connors) and the **Donchian breakout** (the Turtles). Alongside them are the SMA
crossover, RSI mean reversion, opening-range breakout, pairs trading, dollar-cost averaging, grid trading,
portfolio rebalancing and TWAP execution. The typed class attributes become a form, and most templates offer
**Suggested settings**: the published variants worth testing, one click each. Choose a period, press
**Run backtest** and watch the progress. Backtests warm up on 300 bars of history before the start (change
it under *More settings*), as a live bot does, so a 200-day average is ready on the first day. Each finished run has a report (equity vs SPY, drawdown, trades on the price chart, monthly returns,
metrics, log), and you can tick several runs and **Compare** them. Errors in the code are underlined as you type,
and a run that crashes points the editor at the failing line.

Switch the form to **Optimise** to try many parameter values at once: tick the parameters to vary, give each a
range, and pick what to rank by. Keep **walk-forward** on: each window searches on one stretch of history and
tests the winner on the stretch after it, which the search never saw, so the report shows whether the "best"
settings still work on new data or only fitted the past.

A bot is a Python class (see [04 — Bots & strategies](docs/04-bots-and-strategies.md#5-voidtraders-bot-design)):

```python
from voidtrader.sdk import Bar, Strategy
from voidtrader.sdk.indicators import SMA

class SmaCross(Strategy):
    symbol: str = "AAPL"      # typed class attributes are parameters
    fast: int = 20
    slow: int = 50

    def initialize(self):
        self.add_instrument(self.symbol)
        self.subscribe_bars(self.symbol, "5m")
        self.fast_ma, self.slow_ma = SMA(self.fast), SMA(self.slow)

    def on_bar(self, bar: Bar):
        fast, slow = self.fast_ma.update(bar.close), self.slow_ma.update(bar.close)
        if fast is None or slow is None:
            return
        flat = self.portfolio.position(self.symbol).is_flat
        if fast > slow and flat:
            self.orders.buy(self.symbol, self.sizing.percent_of_equity(0.95))
        elif fast < slow and not flat:
            self.orders.close_position(self.symbol)
```

The same file runs from the command line, too:

```sh
docker compose exec backend voidtrader backtest voidtrader/sdk/examples/sma_cross.py     --symbol AAPL --tf 5m --start 2024-12-01 --end 2026-12-01 --out data/report.json
# or, outside Docker:  cd backend && uv run voidtrader backtest ...
```

Orders go through the same order checks, fill engine, fees and accounting as live paper trading. Each bar is
replayed as open → low/high → close ticks with a small spread, and a bot only sees a bar after it closes, so it
can't peek at the future. History is downloaded once and cached under `data/bars/` (Parquet). Two years of
AAPL 5-minute bars run in about 16 seconds. Options: `--param fast=10` (any parameter), `--cash`, `--margin`,
`--spread-bps`, `--extended-hours`, `--benchmark SPY|none`, `--log` (print the bot's log), `--offline` (no
database: the built-in instrument list).

### Running a bot live

When a backtest report looks good, press **Run live on paper** on it (or **Run live…** in the strategy
editor). That exact code and those parameters then run on live prices, on a paper account of their own
(a new one, or one you choose), until you stop them. The **Live** page lists every bot with its status and
P&L; each bot has a dashboard with its equity curve, custom plots, positions, orders and log.

- **Same rules as the backtest.** The bot gets finished bars at the same moment the backtester would hand
  them over (a 1-minute bar right after the minute closes, a stock's daily bar after 4pm New York), and its
  orders go through the normal order checks, fill engine and fees. Before trading it replays the last
  *warm-up* bars (200 by default) so its indicators are ready; orders during the warm-up are ignored.
- **Guardrails** are enforced by the platform, whatever the code does: orders per day (200), daily loss (5%)
  and drawdown (25%) by default, plus an optional largest order and largest position. An order over a limit
  is rejected; hitting a loss limit stops the bot and closes its positions; 10 rejections in a row stop it.
- **Kill switch.** Stop one bot (its working orders are canceled, optionally its positions closed), or press
  **Stop all bots** on the Live page. Closing out works even if the bot runner is down.
- **Errors** stop only that bot; the dashboard shows the message and the line, with a link to the editor.
- **Restarts.** Bots run in the `bots` container. When it restarts (an update, a reboot), running bots are
  paused with their orders left working and resumed automatically, picking up their positions and orders.

**Backtest vs live.** On a bot's dashboard, **Run check** replays a stretch of its live trading (its latest
run, the last day or week, or any period up to 31 days) in the backtester: the code it actually ran, starting
from the account's real cash and positions, with the same warm-up. The result lists the orders side by side,
whether each happened in both, how much later and at what price the live one filled (in basis points;
positive = live was worse), the P&L of each, and a verdict with plain-language reasons. Stretches when the bot
wasn't running are marked rather than counted, and when live fills are consistently worse it suggests the
spread to use in backtests. Expect small price differences: live orders fill at real quotes a few seconds
after the bar closes, the backtest at the next bar's open plus a modelled spread, and live bars built from the
stream can differ slightly from the provider's history, which can tip a borderline signal either way.

Each bot runs in its own process as an unprivileged user, with memory and file limits and a time limit per
handler. That keeps a broken bot from taking others down; it is not a security boundary against
malicious code (see [bots & strategies §5.3](docs/04-bots-and-strategies.md)), so only run code you trust.

### Connecting outside bots and alerts

The **Connect** page makes two kinds of doors into a paper account. Both get the same guardrails as live bots
(orders per day, largest order and position, and a daily loss limit after which only orders that reduce a
position go through).

**API keys — for bots that run elsewhere, in any language.** VoidTrader serves Alpaca's Trading API and
Market Data API, one paper account per key, so code written for Alpaca runs unchanged with a new base URL:

```python
from alpaca.trading.client import TradingClient          # pip install alpaca-py
trading = TradingClient("VK…", "secret…", url_override="http://localhost:8080/api/bot")
trading.get_account()
```

Supported: account, clock, calendar, assets, orders (market, limit, stop, stop-limit, trailing stop, bracket /
OCO / OTO, notional market orders, client order ids), replace and cancel, positions and closing them; bars
(1Min–1Day), latest quotes, trades and bars; the trade-updates stream (`ws://…/api/bot/stream`) and live
quotes, trades and minute bars (`ws://…/api/bot/v2/iex` for stocks, `ws://…/api/bot/v1beta3/crypto/us`
for crypto). Auction orders, options, transfers and account activities are not. Positions' `avg_entry_price`
includes commissions (your break-even price). 200 requests a minute per key. The secret is shown once.

**Webhooks — for alerts.** A secret URL (`/api/hooks/<token>`) turns each alert message into an order, e.g. a
TradingView alert with the message `{"symbol": "{{ticker}}", "action": "{{strategy.order.action}}",
"qty": "{{strategy.order.contracts}}"}`. Actions are buy, sell, close and cancel; limit/stop orders and
take-profit/stop-loss work too. Every signal is logged on the Connect page, accepted or not, and you can
send test signals from there. TradingView can only reach a public HTTPS address: if VoidTrader runs at
home, publish just `/api/hooks/` through a tunnel or reverse proxy. The URL is the password — rotate it if
it leaks.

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
# Alpaca compatibility (alpaca-py against a running server; optional, heavier dependencies):
cd backend  && uv run --group compat pytest tests/test_alpaca_compat.py
```
CI (`.github/workflows/ci.yml`) runs all of these on **Ubuntu and Windows**, then boots the full
Docker stack on Linux as a smoke test.

### Useful commands
| Command | What it does |
|---|---|
| `uv run voidtrader seed --source live` | Refresh instruments from Nasdaq Trader + Coinbase (marks delisted ones inactive) |
| `uv run voidtrader seed --source fixture` | Load the small offline instrument list |
| `uv run voidtrader corporate-actions` | Fetch split / dividend / merger announcements from Alpaca (the market-data worker also does this every 6 hours and applies them) |
| `uv run voidtrader assets` | Refresh stock shortable / easy-to-borrow / marginable flags from Alpaca (runs on every API start) |
| `uv run voidtrader marketdata` | Run the live market-data worker outside Docker |
| `uv run voidtrader backtest FILE --symbol AAPL --tf 5m --start 2025-01-01` | Backtest a strategy file and print a report (`--help` for all options) |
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
| [07 — Hosting a demo](docs/07-hosting-a-demo.md) | Multi-user demo server: sign-in, admin, limits, security checklist |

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
