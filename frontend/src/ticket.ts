// Order-ticket maths. Validation (lot/tick multiples) is exact, using BigInt on decimal
// strings; cost estimates are display-only floats. The server re-checks everything.

import type {
  AccountType,
  AssetClass,
  BrokerConfig,
  Instrument,
  Leverage,
  Order,
  OrderClass,
  OrderType,
  SessionState,
  Side,
  Snapshot,
} from "./api";

const DECIMAL = /^(\d+\.?\d*|\.\d+)$/;

/** A positive price, or null ("0" from a feed means no quote on that side). */
export function px(s: string | null | undefined): number | null {
  const n = s ? Number(s) : NaN;
  return Number.isFinite(n) && n > 0 ? n : null;
}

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
  /** Market session now (stocks); undefined = treat as open. */
  session?: SessionState;
  extendedHours?: boolean;
  /** Trailing stops: trail by percent or by a price amount. */
  trail?: { mode: "pct" | "amt"; value: string };
  /** Exit legs: take-profit limit and/or stop-loss stop price. */
  exits?: { tp?: string; sl?: string };
}

/** SEC + FINRA TAF on US stock sales, each rounded up to the cent (mirrors the server). */
export function regulatoryFees(
  assetClass: AssetClass,
  side: Side,
  notional: number,
  qty: number,
  cfg: BrokerConfig | undefined,
): number {
  if (!cfg || assetClass === "crypto" || side === "buy") return 0;
  const up = (n: number) => (n > 0 ? Math.ceil(n * 100 - 1e-9) / 100 : 0);
  const sec = up((notional * Number(cfg.sec_fee_per_million ?? 0)) / 1_000_000);
  const taf = up(Math.min(qty * Number(cfg.taf_per_share ?? 0), Number(cfg.taf_max ?? 0)));
  return sec + taf;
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
  const bid = px(t.quote?.bid);
  const ask = px(t.quote?.ask);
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
  else if (t.type === "trailing_stop") price = trailStart(t);
  if (price === null || !qty)
    return { ...none, price, liquidity: price === null ? null : liquidity };
  const notional = Math.round(price * qty * 100) / 100;
  const fee =
    feeFor(t.assetClass, notional, qty, liquidity, t.cfg) +
    regulatoryFees(t.assetClass, t.side, notional, qty, t.cfg);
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
  const bid = px(quote?.bid);
  const ask = px(quote?.ask);
  if (!quote || bid === null || ask === null) return "No two-sided quote — use a limit order.";
  if (cfg && quote.quote_ts) {
    const age = (now - Date.parse(quote.quote_ts)) / 1000;
    if (age > cfg.max_quote_age)
      return `Quote is ${Math.round(age / 60)} min old — the market may be closed. Use a limit order.`;
  }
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
  /** The current position and what working exits already cover (enables short rules). */
  position?: PositionContext;
  margin?: MarginContext;
}

export interface PositionContext {
  /** Signed: negative = short. */
  held: number;
  committedSells: number;
  committedCovers: number;
}

export interface MarginContext {
  accountType: AccountType;
  leverage: Leverage;
  /** Equity not yet claimed by positions and orders (the server's "excess"). */
  excess: number;
  cfg: BrokerConfig;
  instrument: Pick<
    Instrument,
    "symbol" | "asset_class" | "shortable" | "marginable" | "maint_margin_pct" | "multiplier"
  >;
}

export type Effect = "open" | "close";

const formatQty = (n: number) => String(Number(n.toPrecision(12)));

/** Does the order reduce the position or open/increase one? Mirrors the server, which
 * refuses one order that would flip a position from long to short (or back). */
export function positionEffect(
  side: Side,
  qty: number,
  pos: PositionContext,
  margin: boolean,
): { effect: Effect; problem: string | null } {
  const fmt = formatQty;
  if (side === "sell" && pos.held > 0) {
    const free = pos.held - pos.committedSells;
    if (qty <= free) return { effect: "close", problem: null };
    if (margin && pos.committedSells === 0)
      return {
        effect: "close",
        problem: `You hold ${fmt(pos.held)}: sell ${fmt(pos.held)} to close first, then sell short in a separate order.`,
      };
    return {
      effect: "close",
      problem: `You can sell at most ${fmt(free)}${margin ? "" : " (cash accounts can't short)"}.`,
    };
  }
  if (side === "buy" && pos.held < 0) {
    const short = -pos.held;
    const free = short - pos.committedCovers;
    if (qty <= free) return { effect: "close", problem: null };
    return {
      effect: "close",
      problem:
        pos.committedCovers === 0
          ? `You're short ${fmt(short)}: buy ${fmt(short)} to cover first, then buy more in a separate order.`
          : `Only ${fmt(free)} left to cover (the rest has cover orders working).`,
    };
  }
  return { effect: "open", problem: null };
}

