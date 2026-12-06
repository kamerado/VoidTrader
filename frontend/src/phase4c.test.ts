import { describe, expect, it } from "vitest";
import type { BrokerConfig, Position, Snapshot } from "./api";
import { livePosition } from "./components/AccountPanel";
import { sideLabel } from "./account";
import {
  marginRequirement,
  positionEffect,
  shortProblem,
  validateTicket,
  type Limits,
  type MarginContext,
  type TicketInput,
} from "./ticket";

const CFG: BrokerConfig = {
  crypto_taker_bps: "60",
  crypto_maker_bps: "40",
  equity_per_share: "0",
  equity_min_commission: "0",
  max_quote_age: 60,
  max_spread_pct: "5",
  market_buffer_pct: "2",
  sec_fee_per_million: "0",
  taf_per_share: "0.000166",
  taf_max: "8.30",
  fill_model: "size_limited",
  collar_pct: "10",
  margin_initial_pct: "50",
  margin_maint_long_pct: "25",
  margin_maint_short_pct: "30",
  margin_min_equity: "2000",
  day_trading_rules: "intraday",
  pdt_min_equity: "25000",
  margin_rate: "7",
  borrow_rate_etb: "0.3",
  borrow_rate_htb: "15",
};
const quote = (bid: string, ask: string): Snapshot => ({
  type: "quote",
  instrument_id: "aapl",
  symbol: "AAPL",
  source: "alpaca",
  bid,
  ask,
  bid_size: "5",
  ask_size: "5",
  last: bid,
  last_size: "1",
  ref_price: null,
  ref_kind: null,
  quote_ts: new Date().toISOString(),
  trade_ts: null,
});
const AAPL = {
  symbol: "AAPL",
  asset_class: "equity" as const,
  shortable: true,
  marginable: true,
  maint_margin_pct: null,
  multiplier: "1",
};
const margin = (over: Partial<MarginContext> = {}): MarginContext => ({
  accountType: "margin",
  leverage: "intraday",
  excess: 10_000,
  cfg: CFG,
  instrument: AAPL,
  ...over,
});
const ticket = (over: Partial<TicketInput> = {}): TicketInput => ({
  side: "sell",
  type: "market",
  qty: "10",
  limit: "",
  stop: "",
  quote: quote("100", "100.01"),
  cfg: CFG,
  assetClass: "equity",
  session: "regular",
  ...over,
});
const limits = (held: number, m: MarginContext | undefined = margin()): Limits => ({
  lot: "1",
  minQty: "1",
  tick: "0.01",
  available: null,
  buyingPower: 40_000,
  position: { held, committedSells: 0, committedCovers: 0 },
  margin: m,
});

describe("position effect", () => {
  it("closing vs opening", () => {
    const flat = { held: 0, committedSells: 0, committedCovers: 0 };
    expect(positionEffect("sell", 5, flat, true).effect).toBe("open");
    expect(positionEffect("sell", 5, { ...flat, held: 10 }, true).effect).toBe("close");
    expect(positionEffect("buy", 5, { ...flat, held: -10 }, true).effect).toBe("close");
  });
  it("refuses to flip a position in one order", () => {
    const long = { held: 5, committedSells: 0, committedCovers: 0 };
    expect(positionEffect("sell", 10, long, true).problem).toMatch(/sell 5 to close first/);
    expect(positionEffect("sell", 10, long, false).problem).toMatch(/cash accounts can't short/);
    const short = { held: -5, committedSells: 0, committedCovers: 2 };
    expect(positionEffect("buy", 4, short, true).problem).toMatch(/Only 3 left to cover/);
  });
});

describe("short selling", () => {
  it("needs a margin account, a borrow and enough equity", () => {
    expect(shortProblem(margin({ accountType: "cash", leverage: "cash" }))).toMatch(
      /Cash accounts/,
    );
    expect(shortProblem(margin({ instrument: { ...AAPL, asset_class: "crypto" } }))).toMatch(
      /crypto/,
    );
    expect(shortProblem(margin({ instrument: { ...AAPL, shortable: false } }))).toMatch(/borrow/);
    expect(shortProblem(margin({ leverage: "cash" }))).toMatch(/2,000/);
    expect(shortProblem(margin())).toBeNull();
  });
  it("labels sides by what they do", () => {
    expect(sideLabel("sell", "open")).toBe("Sell short");
    expect(sideLabel("buy", "close")).toBe("Buy to cover");
    expect(sideLabel("buy", null)).toBe("Buy");
  });
});

describe("margin requirement (mirrors the server)", () => {
  it("long and short, intraday and Reg-T", () => {
    expect(marginRequirement(100, 50, margin())).toBe(1250); // 25%
    expect(marginRequirement(100, 50, margin({ leverage: "regt" }))).toBe(2500); // 50%
    expect(marginRequirement(-100, 50, margin())).toBe(1500); // 30%
    expect(marginRequirement(-100, 10, margin())).toBe(500); // $5/share minimum
    expect(marginRequirement(-100, 4, margin())).toBe(400); // under $5: 100%
    const crypto = margin({
      instrument: { ...AAPL, asset_class: "crypto", marginable: false },
    });
    expect(marginRequirement(1, 100, crypto)).toBe(100); // never marginable
  });
});

describe("ticket validation with positions and margin", () => {
  it("a short sale is checked against margin, not the position", () => {
    expect(validateTicket(ticket(), limits(0))).toBeNull(); // $1,000 short needs $300
    expect(validateTicket(ticket({ qty: "400" }), limits(0))).toMatch(/needs ~12000\.00 of margin/);
    expect(
      validateTicket(ticket(), limits(0, margin({ accountType: "cash", leverage: "cash" }))),
    ).toMatch(/Cash accounts can't sell short/);
  });
  it("closing needs no buying power", () => {
    expect(validateTicket(ticket({ side: "buy" }), limits(-10, margin({ excess: 0 })))).toBeNull();
  });
  it("leveraged buys use the margin excess", () => {
    const buy = ticket({ side: "buy", qty: "399" });
    expect(validateTicket(buy, limits(0))).toBeNull(); // 399 * 100.01 * 25% = 9,975.99
    expect(validateTicket({ ...buy, qty: "401" }, limits(0))).toMatch(/Not enough buying power/);
  });
});

describe("live short positions", () => {
  it("are marked at the ask", () => {
    const p = {
      instrument: { multiplier: "1" },
      side: "short",
      qty: "-10",
      cost_basis: "-999.99",
      mark_price: null,
      market_value: null,
    } as unknown as Position;
    const live = livePosition(p, quote("99", "101"));
    expect(live.mark).toBe(101);
    expect(live.value).toBe(-1010);
    expect(live.pnl).toBeCloseTo(-10.01, 2);
    expect(live.pnlPct).toBeCloseTo(-1.001, 2);
  });
});
