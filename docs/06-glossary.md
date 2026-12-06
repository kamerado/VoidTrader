# 06 — Glossary

| Term | Meaning |
|---|---|
| **Ask / Offer** | Lowest price a seller currently accepts |
| **Bid** | Highest price a buyer currently pays |
| **Spread** | Ask − bid. An implicit cost of trading |
| **Mid** | (bid + ask) / 2 |
| **Last** | Price of the most recent trade |
| **NBBO** | National Best Bid and Offer: best bid/ask across all US exchanges |
| **SIP** | Securities Information Processor: the consolidated US market-data feed that computes the NBBO |
| **Order book / CLOB** | All resting limit orders at a venue, sorted by price then time |
| **Level 1 / 2 / 3** | Top of book / depth by price level / every individual order |
| **Matching engine** | Exchange software that pairs buy and sell orders |
| **Maker / Taker** | Order that adds liquidity (rests) / removes it (executes immediately) |
| **Slippage** | Difference between expected and actual fill price |
| **Market impact** | How much your own order moves the price |
| **Liquidity** | How easily you can trade size without moving the price |
| **OMS** | Order Management System: tracks orders through their lifecycle |
| **EMS / SOR** | Execution Management System / Smart Order Router: chooses where and how to execute |
| **FIX** | Financial Information eXchange: standard protocol for orders and executions |
| **Execution report** | Message telling you an order was accepted, filled, cancelled, etc. |
| **TIF** | Time in force: DAY, GTC, IOC, FOK, GTD, OPG, CLS |
| **Bracket order** | Entry + take-profit + stop-loss, with the exits linked OCO |
| **OCO / OTO** | One-Cancels-Other / One-Triggers-Other |
| **Trailing stop** | Stop that follows price by a set distance |
| **Long / Short** | Own it (profit if up) / borrowed and sold it (profit if down) |
| **Locate / HTB** | Confirmation shares can be borrowed for shorting / Hard-To-Borrow |
| **Margin** | Borrowing from the broker. Also the collateral required for leveraged positions |
| **Buying power** | How much you can buy right now given cash + margin |
| **Maintenance margin** | Minimum equity % you must keep. Below it you get a **margin call** |
| **Reg T** | US rule: initial margin 50% (2:1 leverage) for stocks |
| **PDT** | Pattern Day Trader rule (US): $25k minimum for frequent day traders on margin. Replaced in June 2026 by FINRA's intraday margin standard (brokers may keep it until Oct 2027) |
| **Intraday margin** | Positions held during the day must be covered by maintenance margin (~4:1); what's held at the close must meet Reg T |
| **Margin call** | Demand to deposit cash or reduce positions by a deadline because equity fell below the requirement |
| **Liquidation** | The broker selling (or buying back) your positions to cover a margin call |
| **Short sale** | Selling borrowed shares, hoping to buy them back cheaper. Losses are unlimited if the price rises |
| **Buy to cover** | Buying back shares to close a short position |
| **Easy / hard to borrow (ETB/HTB)** | How available shares are to borrow for shorting; HTB stocks charge much higher **borrow fees** |
| **Margin interest** | Interest charged daily on borrowed cash (a negative cash balance) |
| **Day trade** | Opening and closing the same position on the same trading day |
| **Settlement (T+1)** | Cash and shares formally exchange one business day after the trade |
| **Clearing house** | Central counterparty guaranteeing trades (DTCC, OCC, CME Clearing) |
| **PFOF** | Payment For Order Flow: wholesalers pay brokers to execute their retail orders |
| **Dark pool / ATS** | Private trading venue without a public order book |
| **MIC** | ISO 10383 Market Identifier Code, e.g. XNYS (NYSE), XNAS (Nasdaq) |
| **Tick size** | Minimum price increment |
| **Lot** | Trading unit size (stocks: 100 = round lot. Forex: 100k = standard lot) |
| **Pip** | Forex price unit, typically 0.0001 (0.01 for JPY pairs) |
| **Swap / Rollover** | Interest charged or paid for holding forex/CFD positions overnight |
| **CFD** | Contract for Difference: cash-settled bet on price, broker is counterparty (not offered in US) |
| **Leverage** | Position size ÷ your margin, e.g. 30:1 |
| **Perpetual (perp)** | Crypto futures with no expiry, anchored to spot via **funding rate** |
| **Futures contract** | Agreement to buy/sell at a future date. Has a multiplier, tick value, expiry |
| **Mark-to-market** | Revaluing positions at current prices (futures settle P&L daily) |
| **Option: call / put** | Right to buy / sell at the strike price before expiry |
| **Strike / Expiry** | Option's exercise price / last valid date |
| **IV** | Implied volatility: the volatility implied by an option's market price |
| **Greeks** | Option sensitivities: delta (price), gamma (delta's change), theta (time), vega (volatility) |
| **OPRA** | Consolidated US options data feed |
| **OHLCV** | Open, High, Low, Close, Volume: a bar/candle |
| **VWAP** | Volume-Weighted Average Price |
| **TWAP** | Time-Weighted Average Price: split an order evenly over time |
| **Corporate action** | Split, dividend, merger, symbol change, etc. |
| **Adjusted prices** | Historical prices rewritten to remove the effect of splits/dividends |
| **Backtest** | Running a strategy on historical data |
| **Walk-forward** | Repeatedly optimise on one period and test on the next |
| **Look-ahead bias** | Backtest uses information that wasn't available yet |
| **Survivorship bias** | Backtest ignores assets that were delisted |
| **Overfitting** | Strategy tuned to past noise and fails on new data |
| **Sharpe ratio** | (Return − risk-free) ÷ volatility. Risk-adjusted return |
| **Sortino ratio** | Like Sharpe but only penalises downside volatility |
| **Max drawdown** | Largest peak-to-trough equity decline |
| **CAGR** | Compound annual growth rate: the yearly return that, compounded, gives the total return |
| **Volatility (annualised)** | Standard deviation of daily returns × √252 (√365 for crypto): how much returns swing |
| **Calmar ratio** | CAGR ÷ max drawdown: return per unit of the worst loss you had to sit through |
| **Round trip** | One complete trade: from flat into a position and back to flat |
| **Win rate** | Share of round trips that made money. Low win rates are fine if the wins are much bigger |
| **Profit factor** | Gross profits ÷ gross losses. Above 1 makes money; 1.5+ is considered good |
| **Expectancy** | Average P&L per trade: what each trade is worth on average |
| **Time in market / exposure** | Share of the time a position was held (cash earns nothing in a backtest) |
| **Turnover** | Value traded per year ÷ average equity. High turnover means fees and slippage matter |
| **Benchmark** | What you compare against, usually buy-and-hold of the index (SPY) or the asset itself |
| **Beta** | How much the strategy moves with the benchmark (1 = one-for-one, 0 = unrelated) |
| **Alpha** | Return not explained by the benchmark (annualised); the "skill" part, if it's real |
| **Moving average (SMA / EMA)** | Average of the last N prices; the exponential version weights recent prices more |
| **RSI** | Relative Strength Index (0–100): speed of recent moves. Below 30 "oversold", above 70 "overbought" |
| **ATR** | Average True Range: typical bar size including gaps; used to place stops and size positions |
| **Mean reversion** | Betting that a price that moved unusually far will move back toward its average |
| **Trend following** | Betting that a price moving in one direction keeps going (e.g. moving-average crossovers) |
| **Fixed-fractional sizing** | Sizing each trade so that hitting its stop loses a set share of equity (e.g. 1%) |
| **Bar replay** | How a backtester turns OHLC bars into prices to fill orders against (the path inside a bar is guessed) |
| **Expectancy** | Average profit per trade = win% × avg win − loss% × avg loss |
| **Paper trading** | Simulated trading with real data and fake money |
| **Corporate action** | Event decided by a company that changes its shares: split, dividend, merger, spin-off, symbol change, delisting |
| **Ex-dividend date** | First day a stock trades without its next dividend: you must hold it before this day's open to get it |
| **Record date** | Day the company checks its shareholder list; with T+1 settlement usually the same as the ex-date |
| **Payable date** | Day the dividend cash is actually paid |
| **Stock split** | More shares at a proportionally lower price (e.g. 10-for-1); the value of your position doesn't change |
| **Reverse split** | Fewer shares at a higher price (e.g. 1-for-10), often to keep a low-priced stock listed |
| **Cash in lieu** | Cash paid instead of a fractional share left over by a split, merger or spin-off |
| **Stock dividend** | A dividend paid in extra shares instead of cash |
| **Spin-off** | A company distributes shares of a subsidiary to its shareholders, creating a new listed company |
| **Split-adjusted prices** | Historical prices rescaled for later splits, so charts don't jump on split days |
| **FINRA Rule 5330** | How brokers must adjust open orders for dividends and splits (buy limits and sell stops drop by the dividend) |
