# 01 — How Real Markets & Trading Platforms Work

This is the background you need before building a simulator. Every section ends with
**"What this means for VoidTrader"** so the theory maps directly to things we have to build.

---

## 1. The cast of characters

When you click "Buy 10 AAPL" in a retail app, at least five different kinds of company are involved:

| Role | What it does | Real examples |
|---|---|---|
| **Trader / client** | Decides what to buy/sell. Can be a human or a bot. | You |
| **Broker** | Holds your account and cash, checks you can afford the order, sends the order to a venue. It is the only party you talk to directly. | Interactive Brokers, Schwab, Fidelity, Robinhood, Alpaca, OANDA (forex) |
| **Trading venue** | Where buyers and sellers are matched. | **Exchanges** (NYSE, Nasdaq, Cboe, IEX, CME), **dark pools / ATSs**, **market makers / wholesalers** (Citadel Securities, Virtu) |
| **Clearing house** | Becomes the buyer to every seller and the seller to every buyer, so nobody is exposed if the other side defaults. | DTCC/NSCC (US stocks), OCC (US options), CME Clearing (futures) |
| **Data vendor** | Sells the stream of prices and trades that venues produce. | The exchanges themselves, SIP (consolidated feed), Polygon/Massive, Databento, Bloomberg, Refinitiv |

A **trading platform** (the app with charts, an order ticket and a positions screen) is usually built by the
broker (thinkorswim by Schwab, IBKR's TWS) or by a third party that connects to brokers (TradingView,
NinjaTrader, MetaTrader, cTrader).

**What this means for VoidTrader:** we are building **the platform + a fake broker + a fake venue**.
We use *real* market data, but the broker (account, buying power, risk checks) and the venue (fills)
are simulated by our own code.

---

## 2. What an exchange actually is: the order book and matching engine

The core of every exchange is a **matching engine** running a **central limit order book (CLOB)**.

```
           ASKS (sellers)                 Best ask = 190.05  ──┐
   190.08   ███████  700                                       │  spread = 0.02
   190.07   ███      300                                       │
   190.05   █████    500   ◄── best (lowest) ask               │
   ─────────────────────────────────────────────────────────────┤
   190.03   ████     400   ◄── best (highest) bid              │
   190.02   ████████ 800                                       │
   190.00   ██████   600                                       │
           BIDS (buyers)                  Best bid = 190.03  ──┘
```

- A **limit order** says "buy 100 at no more than $190.03". If it can't match now, it **rests** in the book
  and adds liquidity. Those orders make up the book you see above.
- A **market order** says "buy 100 now at whatever price". It **takes** liquidity by eating resting orders,
  starting from the best price. A large market order can "walk the book" through several price levels
  and get a worse average price. That loss is **slippage**.
- **Price-time priority:** at the same price, whoever arrived first fills first. If you join a level
  with 500 shares already queued, those 500 must trade before you do. This is **queue position**.
- **Bid / ask / spread:** the best bid is the most anyone will pay right now and the best ask is the least
  anyone will sell for. The gap between them is the **spread**, a hidden cost on every round trip.
- **Last price** is just the price of the most recent trade. Charts are built from trades, but your order
  fills against **quotes**, so a buy fills at the ask and a sell at the bid.

**Market data levels:**
- **Level 1 / top of book:** best bid, best ask, their sizes, and the last trade.
- **Level 2 / depth of book:** every price level with aggregated size, as in the diagram above.
- **Level 3 / full order-by-order:** every individual order. Used by HFT firms.

**Maker/taker fees:** exchanges usually pay a small rebate to orders that *add* liquidity (makers) and
charge orders that *take* it (takers). Crypto exchanges show this fee schedule openly.

**What this means for VoidTrader:** our fill simulator must buy at the **ask** and sell at the **bid**,
not at "last price". This single rule is what most toy simulators get wrong. With Level 2 data we can
also simulate walking the book. Without it, we model slippage.

---

