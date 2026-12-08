// Typed client for the VoidTrader backend. Prices/quantities arrive as decimal strings
// and stay strings until display — converting to JS numbers would lose precision.

export type AssetClass = "equity" | "etf" | "crypto" | "forex" | "future" | "option" | "index";

export interface Instrument {
  id: string;
  symbol: string;
  exchange_code: string;
  asset_class: AssetClass;
  name: string;
  currency: string;
  base_currency: string | null;
  tick_size: string;
  lot_size: string;
  min_qty: string;
  multiplier: string;
  shortable: boolean;
  marginable: boolean;
  easy_to_borrow: boolean;
  maint_margin_pct: string | null;
  status: "active" | "inactive";
}

export interface Health {
  status: "ok" | "degraded";
  version: string;
  env: string;
  checks: Record<string, "ok" | "error" | "disabled">;
}

export interface Me {
  id: string;
  username: string;
  display_name: string | null;
  role: "admin" | "user";
  is_admin: boolean;
  /** May write custom strategy code (otherwise: the built-in library only). */
  can_run_code: boolean;
  created_at: string;
  last_login_at: string | null;
}

export interface AuthConfig {
  signup_enabled: boolean;
  signup_requires_approval: boolean;
  site_notice: string;
  password_min_length: number;
}

export const API_BASE = "/api/v1";
export const LOGOUT_EVENT = "voidtrader:logout";
const CSRF_COOKIE = "vt_csrf";

export class ApiError extends Error {
  constructor(
    public readonly status: number,
    message: string,
  ) {
    super(message);
    this.name = "ApiError";
  }
}

/** The CSRF token the backend set at sign-in; echoed in a header on every change. */
function csrfToken(): string | null {
  const m = document.cookie.match(new RegExp(`(?:^|; )${CSRF_COOKIE}=([^;]*)`));
  return m?.[1] ? decodeURIComponent(m[1]) : null;
}

interface FetchOptions {
  /** A request that works signed out (a 401 doesn't sign the page out). */
  anonymous?: boolean;
  params?: Record<string, string | number | boolean | undefined | null>;
  signal?: AbortSignal;
  method?: "GET" | "POST" | "PATCH" | "DELETE";
  body?: unknown;
}

export async function apiFetch<T>(path: string, opts: FetchOptions = {}): Promise<T> {
  const url = new URL(API_BASE + path, window.location.origin);
  for (const [k, v] of Object.entries(opts.params ?? {})) {
    if (v !== undefined && v !== null && v !== "") url.searchParams.set(k, String(v));
  }
  const method = opts.method ?? "GET";
  const headers: Record<string, string> = {};
  const csrf = method === "GET" ? null : csrfToken();
  if (csrf) headers["X-CSRF-Token"] = csrf;
  if (opts.body !== undefined) headers["Content-Type"] = "application/json";
  const res = await fetch(url, {
    method,
    credentials: "same-origin",
    headers,
    body: opts.body === undefined ? undefined : JSON.stringify(opts.body),
    signal: opts.signal,
  });
  if (!res.ok) {
    let detail = res.statusText;
    try {
      const body = (await res.json()) as { detail?: unknown };
      if (typeof body.detail === "string") detail = body.detail;
    } catch {
      // non-JSON error body
    }
    if (res.status === 401 && !opts.anonymous) {
      window.dispatchEvent(new Event(LOGOUT_EVENT));
    }
    throw new ApiError(res.status, detail);
  }
  if (res.status === 204) return undefined as T;
  return (await res.json()) as T;
}

// ------------------------------------------------------------------ market data

export type Timeframe = "1m" | "5m" | "15m" | "1h" | "1d";
export const TIMEFRAMES: Timeframe[] = ["1m", "5m", "15m", "1h", "1d"];

/** OHLCV bar. Prices/volume are exact decimal strings; `t` is the bar start (ISO, UTC). */
export interface Bar {
  t: string;
  o: string;
  h: string;
  l: string;
  c: string;
  v: string;
  n: number | null;
}

export interface BarsResponse {
  instrument_id: string;
  symbol: string;
  timeframe: Timeframe;
  source: string | null;
  bars: Bar[];
  errors: string[];
}

