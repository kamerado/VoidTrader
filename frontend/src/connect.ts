// Ways in from outside (Phase 6b): API keys for external bots and webhook signals.

import { apiFetch, type AccountType } from "./api";
import { GUARDRAILS, type Guardrails } from "./livebots";

/** External bots and webhooks: the live-bot limits minus the drawdown limit. */
export type ExternalGuardrails = Omit<Guardrails, "max_drawdown_pct">;

export interface ApiKeyInfo {
  id: string;
  name: string;
  key_id: string;
  account_id: string;
  account_name: string | null;
  permission: "trade" | "read";
  guardrails: Guardrails;
  created_at: string;
  last_used_at: string | null;
}

export type NewApiKey = ApiKeyInfo & { secret: string };

export interface WebhookInfo {
  id: string;
  name: string;
  account_id: string;
  account_name: string | null;
  enabled: boolean;
  token_hint: string;
  default_qty: string | null;
  symbols: string[] | null;
  guardrails: Guardrails;
  created_at: string;
  last_signal_at: string | null;
}

export type NewWebhook = WebhookInfo & { token: string; path: string };

export interface WebhookEvent {
  id: string;
  ts: string;
  status: "ok" | "rejected" | "error" | "ignored";
  message: string;
  payload: string;
  order_id: string | null;
}

export interface SignalResult {
  ok: boolean;
  status: WebhookEvent["status"];
  message: string;
  order_id: string | null;
}

export interface AccountTarget {
  account_id?: string;
  new_account?: { name?: string; cash: number; type: AccountType };
}

export const connect = {
  keys: (signal?: AbortSignal) => apiFetch<ApiKeyInfo[]>("/api-keys", { signal }),
  createKey: (
    body: AccountTarget & {
      name: string;
      permission: "trade" | "read";
      guardrails: Partial<Guardrails>;
    },
  ) => apiFetch<NewApiKey>("/api-keys", { method: "POST", body }),
  updateKey: (id: string, body: { name?: string; permission?: "trade" | "read" }) =>
    apiFetch<ApiKeyInfo>(`/api-keys/${id}`, { method: "PATCH", body }),
  revokeKey: (id: string) => apiFetch<void>(`/api-keys/${id}`, { method: "DELETE" }),

  hooks: (signal?: AbortSignal) => apiFetch<WebhookInfo[]>("/webhooks", { signal }),
  createHook: (
    body: AccountTarget & {
      name: string;
      default_qty: string | null;
      symbols: string[] | null;
      guardrails: Partial<Guardrails>;
    },
  ) => apiFetch<NewWebhook>("/webhooks", { method: "POST", body }),
  updateHook: (id: string, body: { enabled?: boolean; name?: string }) =>
    apiFetch<WebhookInfo>(`/webhooks/${id}`, { method: "PATCH", body }),
  rotateHook: (id: string) => apiFetch<NewWebhook>(`/webhooks/${id}/rotate`, { method: "POST" }),
  deleteHook: (id: string) => apiFetch<void>(`/webhooks/${id}`, { method: "DELETE" }),
  events: (id: string, signal?: AbortSignal) =>
    apiFetch<WebhookEvent[]>(`/webhooks/${id}/events`, { params: { limit: 50 }, signal }),
  test: (id: string, message: string) =>
    apiFetch<SignalResult>(`/webhooks/${id}/test`, { method: "POST", body: { message } }),
};

export const connectKeys = {
  keys: ["api-keys"] as const,
  hooks: ["webhooks"] as const,
  events: (id: string) => ["webhook-events", id] as const,
};

export const EXTERNAL_GUARDRAILS = GUARDRAILS.filter((g) => g.key !== "max_drawdown_pct").map(
  (g) =>
    g.key === "max_daily_loss_pct"
      ? {
          ...g,
          help: "Once today's loss reaches this share of the day's starting equity, only orders that reduce a position are accepted until tomorrow",
        }
      : g,
);

export const DEFAULT_EXTERNAL: Record<keyof ExternalGuardrails, string> = {
  max_order_value: "",
  max_position_pct: "",
  max_orders_per_day: "200",
  max_daily_loss_pct: "5",
};

/** Form text → limits (empty = off), plus the names of invalid fields. */
export function parseExternal(text: Record<keyof ExternalGuardrails, string>): {
  value: Partial<Guardrails>;
  bad: (keyof ExternalGuardrails)[];
} {
  const value: Partial<Guardrails> = {};
  const bad: (keyof ExternalGuardrails)[] = [];
  for (const g of EXTERNAL_GUARDRAILS) {
    const key = g.key as keyof ExternalGuardrails;
    const raw = text[key].trim();
    if (raw === "") {
      value[key] = null;
      continue;
    }
    const n = Number(raw);
    if (!Number.isFinite(n) || n <= 0 || (g.integer && !Number.isInteger(n))) bad.push(key);
    else value[key] = n;
  }
  return { value, bad };
}

/** "AAPL, btcusd  ETH/USD" → ["AAPL", "BTCUSD", "ETH/USD"]; empty → null (any symbol). */
export function parseSymbols(text: string): string[] | null {
  const out = [...new Set(text.split(/[\s,]+/).map((s) => s.trim().toUpperCase()))].filter(Boolean);
  return out.length ? out : null;
}

/** Where external bots point their Alpaca base URL. */
export function botApiBase(origin = window.location.origin): string {
  return `${origin}/api/bot`;
}

export function wsOrigin(origin = window.location.origin): string {
  return origin.replace(/^http/, "ws");
}

export function pythonSnippet(key: { key_id: string; secret: string }, origin?: string): string {
  const base = botApiBase(origin);
  return `# pip install alpaca-py
from alpaca.trading.client import TradingClient
from alpaca.trading.requests import MarketOrderRequest
from alpaca.trading.enums import OrderSide, TimeInForce

trading = TradingClient("${key.key_id}", "${key.secret}",
                        url_override="${base}")
print(trading.get_account().equity)
trading.submit_order(MarketOrderRequest(
    symbol="BTC/USD", qty=0.01, side=OrderSide.BUY, time_in_force=TimeInForce.GTC))`;
}

export function curlSnippet(key: { key_id: string; secret: string }, origin?: string): string {
  return `curl ${botApiBase(origin)}/v2/account \\
  -H "APCA-API-KEY-ID: ${key.key_id}" \\
  -H "APCA-API-SECRET-KEY: ${key.secret}"`;
}

export const TV_TEMPLATES: { label: string; message: string }[] = [
  {
    label: "TradingView strategy (follows its orders)",
    message:
      '{"symbol": "{{ticker}}", "action": "{{strategy.order.action}}", "qty": "{{strategy.order.contracts}}"}',
  },
  { label: "Fixed buy", message: '{"symbol": "{{ticker}}", "action": "buy", "qty": 10}' },
  { label: "Close the position", message: '{"symbol": "{{ticker}}", "action": "close"}' },
  {
    label: "Limit buy with take-profit and stop-loss",
    message:
      '{"symbol": "AAPL", "action": "buy", "qty": 5, "type": "limit", "limit_price": 180, "take_profit": 195, "stop_loss": 172}',
  },
];
