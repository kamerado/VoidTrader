import { describe, expect, it } from "vitest";
import type { BrokerConfig, MarketSession, Snapshot } from "./api";
import { describeSession } from "./components/MarketStatus";
import { isExtendedHours } from "./components/PriceChart";
import {
  estimate,
  priceGuard,
  regulatoryFees,
  sessionNote,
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
  sec_fee_per_million: "27.80",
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
const q = (bid: string, ask: string, ageSec = 1): Snapshot => ({
  type: "quote",
  instrument_id: "a",
  symbol: "AAPL",
  source: "alpaca",
  bid,
  ask,
  bid_size: "100",
  ask_size: "100",
  last: bid,
  last_size: "1",
  ref_price: null,
  ref_kind: null,
  quote_ts: new Date(Date.now() - ageSec * 1000).toISOString(),
  trade_ts: null,
});
const stock: TicketInput = {
  side: "buy",
  type: "market",
  qty: "10",
  limit: "",
  stop: "",
  quote: q("200", "200.02"),
  cfg: CFG,
  assetClass: "equity",
  session: "regular",
};
const LIM = { lot: "1", minQty: "1", tick: "0.01", available: "50", buyingPower: 100_000 };
const t = (iso: string) => Date.parse(iso) / 1000;

describe("sessions in the ticket", () => {
  it("queues market orders outside regular hours instead of blocking on a stale quote", () => {
    const closed = { ...stock, session: "closed" as const, quote: q("341.08", "370.18", 3600) };
    expect(validateTicket(closed, LIM)).toBeNull();
    expect(sessionNote(closed)).toContain("fill at the open");
    expect(validateTicket({ ...closed, session: "regular" }, LIM)).toContain("min old");
  });
  it("explains when a limit order will start working", () => {
    expect(sessionNote({ ...stock, type: "limit", limit: "199", session: "post" })).toContain(
      "Extended hours",
    );
    expect(
      sessionNote({ ...stock, type: "limit", limit: "199", session: "post", extendedHours: true }),
    ).toBeNull();
    expect(
      sessionNote({
        ...stock,
        type: "limit",
        limit: "199",
        session: "closed",
        extendedHours: true,
      }),
    ).toContain("04:00 ET");
    expect(sessionNote(stock)).toBeNull();
  });
});

describe("price guards mirror the server", () => {
  it.each([
    [{ type: "limit" as const, limit: "221" }, "above the ask"],
    [{ type: "limit" as const, limit: "179", side: "sell" as const }, "below the bid"],
    [{ type: "stop" as const, stop: "200" }, "buy stop must be above the ask"],
    [
      { type: "stop" as const, stop: "200.01", side: "sell" as const },
      "sell stop must be below the bid",
    ],
  ])("%o", (patch, message) => {
    expect(priceGuard({ ...stock, ...patch })).toContain(message);
  });
  it("allows sensible prices", () => {
    expect(priceGuard({ ...stock, type: "limit", limit: "219" })).toBeNull();
    expect(priceGuard({ ...stock, type: "stop", stop: "201" })).toBeNull();
  });
});

describe("regulatory fees", () => {
  it("apply to stock sales only, rounded up per fee", () => {
    expect(regulatoryFees("equity", "sell", 200_000, 1000, CFG)).toBeCloseTo(5.73, 2);
    expect(regulatoryFees("equity", "buy", 200_000, 1000, CFG)).toBe(0);
    expect(regulatoryFees("crypto", "sell", 200_000, 1000, CFG)).toBe(0);
  });
  it("are included in the sell estimate", () => {
    const est = estimate({ ...stock, side: "sell", qty: "1000" });
    expect(est.fee).toBeCloseTo(5.73, 2); // 200,000 notional at the bid
  });
});

describe("extended-hours shading", () => {
  it("marks bars outside 09:30-16:00 New York (DST-aware)", () => {
    expect(isExtendedHours(t("2026-12-01T14:29:00Z"))).toBe(true); // 09:29 EST
    expect(isExtendedHours(t("2026-12-01T14:30:00Z"))).toBe(false); // 09:30 EST
    expect(isExtendedHours(t("2026-12-01T20:59:00Z"))).toBe(false); // 15:59
    expect(isExtendedHours(t("2026-12-01T21:00:00Z"))).toBe(true); // 16:00
    expect(isExtendedHours(t("2026-07-01T13:30:00Z"))).toBe(false); // 09:30 EDT
  });
});

describe("market status wording", () => {
  const base: MarketSession = {
    state: "closed",
    calendar: "us_equity",
    next_open: "2026-11-27T14:30:00Z",
    next_close: "2026-11-27T18:00:00Z",
    holiday: "Thanksgiving Day",
    early_close: true,
  };
  it("names holidays and the next open", () => {
    const d = describeSession(base);
    expect(d.label).toBe("Closed — Thanksgiving Day");
    expect(d.detail).toContain("09:30 ET");
  });
  it("crypto is 24/7", () => {
    expect(describeSession({ ...base, calendar: "24/7" }).label).toBe("24/7");
  });
  it("flags early closes", () => {
    expect(describeSession({ ...base, state: "regular", holiday: null }).detail).toContain(
      "13:00 ET (early close)",
    );
  });
});

describe("zero prices from the feed", () => {
  it("are treated as no quote on that side", () => {
    const noAsk = { ...stock, quote: q("331.62", "0") };
    expect(estimate(noAsk).price).toBeNull();
    expect(validateTicket(noAsk, LIM)).toContain("No two-sided quote");
  });
});