## 3. US stocks specifically: a fragmented market

The US equity market is **not one exchange**. It has roughly 16 registered stock exchanges (NYSE, Nasdaq,
Cboe's BZX/EDGX, IEX, MEMX, MIAX Pearl, and others), about 30 dark pools, and wholesale market makers.
The same AAPL share trades on all of them at once.

- **Reg NMS** (a US rule set) requires brokers to route orders to the best available price across all venues.
- The **NBBO** (National Best Bid and Offer) is the best bid and best ask across *all* exchanges.
- The **SIP** (Securities Information Processor) is the official consolidated feed that merges every
  exchange's quotes and trades into one stream and computes the NBBO. The CTA/CQS plan covers
  NYSE-listed stocks and the UTP plan covers Nasdaq-listed stocks.
- Each exchange also sells its own faster **direct feed**. HFT firms use these. We don't need them.
- **Retail order flow:** apps like Robinhood mostly send orders to wholesalers (Citadel, Virtu), who fill
  them at or slightly better than the NBBO and pay the broker for that flow (**PFOF**, payment for order flow).

**Trading sessions (US Eastern time):**

| Session | Time | Notes |
|---|---|---|
| Pre-market | 04:00 – 09:30 | Thin liquidity and wide spreads. Usually limit orders only. |
| **Regular** | 09:30 – 16:00 | Opens and closes with **auction** crosses that produce the official open and close prices |
| After-hours | 16:00 – 20:00 | Thin liquidity |
| Closed | nights, weekends, ~10 holidays/yr, early closes at 13:00 | Needs an exchange **calendar** |

(Some venues are rolling out near-24-hour trading for US stocks. Treat it as an extension later.)

**Other real-world rules a realistic sim should know about:**
- **Halts and LULD bands:** trading pauses on news or when price moves too fast.
- **Tick size:** stocks priced at $1 or more trade in $0.01 increments, and sub-$1 stocks trade in $0.0001.
- **Round lots vs odd lots:** fewer than 100 shares is an odd lot. Fractional shares are a broker feature,
  not an exchange one.
- **Settlement is T+1:** shares and cash formally swap one business day after the trade. This matters for
  cash accounts ("good faith violations") but much less for margin accounts.
- **Margin (Reg T):** a margin account can borrow up to 2:1 for positions held overnight (50% initial
  margin). Brokers add **maintenance margin** (FINRA minimum 25% of longs, 30% of shorts; many brokers
  require 30–100% for volatile stocks) and issue **margin calls** — deposit or sell by a deadline, or the
  broker sells for you (immediately if it gets bad enough). Borrowed cash costs **margin interest**.
- **Intraday margin (2026):** the **Pattern Day Trader rule** ($25k minimum for 4+ day trades in 5 days)
  was replaced on June 4, 2026 by FINRA's intraday margin standard: positions held during the day must be
  covered by maintenance margin (roughly 4:1), with no day-trade count. Brokers may keep the old rule until
  October 20, 2027, so VoidTrader makes the rule set configurable. A $2,000 minimum to borrow still applies.
- **Short selling:** you borrow shares to sell. It needs a "locate", may have **borrow fees**, and some
  stocks are **hard-to-borrow**. You owe any dividends paid while you're short.
- **Corporate actions:** **splits**, **dividends**, symbol changes, mergers and delistings. These change
  positions and historical prices. Historical data comes in **adjusted** and **unadjusted** forms.
  - A dividend has four dates: *declaration*, **ex-date** (buy before this day's open to get it — the price
    typically drops by about the dividend that morning), *record date* (since T+1 settlement in 2024, usually
    the same day as the ex-date) and **payable date** (cash arrives). Short sellers pay the dividend to the
    lender of the shares.
  - A **split** (e.g. 10-for-1) multiplies your shares and divides the price; nothing is gained or lost. A
    **reverse split** does the opposite, and fractional shares are paid out as **cash in lieu**.
  - Open orders are adjusted under **FINRA Rule 5330**: on a dividend, buy limits and sell stops are lowered
    by the dividend; on a forward split, quantity and prices are scaled; reverse splits cancel open orders.
  - In a **merger** you receive cash, the acquirer's shares, or both; in a **spin-off** you keep your shares
    and receive shares of the new company, and your cost basis is split between the two.

**What this means for VoidTrader:** we need an **instrument master** (symbol, exchange, tick size, currency,
etc.), a **trading calendar**, a **session model**, **margin/buying-power rules**, and a
**corporate-actions processor**. They are all on the roadmap.

---

## 4. Forex (FX): there is no exchange

Forex trading has no central exchange and no central order book. It is **OTC (over-the-counter)**:

- Large banks quote prices to each other (the **interbank market**). ECNs such as EBS and Refinitiv
  Matching act as wholesale venues.
- Retail brokers (OANDA, IG, Forex.com, IC Markets) get prices from **liquidity providers**, add a
  markup, and quote you. Every broker shows slightly different prices.
- So there is **no single "real" EUR/USD price**. Every feed is a particular broker's or aggregator's quote.
  Volume figures in retail forex are usually "tick volume" (number of price updates), not real traded volume.
- Trades **24 hours a day, 5 days a week**, from Sunday ~17:00 New York time to Friday 17:00.
- **Pairs:** EUR/USD means "price of 1 euro in dollars". Buying it means long EUR and short USD.
- **Pip:** the standard price increment, usually 0.0001 (0.01 for JPY pairs). Brokers quote a fractional
  "pipette" (an extra decimal).
- **Lots:** standard = 100,000 units, mini = 10,000, micro = 1,000.
- **Leverage:** often 30:1–50:1 for retail in the US/EU, and much higher offshore.
- **Swap / rollover:** holding a position past 17:00 NY earns or costs the interest-rate difference
  between the two currencies.
- **CFDs:** outside the US, many "forex/stock" platforms (MetaTrader brokers) sell **contracts for difference**
  rather than real ownership. A CFD is a bet on price movement with the broker as counterparty.

**What this means for VoidTrader:** forex needs a **different account model**: leverage, margin per lot,
pip value, swap charges, and P&L that may need converting into the account's currency. A forex price feed
is "a broker's prices", and that's fine for a sim.

---

## 5. Crypto: exchange, broker and custodian in one

Crypto exchanges (Coinbase, Kraken, Binance, Bybit, OKX) run the order book *and* hold your account
*and* custody your coins. Each exchange is its own separate market, so BTC can differ slightly in price
between them.

- **24/7/365**, no closing auction, no holidays.
- **Spot** (you own the coin) vs **perpetual futures** ("perps": leveraged contracts with no expiry,
  kept close to spot price by periodic **funding payments**).
- Public market data (trades, full order book) is **free** over WebSocket on almost every exchange.

**What this means for VoidTrader:** crypto is the **easiest asset class to start with**. The data is free
and real-time, including full Level 2, and markets never close, so we can test around the clock.

---

## 6. Futures and options (later phases)

**Futures** (CME, ICE, Eurex): standardised contracts to buy or sell something at a future date, such as
ES (S&P 500 E-mini), NQ, CL (oil) and GC (gold).
- Each has a **contract multiplier** (ES = $50 × index), **tick size/value**, **expiry** and **roll** schedule.
- Traded on **margin** (a "performance bond"). P&L is settled daily (**mark-to-market**).
- Nearly 24-hour sessions with a daily maintenance break.

**Options**: the right, but not obligation, to buy (**call**) or sell (**put**) at a **strike** price before **expiry**.
- One underlying has hundreds of contracts (every strike × every expiry).
- US options data (the **OPRA** feed) is one of the largest data streams in the world, with millions of
  messages per second, so it is expensive to get in real time.
- Pricing relies on **implied volatility** and the **Greeks** (delta, gamma, theta, vega). Risk is non-linear.
- Exercise and assignment, multi-leg spreads, and margin rules make this the most complex asset class to simulate.

---

## 7. What happens when you place an order (the full lifecycle)

```
 You / Bot ──► Platform UI/API ──► Broker OMS ──► Pre-trade risk ──► Smart Order Router ──► Venue matching engine
                                       ▲               (buying power,        (chooses exchange)          │
                                       │                position limits,                                 │
                                       │                PDT, short locate)                               ▼
                                       └──────────── Execution reports (ack, partial fill, fill, cancel, reject)
                                                                │
                                                 Positions / cash / P&L updated
                                                                │
                                                 End of day: clearing & settlement (T+1)
```

**Order states** (these come from the FIX protocol and every broker uses some version of them):
`PendingNew → New (accepted) → PartiallyFilled → Filled`, or `→ Canceled / Rejected / Expired`.
Edits go through `PendingReplace → Replaced`. Cancels go through `PendingCancel → Canceled`.

**Order types:**
| Type | Behaviour |
|---|---|
| Market | Fill now at best available price |
| Limit | Fill at this price or better, otherwise rest |
| Stop (stop-market) | Becomes a market order once price touches the stop |
| Stop-limit | Becomes a limit order once price touches the stop |
| Trailing stop | Stop price follows the market by a fixed $ or % |
| Market-on-open/close, Limit-on-open/close | Take part in the opening or closing auction |
| **Bracket** | Entry + take-profit limit + stop-loss. The two exits are **OCO** (one-cancels-other) |
| OCO / OTO | Linked orders: one cancels the other / one triggers the other |

**Time in force (TIF):** `DAY` (expires at close), `GTC` (good-til-canceled), `IOC` (immediate-or-cancel:
fill what you can, cancel the rest), `FOK` (fill-or-kill: all or nothing), `OPG`/`CLS` (auctions),
`GTD` (good-til-date).

**FIX protocol:** the standard message format institutions use to send orders and receive execution
reports. Retail platforms hide it behind REST/WebSocket APIs, but their order models are clearly
descended from it. Copying FIX names (`OrdStatus`, `ExecType`, `TimeInForce`) makes our model match the
industry.

---

## 8. How paper trading works on real platforms (and where it lies)

Real brokers' paper accounts (IBKR, Alpaca, thinkorswim, TradingView) all work roughly the same way:
they take the **real live quote stream** and **pretend** your order was filled, without sending it to an
exchange. They all share the same limitations, so our documentation should be honest about them:

1. **No market impact:** your fake 50,000-share order doesn't move the real price, but a real one would.
2. **Optimistic limit fills:** many sims fill your limit buy as soon as price *touches* your limit. In
   reality you're at the back of the queue and may not fill unless price trades *through* your level.
3. **No queue position, no partial fills** in simple sims.
4. **Spread and slippage ignored** by naive sims that fill at "last price".
5. **Wrong fees:** commissions, regulatory fees (SEC/TAF), borrow fees and margin interest are often skipped.

The usual conservative rules a good sim uses, which we will adopt:
- Market buy → fill at **ask** (+ modelled slippage for size). Market sell → fill at **bid**.
- Limit buy at L → fill only when **ask ≤ L** (marketable) or when a trade prints **below** L (trade-through).
- Size cap → fill no more than X% of displayed size or traded volume per tick, which gives partial fills.
- Charge configurable commissions and fees.

---

## 9. Key takeaways for our design

1. **Simulated broker + simulated venue, real data.** Keep these three layers separate.
2. **Fill against bid/ask, not last.**
3. **Each asset class has its own rules** (sessions, tick sizes, margin, contract multipliers, settlement),
   so instruments must carry this metadata and the rules must be pluggable.
4. **Copy the industry's order model** (FIX-style states, order types, TIF) so skills and bot code transfer
   to real platforms.
5. **The sim will always be somewhat optimistic.** Make realism settings configurable, and default to conservative.