/** Latest top-of-book + last trade for one instrument. */
export interface Snapshot {
  type: "quote";
  instrument_id: string;
  symbol: string;
  source: string;
  bid: string | null;
  bid_size: string | null;
  ask: string | null;
  ask_size: string | null;
  last: string | null;
  last_size: string | null;
  ref_price: string | null;
  ref_kind: "prev_close" | "open_24h" | null;
  quote_ts: string | null;
  trade_ts: string | null;
}

export type FeedState = "disabled" | "idle" | "connecting" | "connected" | "disconnected";

export interface FeedStatus {
  type: "status";
  source: string;
  state: FeedState;
  since: string;
  detail: string | null;
}

export interface BarMessage {
  type: "bar";
  instrument_id: string;
  timeframe: Timeframe;
  closed: boolean;
  bar: Bar;
}

export interface Watchlist {
  id: string;
  name: string;
  items: { instrument: Instrument }[];
}

export const api = {
  health: (signal?: AbortSignal) => apiFetch<Health>("/health", { anonymous: true, signal }),
  authConfig: () => apiFetch<AuthConfig>("/auth/config", { anonymous: true }),
  me: () => apiFetch<Me>("/auth/me", { anonymous: true }),
  login: (username: string, password: string) =>
    apiFetch<Me>("/auth/login", {
      method: "POST",
      anonymous: true,
      body: { username, password },
    }),
  signup: (username: string, password: string, display_name?: string) =>
    apiFetch<Me>("/auth/signup", {
      method: "POST",
      anonymous: true,
      body: { username, password, display_name: display_name || null },
    }),
  logout: () => apiFetch<void>("/auth/logout", { method: "POST", anonymous: true }),
  changePassword: (current_password: string, new_password: string) =>
    apiFetch<void>("/auth/password", { method: "POST", body: { current_password, new_password } }),
  logoutEverywhere: () => apiFetch<void>("/auth/logout-everywhere", { method: "POST" }),
  searchInstruments: (
    query: { q?: string; asset_class?: AssetClass | ""; limit?: number },
    signal?: AbortSignal,
  ) => apiFetch<Instrument[]>("/instruments", { params: query, signal }),
  instrument: (id: string, signal?: AbortSignal) =>
    apiFetch<Instrument>(`/instruments/${encodeURIComponent(id)}`, { signal }),
  bars: (instrumentId: string, timeframe: Timeframe, limit = 1000, signal?: AbortSignal) =>
    apiFetch<BarsResponse>("/bars", {
      params: { instrument_id: instrumentId, timeframe, limit },
      signal,
    }),
  marketdataStatus: (signal?: AbortSignal) =>
    apiFetch<{ worker: "online" | "offline"; sources: Record<string, FeedStatus> }>(
      "/marketdata/status",
      { signal },
    ),
  watchlists: (signal?: AbortSignal) => apiFetch<Watchlist[]>("/watchlists", { signal }),
  createWatchlist: (name: string) =>
    apiFetch<Watchlist>("/watchlists", { method: "POST", body: { name } }),
  addToWatchlist: (watchlistId: string, instrumentId: string) =>
    apiFetch<Watchlist>(`/watchlists/${watchlistId}/items`, {
      method: "POST",
      body: { instrument_id: instrumentId },
    }),
  removeFromWatchlist: (watchlistId: string, instrumentId: string) =>
    apiFetch<Watchlist>(`/watchlists/${watchlistId}/items/${instrumentId}`, {
      method: "DELETE",
    }),
};

// ------------------------------------------------------------------ broker

export type Side = "buy" | "sell";
export type OrderType = "market" | "limit" | "stop" | "stop_limit" | "trailing_stop";
export type OrderClass = "simple" | "bracket" | "oco" | "oto";
export type TimeInForce = "day" | "gtc" | "ioc" | "fok";
export type OrderStatus =
  "new" | "held" | "partially_filled" | "filled" | "canceled" | "expired" | "rejected";
export const OPEN_STATUSES: OrderStatus[] = ["new", "partially_filled"];

export type AccountType = "cash" | "margin";
export type Leverage = "cash" | "regt" | "intraday";

export interface MarginCall {
  id: string;
  kind: "maintenance" | "regt";
  amount: string;
  issued_at: string;
  due_at: string;
}

