import { describe, expect, it } from "vitest";
import type { BrokerConfig, Snapshot } from "./api";
import {
  estimate,
  feeFor,
  floorToStep,
  isMultipleOf,
  marketOrderProblem,
  qtyFromNotional,
  roundToStep,
  validateTicket,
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

const quote = (bid: string, ask: string, ageSec = 1): Snapshot => ({
  type: "quote",
  instrument_id: "x",
  symbol: "BTC-USD",
  source: "coinbase",
  bid,
  ask,
  bid_size: "1",
  ask_size: "1",
  last: bid,
  last_size: "1",
  ref_price: null,
  ref_kind: null,
  quote_ts: new Date(Date.now() - ageSec * 1000).toISOString(),
  trade_ts: null,
});

const base: TicketInput = {
  side: "buy",
  type: "market",
  qty: "0.1",
  limit: "",
  stop: "",
  quote: quote("49999.99", "50000"),
  cfg: CFG,
  assetClass: "crypto",
};
const LIMITS = {
  lot: "0.00000001",
  minQty: "0.00000001",
  tick: "0.01",
  available: "0.5",
  buyingPower: 100_000,
};

describe("exact decimal helpers", () => {
  it("checks multiples without float error", () => {
    expect(isMultipleOf("0.30000001", "0.00000001")).toBe(true);
    expect(isMultipleOf("0.3", "0.1")).toBe(true); // 0.3 % 0.1 !== 0 with floats
    expect(isMultipleOf("190.055", "0.01")).toBe(false);
    expect(isMultipleOf("5", "0.25")).toBe(true);
  });
  it("floors and rounds to steps", () => {
    expect(floorToStep("0.123456789", "0.00000001")).toBe("0.12345678");
    expect(floorToStep("7.99", "1")).toBe("7");
    expect(roundToStep(58815.926, "0.01")).toBe("58815.93");
    expect(roundToStep(0.016634, "0.00001")).toBe("0.01663");
  });
  it("converts a dollar amount to a lot-rounded quantity", () => {
    expect(qtyFromNotional("1000", "50000", "0.00000001")).toBe("0.02");
    expect(qtyFromNotional("1000", "352.57", "1")).toBe("2");
  });
});

describe("estimates", () => {
  it("market buy costs the ask plus taker fee", () => {
    expect(estimate(base)).toEqual({
      price: 50000,
      notional: 5000,
      fee: 30,
      total: 5030,
      liquidity: "taker",
    });
  });
  it("resting limit is a maker at its own price; marketable limit is a taker at the ask", () => {
    expect(estimate({ ...base, type: "limit", limit: "49000" })).toMatchObject({
      price: 49000,
      liquidity: "maker",
      fee: 19.6,
    });
    expect(estimate({ ...base, type: "limit", limit: "51000" })).toMatchObject({
      price: 50000,
      liquidity: "taker",
    });
  });
  it("sell shows proceeds after fees", () => {
    expect(estimate({ ...base, side: "sell" }).total).toBeCloseTo(4999.999 - 30, 1);
  });
  it("stock fees default to zero; per-share schedules apply min and 1% cap", () => {
    expect(feeFor("equity", 3525.7, 10, "taker", CFG)).toBe(0);
    const perShare = { ...CFG, equity_per_share: "0.005", equity_min_commission: "1" };
    expect(feeFor("equity", 3525.7, 10, "taker", perShare)).toBe(1); // min
    expect(feeFor("equity", 50, 1000, "taker", perShare)).toBe(0.5); // capped at 1%
  });
});

describe("validation mirrors the server", () => {
  it("accepts a good order", () => {
    expect(validateTicket(base, LIMITS)).toBeNull();
  });
  it.each([
    [{ qty: "" }, "Enter a quantity."],
    [{ qty: "abc" }, "positive number"],
    [{ qty: "0.000000001" }, "multiple of 0.00000001"],
    [{ type: "limit" as const }, "Enter a limit price."],
    [{ type: "limit" as const, limit: "100.005" }, "multiple of 0.01"],
    [{ type: "stop" as const, stop: "" }, "Enter a stop price."],
    [{ quote: quote("341.08", "370.18") }, "Spread is 8.2%"],
    [{ quote: quote("1", "1.001", 600) }, "10 min old"],
    [{ side: "sell" as const, qty: "1" }, "at most 0.5"],
    [{ qty: "3" }, "Not enough buying power"],
  ])("rejects %o", (patch, message) => {
    expect(validateTicket({ ...base, ...patch }, LIMITS)).toContain(message);
  });
  it("market guard handles missing quotes", () => {
    expect(marketOrderProblem(undefined, CFG)).toContain("No two-sided quote");
  });
});
