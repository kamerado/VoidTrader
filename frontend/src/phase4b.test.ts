import { describe, expect, it } from "vitest";
import type { BrokerConfig, Order, Snapshot } from "./api";
import {
  committedToSells,
  estimate,
  orderClassFor,
  trailStart,
  validateExits,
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
const q: Snapshot = {
  type: "quote",
  instrument_id: "btc",
  symbol: "BTC-USD",
  source: "coinbase",
  bid: "99.99",
  ask: "100",
  bid_size: "5",
  ask_size: "5",
  last: "100",
  last_size: "1",
  ref_price: null,
  ref_kind: null,
  quote_ts: new Date().toISOString(),
  trade_ts: null,
};
const base: TicketInput = {
  side: "buy",
  type: "market",
  qty: "1",
  limit: "",
  stop: "",
  quote: q,
  cfg: CFG,
  assetClass: "crypto",
};
const LIM = {
  lot: "0.00000001",
  minQty: "0.00000001",
  tick: "0.01",
  available: "2",
  buyingPower: 1e6,
};

const order = (o: Partial<Order>): Order =>
  ({
    instrument_id: "btc",
    side: "sell",
    status: "new",
    qty: "1",
    filled_qty: "0",
    oco_group: null,
    ...o,
  }) as Order;

describe("order class from the ticket's exits", () => {
  it.each([
    [{}, "simple"],
    [{ exits: { tp: "110", sl: "95" } }, "bracket"],
    [{ exits: { tp: "110" } }, "oto"],
    [{ type: "limit" as const, side: "sell" as const, limit: "120", exits: { sl: "90" } }, "oco"],
    [{ type: "stop" as const, stop: "105", exits: { tp: "110" } }, "simple"],
  ])("%o → %s", (patch, cls) => {
    expect(orderClassFor({ ...base, ...patch })).toBe(cls);
  });
});

describe("exit validation mirrors the server", () => {
  it.each([
    [{ exits: { tp: "99", sl: "95" } }, "Take-profit must be above"],
    [{ exits: { tp: "110", sl: "101" } }, "Stop-loss must be below"],
    [{ exits: { tp: "110.005" } }, "multiple of 0.01"],
    [
      { type: "limit" as const, side: "sell" as const, limit: "120", exits: { sl: "125" } },
      "below the limit",
    ],
  ])("%o", (patch, message) => {
    expect(validateExits({ ...base, ...patch }, "0.01")).toContain(message);
  });
  it("accepts a sensible bracket and checks against a limit entry price", () => {
    expect(validateExits({ ...base, exits: { tp: "110", sl: "95" } }, "0.01")).toBeNull();
    expect(
      validateExits({ ...base, type: "limit", limit: "90", exits: { sl: "92" } }, "0.01"),
    ).toContain("below the entry price");
  });
});

describe("trailing stops in the ticket", () => {
  it("previews where the stop starts", () => {
    expect(
      trailStart({
        ...base,
        side: "sell",
        type: "trailing_stop",
        trail: { mode: "pct", value: "5" },
      }),
    ).toBeCloseTo(94.99, 2);
    expect(trailStart({ ...base, type: "trailing_stop", trail: { mode: "amt", value: "3" } })).toBe(
      103,
    );
    expect(
      estimate({ ...base, side: "sell", type: "trailing_stop", trail: { mode: "amt", value: "1" } })
        .price,
    ).toBeCloseTo(98.99, 2);
  });
  it.each([
    [{ value: "" }, "how far"],
    [{ value: "60" }, "at most 50"],
    [{ mode: "amt" as const, value: "0.005" }, "multiple of 0.01"],
  ])("validates %o", (trail, message) => {
    const t: TicketInput = {
      ...base,
      side: "sell",
      type: "trailing_stop",
      trail: { mode: "pct", ...trail },
    };
    expect(validateTicket(t, LIM)).toContain(message);
  });
});

describe("available to sell", () => {
  it("counts an OCO pair once and ignores held legs", () => {
    const orders = [
      order({ oco_group: "g", qty: "1" }),
      order({ oco_group: "g", qty: "1" }),
      order({ qty: "0.5" }),
      order({ status: "held", qty: "3" }),
      order({ side: "buy", qty: "9" }),
    ];
    expect(committedToSells(orders, "btc")).toBe(1.5);
  });
});
