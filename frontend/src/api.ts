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
}

export async function apiFetch<T>(path: string, opts: FetchOptions = {}): Promise<T> {
  const url = new URL(API_BASE + path, window.location.origin);
  for (const [k, v] of Object.entries(opts.params ?? {})) {
    if (v !== undefined && v !== null && v !== "") url.searchParams.set(k, String(v));
  }
  const key = opts.apiKey === undefined ? getStoredApiKey() : opts.apiKey;
  const res = await fetch(url, {
    headers: key ? { "X-API-Key": key } : {},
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
  return (await res.json()) as T;
}

export const api = {
  health: (signal?: AbortSignal) => apiFetch<Health>("/health", { apiKey: null, signal }),
  checkKey: (apiKey: string) => apiFetch<{ ok: boolean }>("/auth/check", { apiKey }),
  searchInstruments: (
    query: { q?: string; asset_class?: AssetClass | ""; limit?: number },
    signal?: AbortSignal,
  ) => apiFetch<Instrument[]>("/instruments", { params: query, signal }),
};