/** Why this instrument can't be sold short from this account, if it can't. */
export function shortProblem(m: MarginContext): string | null {
  const i = m.instrument;
  if (m.accountType !== "margin")
    return "Cash accounts can't sell short — switch this account to margin in Portfolio.";
  if (i.asset_class === "crypto") return "US brokers don't allow short selling crypto.";
  if (!i.shortable) return `${i.symbol} isn't available to borrow, so it can't be shorted.`;
  if (!i.marginable) return `${i.symbol} isn't marginable, so it can't be shorted.`;
  if (m.leverage === "cash")
    return `Short selling needs at least ${Number(m.cfg.margin_min_equity).toLocaleString()} of equity.`;
  return null;
}

/** Margin a position needs under the account's current leverage (mirrors the server). */
export function marginRequirement(qty: number, price: number, m: MarginContext): number {
  const i = m.instrument;
  const c = m.cfg;
  const value = Math.abs(qty * price * Number(i.multiplier));
  const house = Number(i.maint_margin_pct ?? 0);
  const marginable = i.marginable && i.asset_class !== "crypto";
  let maint: number;
  if (qty >= 0) maint = marginable ? (value * Math.max(Number(c.margin_maint_long_pct), house)) / 100 : value;
  else if (price < 5) maint = Math.max(value, 2.5 * Math.abs(qty));
  else
    maint = Math.max(
      (value * Math.max(Number(c.margin_maint_short_pct), house)) / 100,
      5 * Math.abs(qty),
    );
  if (m.leverage === "intraday") return maint;
  if (m.leverage === "regt")
    return qty >= 0 && !marginable
      ? value
      : Math.max((value * Number(c.margin_initial_pct)) / 100, maint);
  return value;
}

/** Margin an opening order would claim (incl. the buy-side fee), or null without a price. */
export function marginNeeded(t: TicketInput, m: MarginContext): number | null {
  const est = estimate(t);
  if (est.price === null || !isDecimal(t.qty)) return null;
  const qty = Number(t.qty) * (t.side === "buy" ? 1 : -1);
  return marginRequirement(qty, est.price, m) + (t.side === "buy" ? (est.fee ?? 0) : 0);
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
  if (t.type === "trailing_stop") {
    const v = t.trail?.value ?? "";
    if (!isDecimal(v) || Number(v) <= 0) return "Enter how far the stop should trail.";
    if (t.trail?.mode === "pct" && Number(v) > 50) return "Trail percent can be at most 50.";
    if (t.trail?.mode === "amt" && !isMultipleOf(v, lim.tick))
      return `Trail amount must be a multiple of ${lim.tick}.`;
  }
  const exitProblem = validateExits(t, lim.tick);
  if (exitProblem) return exitProblem;
  // Outside regular hours a stock market order is queued for the open, not checked now.
  if (t.type === "market" && (t.session === undefined || t.session === "regular")) {
    const problem = marketOrderProblem(t.quote, t.cfg);
    if (problem) return problem;
  }
  const guard = priceGuard(t);
  if (guard) return guard;
  if (lim.position) {
    const margin = lim.margin?.accountType === "margin";
    const { effect, problem } = positionEffect(t.side, Number(t.qty), lim.position, margin);
    if (problem) return problem;
    if (effect === "close") return null; // reducing a position needs no buying power
    if (t.side === "sell") {
      const why = lim.margin ? shortProblem(lim.margin) : "Cash accounts can't sell short.";
      if (why) return why;
    }
    if (lim.margin && lim.margin.leverage !== "cash") {
      const need = marginNeeded(t, lim.margin);
      if (need !== null && need > lim.margin.excess)
        return `Not enough buying power: needs ~${need.toFixed(2)} of margin, ${Math.max(0, lim.margin.excess).toFixed(2)} available.`;
      return null;
    }
  }
  if (t.side === "sell" && lim.available !== null && Number(t.qty) > Number(lim.available))
    return `You can sell at most ${lim.available} (cash accounts can't short).`;
  if (t.side === "buy" && lim.buyingPower !== null) {
    const est = estimate(t);
    if (est.total !== null && est.total > lim.buyingPower) return "Not enough buying power.";
  }
  return null;
}

