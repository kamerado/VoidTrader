// Order-ticket maths. Validation (lot/tick multiples) is exact, using BigInt on decimal
// strings; cost estimates are display-only floats. The server re-checks everything.

import type { AssetClass, BrokerConfig, OrderType, Side, Snapshot } from "./api";

const DECIMAL = /^(\d+\.?\d*|\.\d+)$/;

export function isDecimal(s: string): boolean {
  return DECIMAL.test(s.trim());
}

function scaleOf(s: string): number {
  const i = s.indexOf(".");
  return i < 0 ? 0 : s.length - i - 1;
}

function toUnits(s: string, scale: number): bigint {
  const [int = "0", frac = ""] = s.trim().split(".");
  return BigInt((int || "0") + frac.padEnd(scale, "0").slice(0, scale));
}

function fromUnits(units: bigint, scale: number): string {
  const neg = units < 0n;
  const digits = (neg ? -units : units).toString().padStart(scale + 1, "0");
  const int = digits.slice(0, digits.length - scale);
  const frac = scale ? digits.slice(-scale).replace(/0+$/, "") : "";
  return `${neg ? "-" : ""}${int}${frac ? `.${frac}` : ""}`;
}

/** Exact: is `value` a whole multiple of `step` (e.g. lot size, tick size)? */
export function isMultipleOf(value: string, step: string): boolean {
  const scale = Math.max(scaleOf(value), scaleOf(step));
  const s = toUnits(step, scale);
  return s > 0n && toUnits(value, scale) % s === 0n;
}

/** Exact: largest multiple of `step` that is <= `value`. */
export function floorToStep(value: string, step: string): string {
  const scale = Math.max(scaleOf(value), scaleOf(step));
  const s = toUnits(step, scale);
  return fromUnits((toUnits(value, scale) / s) * s, scale);
}

/** Nearest multiple of `step` to a float price (e.g. from a click on the chart). */
export function roundToStep(value: number, step: string): string {
  const decimals = scaleOf(step);
  const n = Math.round(value / Number(step)) * Number(step);
  return fromUnits(toUnits(n.toFixed(decimals), decimals), decimals);
}

/** Quantity (rounded down to the lot size) that `amount` of cash buys at `price`. */
export function qtyFromNotional(amount: string, price: string, lot: string): string {
  const p = Number(price);
  if (!p || !isDecimal(amount)) return "0";
  const raw = Number(amount) / p;
  return floorToStep(raw.toFixed(scaleOf(lot) + 2), lot);
}

export interface Estimate {
  price: number | null;
  notional: number | null;
  fee: number | null;
  /** Buy: cash needed (notional + fee). Sell: proceeds (notional - fee). */
  total: number | null;
  liquidity: "maker" | "taker" | null;
}

export interface TicketInput {
  side: Side;
  type: OrderType;
  qty: string;
  limit: string;
  stop: string;
  quote: Snapshot | undefined;
  cfg: BrokerConfig | undefined;
  assetClass: AssetClass;
}

export function feeFor(
  assetClass: AssetClass,
  notional: number,
  qty: number,
  liquidity: "maker" | "taker",
  cfg: BrokerConfig | undefined,
): number {
  if (!cfg) return 0;
  let fee: number;
  if (assetClass === "crypto") {
    const bps = Number(liquidity === "taker" ? cfg.crypto_taker_bps : cfg.crypto_maker_bps);
    fee = (notional * bps) / 10_000;
  } else {
    fee = qty * Number(cfg.equity_per_share);
    if (fee > 0) fee = Math.min(Math.max(fee, Number(cfg.equity_min_commission)), notional * 0.01);
  }
  // Same rounding as the server: nearest cent, halves rounded up.
  return fee > 0 ? Math.round(fee * 100 + 1e-9) / 100 : 0;
}