export interface Account {
  id: string;
  name: string;
  type: AccountType;
  base_currency: string;
  starting_balance: string;
  cash: string;
  /** Dividends earned (ex-date passed) but not paid yet; negative = owed on shorts. */
  dividends_receivable: string;
  reserved: string;
  buying_power: string;
  positions_value: string;
  equity: string;
  capital: string;
  realized_pnl: string;
  unrealized_pnl: string;
  total_pnl: string;
  day_pnl: string | null;
  leverage: Leverage;
  overnight_buying_power: string;
  non_marginable_buying_power: string;
  long_market_value: string;
  short_market_value: string;
  initial_margin: string;
  maintenance_margin: string;
  excess_liquidity: string;
  margin_loan: string;
  day_trades: number;
  margin_calls: MarginCall[];
}

export interface Position {
  instrument: Instrument;
  side: "long" | "short";
  /** Negative for shorts. */
  qty: string;
  avg_price: string;
  cost_basis: string;
  mark_price: string | null;
  market_value: string | null;
  unrealized_pnl: string | null;
  unrealized_pnl_pct: string | null;
  opened_at: string;
}

export interface Order {
  id: string;
  client_order_id: string;
  account_id: string;
  instrument_id: string;
  symbol: string;
  side: Side;
  type: OrderType;
  tif: TimeInForce;
  qty: string;
  filled_qty: string;
  limit_price: string | null;
  stop_price: string | null;
  avg_fill_price: string | null;
  status: OrderStatus;
  triggered: boolean;
  extended_hours: boolean;
  order_class: OrderClass;
  parent_id: string | null;
  oco_group: string | null;
  trail_amount: string | null;
  trail_percent: string | null;
  hwm: string | null;
  position_effect: "open" | "close" | null;
  reject_reason: string | null;
  source: string;
  created_at: string | null;
  updated_at: string | null;
  expires_at: string | null;
  closed_at: string | null;
}

export interface Fill {
  id: string;
  order_id: string;
  account_id: string;
  instrument_id: string;
  symbol: string;
  ts: string | null;
  side: Side;
  qty: string;
  price: string;
  notional: string;
  commission: string;
  liquidity: "maker" | "taker";
  realized_pnl: string | null;
  position_effect: "open" | "close" | "both";
  day_trade: boolean;
}

export type CorporateActionType =
  | "forward_split"
  | "reverse_split"
  | "stock_dividend"
  | "cash_dividend"
  | "name_change"
  | "cash_merger"
  | "stock_merger"
  | "stock_and_cash_merger"
  | "spin_off"
  | "worthless_removal";

/** What a split, dividend, merger … did to an account. */
export interface CorporateEntry {
  id: string;
  ts: string;
  action_id: string;
  type: CorporateActionType;
  effective_date: string;
  instrument: Instrument;
  /** Position before the event (negative: short). */
  qty: string;
  /** Cash in (+) or out (-). */
  cash: string;
  status: "done" | "pending" | "paid" | "canceled";
  pay_date: string | null;
  paid_at: string | null;
  memo: string;
}

/** An announced (or recent) event for a stock. */
export interface CorporateAction {
  id: string;
  type: CorporateActionType;
  symbol: string;
  description: string;
  effective_date: string;
  record_date: string | null;
  payable_date: string | null;
  rate: string | null;
  cash: string | null;
  new_symbol: string | null;
  special: boolean;
  status: "pending" | "applied" | "skipped";
  note: string | null;
}

export interface ActivityEntry {
  ts: string;
  kind: string;
  ledger: string;
  amount: string;
  currency: string;
  memo: string | null;
  instrument_id: string | null;
  order_id: string | null;
  fill_id: string | null;
}

export interface EquityPoint {
  t: string;
  equity: string;
  pnl: string;
}

export interface BrokerConfig {
  crypto_taker_bps: string;
  crypto_maker_bps: string;
  equity_per_share: string;
  equity_min_commission: string;
  max_quote_age: number;
  max_spread_pct: string;
  market_buffer_pct: string;
  sec_fee_per_million: string;
  taf_per_share: string;
  taf_max: string;
  fill_model: "size_limited" | "full";
  collar_pct: string;
  margin_initial_pct: string;
  margin_maint_long_pct: string;
  margin_maint_short_pct: string;
  margin_min_equity: string;
  day_trading_rules: "intraday" | "pdt" | "none";
  pdt_min_equity: string;
  margin_rate: string;
  borrow_rate_etb: string;
  borrow_rate_htb: string;
}