/** Fat-finger / wrong-side checks (mirror the server's price_guard). */
export function priceGuard(t: TicketInput): string | null {
  const bid = px(t.quote?.bid);
  const ask = px(t.quote?.ask);
  if (bid === null || ask === null || !t.cfg) return null;
  const collar = Number(t.cfg.collar_pct ?? 10) / 100;
  const limit = isDecimal(t.limit) ? Number(t.limit) : null;
  const stop = isDecimal(t.stop) ? Number(t.stop) : null;
  if ((t.type === "limit" || t.type === "stop_limit") && limit !== null) {
    if (t.side === "buy" && limit > ask * (1 + collar))
      return `Limit is ${((limit / ask - 1) * 100).toFixed(0)}% above the ask — probably a typo.`;
    if (t.side === "sell" && limit < bid * (1 - collar))
      return `Limit is ${((1 - limit / bid) * 100).toFixed(0)}% below the bid — probably a typo.`;
  }
  if ((t.type === "stop" || t.type === "stop_limit") && stop !== null) {
    if (t.side === "buy" && stop <= ask)
      return "A buy stop must be above the ask (it would trigger immediately).";
    if (t.side === "sell" && stop >= bid)
      return "A sell stop must be below the bid (it would trigger immediately).";
  }
  return null;
}

/** What will happen to the order given the market session (stocks), or null if it can
 *  trade right away. */
export function sessionNote(t: TicketInput): string | null {
  if (!t.session || t.session === "regular") return null;
  if (t.type === "market")
    return t.session === "closed"
      ? "Market is closed — this order will wait and fill at the open."
      : "Regular trading is closed — this order will wait and fill at the next open.";
  if (t.type === "limit" && t.extendedHours) {
    return t.session === "closed" ? "Will start working at 04:00 ET (pre-market)." : null;
  }
  return "Will wait for regular hours (tick Extended hours to trade now).";
}


/** Where a trailing stop would start: bid - trail for a sell, ask + trail for a buy. */
export function trailStart(t: TicketInput): number | null {
  const ref = t.side === "sell" ? px(t.quote?.bid) : px(t.quote?.ask);
  const v = t.trail && isDecimal(t.trail.value) ? Number(t.trail.value) : null;
  if (ref === null || v === null) return null;
  const dist = t.trail?.mode === "pct" ? (ref * v) / 100 : v;
  return t.side === "sell" ? ref - dist : ref + dist;
}

/** Which kind of linked order the ticket's exits make, or "simple". */
export function orderClassFor(t: TicketInput): OrderClass {
  const tp = !!t.exits?.tp;
  const sl = !!t.exits?.sl;
  if (!tp && !sl) return "simple";
  if (t.type === "limit" && t.side === "sell" && sl && !tp) return "oco";
  if (t.type !== "market" && t.type !== "limit") return "simple";
  return tp && sl ? "bracket" : "oto";
}

/** Mirrors the server's bracket/OCO/OTO checks. */
export function validateExits(t: TicketInput, tick: string): string | null {
  const cls = orderClassFor(t);
  if (cls === "simple") return null;
  for (const [name, v] of [
    ["Take-profit", t.exits?.tp],
    ["Stop-loss", t.exits?.sl],
  ] as const) {
    if (v === undefined || v === "") continue;
    if (!isDecimal(v) || Number(v) <= 0) return `${name}: enter a price.`;
    if (!isMultipleOf(v, tick)) return `${name} price must be a multiple of ${tick}.`;
  }
  const tp = t.exits?.tp ? Number(t.exits.tp) : null;
  const sl = t.exits?.sl ? Number(t.exits.sl) : null;
  if (cls === "oco") {
    const take = isDecimal(t.limit) ? Number(t.limit) : null;
    if (take !== null && sl !== null && sl >= take)
      return "Stop-loss must be below the limit (take-profit).";
    return null;
  }
  const buy = t.side === "buy";
  const base =
    t.type === "limit" && isDecimal(t.limit)
      ? Number(t.limit)
      : buy
        ? px(t.quote?.ask)
        : px(t.quote?.bid);
  if (base !== null) {
    if (tp !== null && (buy ? tp <= base : tp >= base))
      return `Take-profit must be ${buy ? "above" : "below"} the entry price.`;
    if (sl !== null && (buy ? sl >= base : sl <= base))
      return `Stop-loss must be ${buy ? "below" : "above"} the entry price.`;
  }
  return null;
}

/** Shares committed to working sell orders (or, with side "buy", to orders covering a
 * short); an OCO pair covers the same shares once. */
export function committedToSells(orders: Order[], instrumentId: string, side: Side = "sell"): number {
  let total = 0;
  const groups = new Map<string, number>();
  for (const o of orders) {
    if (o.instrument_id !== instrumentId || o.side !== side) continue;
    if (side === "buy" && o.position_effect !== "close") continue;
    if (o.status !== "new" && o.status !== "partially_filled") continue; // held legs don't count yet
    const remaining = Number(o.qty) - Number(o.filled_qty);
    if (o.oco_group) groups.set(o.oco_group, Math.max(groups.get(o.oco_group) ?? 0, remaining));
    else total += remaining;
  }
  return total + [...groups.values()].reduce((a, b) => a + b, 0);
}