export function estimate(t: TicketInput): Estimate {
  const none: Estimate = { price: null, notional: null, fee: null, total: null, liquidity: null };
  const qty = isDecimal(t.qty) ? Number(t.qty) : 0;
  const bid = t.quote?.bid ? Number(t.quote.bid) : null;
  const ask = t.quote?.ask ? Number(t.quote.ask) : null;
  const touch = t.side === "buy" ? ask : bid;
  const limit = isDecimal(t.limit) ? Number(t.limit) : null;
  const stop = isDecimal(t.stop) ? Number(t.stop) : null;
  let price: number | null = null;
  let liquidity: "maker" | "taker" = "taker";
  if (t.type === "market") price = touch;
  else if (t.type === "stop") price = stop;
  else if (t.type === "limit" && limit !== null) {
    const marketable = touch !== null && (t.side === "buy" ? touch <= limit : touch >= limit);
    price = marketable ? touch : limit;
    liquidity = marketable ? "taker" : "maker";
  } else if (t.type === "stop_limit") price = limit;
  if (price === null || !qty)
    return { ...none, price, liquidity: price === null ? null : liquidity };
  const notional = Math.round(price * qty * 100) / 100;
  const fee = feeFor(t.assetClass, notional, qty, liquidity, t.cfg);
  return {
    price,
    notional,
    fee,
    total: t.side === "buy" ? notional + fee : notional - fee,
    liquidity,
  };
}

/** Mirrors the server's market-order guard (stale quote / wide spread). */
export function marketOrderProblem(
  quote: Snapshot | undefined,
  cfg: BrokerConfig | undefined,
  now = Date.now(),
): string | null {
  if (!quote?.bid || !quote.ask) return "No two-sided quote — use a limit order.";
  if (cfg && quote.quote_ts) {
    const age = (now - Date.parse(quote.quote_ts)) / 1000;
    if (age > cfg.max_quote_age)
      return `Quote is ${Math.round(age / 60)} min old — the market may be closed. Use a limit order.`;
  }
  const bid = Number(quote.bid);
  const ask = Number(quote.ask);
  const spread = ((ask - bid) / ((ask + bid) / 2)) * 100;
  if (cfg && spread > Number(cfg.max_spread_pct))
    return `Spread is ${spread.toFixed(1)}% — a market order would fill badly. Use a limit order.`;
  return null;
}

export interface Limits {
  lot: string;
  minQty: string;
  tick: string;
  /** Sell: quantity you hold that isn't already committed to other sell orders. */
  available: string | null;
  buyingPower: number | null;
}

/** First problem that would make the server reject the order, or null. */
export function validateTicket(t: TicketInput, lim: Limits): string | null {
  if (!t.qty.trim()) return "Enter a quantity.";
  if (!isDecimal(t.qty) || Number(t.qty) <= 0) return "Quantity must be a positive number.";
  if (!isMultipleOf(t.qty, lim.lot)) return `Quantity must be a multiple of ${lim.lot}.`;
  if (Number(t.qty) < Number(lim.minQty)) return `Minimum quantity is ${lim.minQty}.`;
  const needsLimit = t.type === "limit" || t.type === "stop_limit";
  const needsStop = t.type === "stop" || t.type === "stop_limit";
  for (const [name, value, needed] of [
    ["Limit", t.limit, needsLimit],
    ["Stop", t.stop, needsStop],
  ] as const) {
    if (!needed) continue;
    if (!isDecimal(value) || Number(value) <= 0) return `Enter a ${name.toLowerCase()} price.`;
    if (!isMultipleOf(value, lim.tick)) return `${name} price must be a multiple of ${lim.tick}.`;
  }
  if (t.type === "market") {
    const problem = marketOrderProblem(t.quote, t.cfg);
    if (problem) return problem;
  }
  if (t.side === "sell" && lim.available !== null && Number(t.qty) > Number(lim.available))
    return `You can sell at most ${lim.available} (cash accounts can't short).`;
  if (t.side === "buy" && lim.buyingPower !== null) {
    const est = estimate(t);
    if (est.total !== null && est.total > lim.buyingPower) return "Not enough buying power.";
  }
  return null;
}