export type SessionState = "regular" | "pre" | "post" | "closed";

export interface MarketSession {
  state: SessionState;
  calendar: "us_equity" | "24/7";
  next_open: string | null;
  next_close: string | null;
  holiday: string | null;
  early_close: boolean;
}

export interface OrderRequest {
  account_id: string;
  instrument_id: string;
  side: Side;
  type: OrderType;
  qty: string;
  tif: TimeInForce;
  limit_price?: string;
  stop_price?: string;
  client_order_id?: string;
  source?: "ui" | "api" | "bot";
  extended_hours?: boolean;
  trail_amount?: string;
  trail_percent?: string;
  order_class?: OrderClass;
  take_profit?: { limit_price: string };
  stop_loss?: { stop_price: string; limit_price?: string };
}

export type EquityRange = "1d" | "1w" | "1m" | "3m" | "all";

export const market = {
  session: (instrumentId: string, signal?: AbortSignal) =>
    apiFetch<MarketSession>("/market/session", { params: { instrument_id: instrumentId }, signal }),
};

export const broker = {
  config: (signal?: AbortSignal) => apiFetch<BrokerConfig>("/broker/config", { signal }),
  accounts: (signal?: AbortSignal) => apiFetch<Account[]>("/accounts", { signal }),
  account: (id: string, signal?: AbortSignal) => apiFetch<Account>(`/accounts/${id}`, { signal }),
  createAccount: (name: string, starting_balance: string, type: AccountType = "cash") =>
    apiFetch<Account>("/accounts", { method: "POST", body: { name, starting_balance, type } }),
  renameAccount: (id: string, name: string) =>
    apiFetch<Account>(`/accounts/${id}`, { method: "PATCH", body: { name } }),
  setAccountType: (id: string, type: AccountType) =>
    apiFetch<Account>(`/accounts/${id}`, { method: "PATCH", body: { type } }),
  deleteAccount: (id: string) => apiFetch<void>(`/accounts/${id}`, { method: "DELETE" }),
  deposit: (id: string, amount: string) =>
    apiFetch<Account>(`/accounts/${id}/deposit`, { method: "POST", body: { amount } }),
  reset: (id: string) => apiFetch<Account>(`/accounts/${id}/reset`, { method: "POST" }),
  positions: (id: string, signal?: AbortSignal) =>
    apiFetch<Position[]>(`/accounts/${id}/positions`, { signal }),
  corporateActions: (id: string, signal?: AbortSignal) =>
    apiFetch<CorporateEntry[]>(`/accounts/${id}/corporate-actions`, { signal }),
  instrumentActions: (instrumentId: string, signal?: AbortSignal) =>
    apiFetch<CorporateAction[]>(`/instruments/${instrumentId}/corporate-actions`, { signal }),
  activity: (id: string, signal?: AbortSignal) =>
    apiFetch<ActivityEntry[]>(`/accounts/${id}/activity`, { params: { limit: 200 }, signal }),
  equity: (id: string, range: EquityRange, signal?: AbortSignal) =>
    apiFetch<EquityPoint[]>(`/accounts/${id}/equity`, { params: { range }, signal }),
  orders: (accountId: string, status: "open" | "closed" | "all", signal?: AbortSignal) =>
    apiFetch<Order[]>("/orders", {
      params: { account_id: accountId, status, limit: 200 },
      signal,
    }),
  fills: (accountId: string, signal?: AbortSignal) =>
    apiFetch<Fill[]>("/fills", { params: { account_id: accountId, limit: 200 }, signal }),
  placeOrder: (req: OrderRequest) => apiFetch<Order>("/orders", { method: "POST", body: req }),
  cancelOrder: (id: string) => apiFetch<Order>(`/orders/${id}`, { method: "DELETE" }),
  replaceOrder: (id: string, body: { qty?: string; limit_price?: string; stop_price?: string }) =>
    apiFetch<Order>(`/orders/${id}`, { method: "PATCH", body }),
};
