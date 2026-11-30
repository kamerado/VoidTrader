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

### 5.1 Strategy SDK (Python)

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
        self.schedule.every_day("15:55", tz="America/New_York", fn=self.flatten)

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

Key SDK features: instruments, bars/ticks/L2 subscriptions, multi-timeframe, indicator library
(SMA, EMA, RSI, MACD, Bollinger, ATR, VWAP, Stochastic, ADX, ...), order helpers (market, limit, stop,
bracket, OCO, trailing), portfolio/positions/equity access, sizing helpers, scheduler, logging, custom
charts/metrics plotted in the UI, and persistent state (survives restart).

### 5.2 Two ways to run a strategy

1. **Hosted** (pattern B): upload/edit the strategy in the VoidTrader UI. The platform runs it in a sandboxed
   worker process attached to a paper account, or in the backtester.
2. **External** (pattern A): the same SDK (or any language) connects to VoidTrader's **public REST + WebSocket
   API**, which is modelled on real broker APIs (Alpaca-style). Bots built this way are easy to port to
   real brokers later, which is a big plus for a practice platform.

### 5.3 Bot runtime & controls
- Each running bot = `StrategyRun` bound to **its own paper account** (or sub-account), so P&L is isolated.
- **Risk guardrails** enforced by the platform, not the bot: max order size, max position, max daily loss,
  max orders/minute, allowed symbols. A breach → orders rejected, and optionally the bot is auto-stopped.
- **Kill switch**: stop the bot, cancel all its orders, optionally flatten its positions.
- **Bot dashboard**: status, live P&L, equity curve, open orders, positions, logs, errors, custom plots.
- **Crash handling**: an exception in user code stops that bot only and is logged with a traceback.
- **Restart safety**: on restart, the bot reconciles its state with actual positions/orders from the broker.
  Real bots must do this too.

### 5.4 Template bots (pattern C) & visual builder (pattern D)
- Templates are just SDK strategies with a parameter form: Grid, DCA, Rebalance, TWAP, Trailing-TP.
- The visual builder produces a rule tree (JSON) that a generic `RuleStrategy` interprets. The same engine,
  backtester and risk controls apply.
- **Webhook signals**: accept TradingView-style alert webhooks (`{"symbol":"AAPL","action":"buy","qty":10}`),
  as real traders use them to bridge Pine Script to brokers.

### 5.5 Optimisation
Grid/random search over parameters → **walk-forward** analysis (optimise on window N, test on N+1, roll),
results shown as a heatmap with out-of-sample performance next to in-sample results.
