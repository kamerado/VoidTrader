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
  status: "active" | "inactive";
}

export interface Health {
  status: "ok" | "degraded";
  version: string;
  env: string;
  checks: Record<string, "ok" | "error" | "disabled">;
}

export const API_BASE = "/api/v1";
const KEY_STORAGE = "voidtrader.apiKey";
export const LOGOUT_EVENT = "voidtrader:logout";

export class ApiError extends Error {
  constructor(
    public readonly status: number,
    message: string,
  ) {
    super(message);
    this.name = "ApiError";
  }
}

export function getStoredApiKey(): string | null {
  try {
    return localStorage.getItem(KEY_STORAGE);
  } catch {
    return null;
  }
}

export function storeApiKey(key: string | null): void {
  try {
    if (key) localStorage.setItem(KEY_STORAGE, key);
    else localStorage.removeItem(KEY_STORAGE);
  } catch {
    // storage unavailable (private mode); the key just won't persist
  }
}

interface FetchOptions {
  apiKey?: string | null;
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
  const key = opts.apiKey === undefined ? getStoredApiKey() : opts.apiKey;
  const headers: Record<string, string> = key ? { "X-API-Key": key } : {};
  if (opts.body !== undefined) headers["Content-Type"] = "application/json";
  const res = await fetch(url, {
    method: opts.method ?? "GET",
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
    if (res.status === 401 && opts.apiKey === undefined) {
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
  health: (signal?: AbortSignal) => apiFetch<Health>("/health", { apiKey: null, signal }),
  checkKey: (apiKey: string) => apiFetch<{ ok: boolean }>("/auth/check", { apiKey }),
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
