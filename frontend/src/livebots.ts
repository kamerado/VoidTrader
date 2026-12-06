// Live bots (Phase 6): strategies running unattended against their own paper account.

import { apiFetch, type AccountType, type Order } from "./api";
import type { ParamValue, Point, Report, ReportFill, Run } from "./backtest";

export type BotStatus = "stopped" | "starting" | "running" | "stopping" | "error";

export interface Guardrails {
  max_order_value: number | null;
  max_position_pct: number | null;
  max_orders_per_day: number | null;
  max_daily_loss_pct: number | null;
  max_drawdown_pct: number | null;
}

export interface LiveBot {
  id: string;
  name: string;
  strategy_id: string | null;
  class_name: string | null;
  params: Record<string, ParamValue>;
  account_id: string;
  account_name: string | null;
  guardrails: Guardrails;
  warmup_bars: number;
  extended_hours: boolean;
  desired: "running" | "stopped";
  status: BotStatus;
  stale: boolean;
  stop_reason: string | null;
  error_line: number | null;
  symbols: string[];
  subscriptions: [string, string][];
  started_at: string | null;
  stopped_at: string | null;
  heartbeat_at: string | null;
  created_at: string;
  equity: string | null;
  pnl: string | null;
  capital: string | null;
}

export interface LiveBotDetail extends LiveBot {
  code: string;
}

export interface BotLogLine {
  id: number;
  ts: string;
  level: string;
  source: "bot" | "system";
  message: string;
}

export type BotOrder = Order & { tag: string | null };

export interface CreateBotRequest {
  name: string;
  strategy_id?: string;
  run_id?: string;
  class_name?: string | null;
  params?: Record<string, ParamValue>;
  account_id?: string;
  new_account?: { name?: string; cash: number; type: AccountType };
  guardrails?: Partial<Guardrails>;
  warmup_bars?: number;
  extended_hours?: boolean;
  start?: boolean;
}

export const live = {
  list: (signal?: AbortSignal) => apiFetch<LiveBot[]>("/bots", { signal }),
  get: (id: string, signal?: AbortSignal) => apiFetch<LiveBotDetail>(`/bots/${id}`, { signal }),
  create: (req: CreateBotRequest) =>
    apiFetch<LiveBotDetail>("/bots", { method: "POST", body: req }),
  update: (
    id: string,
    body: {
      name?: string;
      params?: Record<string, ParamValue>;
      guardrails?: Partial<Guardrails>;
      warmup_bars?: number;
      extended_hours?: boolean;
      refresh_code?: boolean;
    },
  ) => apiFetch<LiveBotDetail>(`/bots/${id}`, { method: "PATCH", body }),
  start: (id: string) => apiFetch<LiveBotDetail>(`/bots/${id}/start`, { method: "POST" }),
  stop: (id: string, flatten = false) =>
    apiFetch<LiveBotDetail>(`/bots/${id}/stop`, { method: "POST", body: { flatten } }),
  stopAll: (flatten: boolean) =>
    apiFetch<{ stopped: number; closed: string[] }>("/bots/stop-all", {
      method: "POST",
      body: { flatten },
    }),
  remove: (id: string) => apiFetch<void>(`/bots/${id}`, { method: "DELETE" }),
  logs: (id: string, after?: number, signal?: AbortSignal) =>
    apiFetch<BotLogLine[]>(`/bots/${id}/logs`, { params: { after }, signal }),
  plots: (id: string, signal?: AbortSignal) =>
    apiFetch<Record<string, [string, number][]>>(`/bots/${id}/plots`, { signal }),
  orders: (id: string, signal?: AbortSignal) =>
    apiFetch<BotOrder[]>(`/bots/${id}/orders`, { signal }),
  checks: (id: string, signal?: AbortSignal) => apiFetch<Run[]>(`/bots/${id}/checks`, { signal }),
  createCheck: (id: string, body: CheckRequest) =>
    apiFetch<Run>(`/bots/${id}/checks`, { method: "POST", body }),
};

export const liveKeys = {
  all: ["live-bots"] as const,
  one: (id: string) => ["live-bot", id] as const,
  plots: (id: string) => ["live-bot-plots", id] as const,
  orders: (id: string) => ["live-bot-orders", id] as const,
  checks: (id: string) => ["live-bot-checks", id] as const,
};

/** What to call the bot's state, and how to colour it. */
export function statusOf(bot: LiveBot): { label: string; tone: "ok" | "warn" | "bad" | "off" } {
  if (bot.stale) return { label: "not responding", tone: "bad" };
  switch (bot.status) {
    case "running":
      return { label: "running", tone: "ok" };
    case "starting":
      return { label: "starting", tone: "warn" };
    case "stopping":
      return { label: "stopping", tone: "warn" };
    case "error":
      return { label: "stopped: problem", tone: "bad" };
    default:
      return { label: "stopped", tone: "off" };
  }
}

/** Should be running (or is on its way): offer Stop rather than Start. */
export function isLive(bot: LiveBot): boolean {
  return bot.desired === "running" || bot.status === "starting" || bot.status === "running";
}

export const GUARDRAILS: {
  key: keyof Guardrails;
  label: string;
  unit: string;
  help: string;
  integer?: boolean;
}[] = [
  {
    key: "max_daily_loss_pct",
    label: "Daily loss limit",
    unit: "%",
    help: "Stop and close positions if today's loss reaches this share of the day's starting equity",
  },
  {
    key: "max_drawdown_pct",
    label: "Drawdown limit",
    unit: "%",
    help: "Stop and close positions if P&L falls this far (as % of capital) below its best level",
  },
  {
    key: "max_order_value",
    label: "Largest order",
    unit: "$",
    help: "Reject any single order worth more than this",
  },
  {
    key: "max_position_pct",
    label: "Largest position",
    unit: "% of equity",
    help: "Reject orders that would make one position bigger than this",
  },
  {
    key: "max_orders_per_day",
    label: "Orders per day",
    unit: "",
    help: "Reject orders beyond this many in a trading day",
    integer: true,
  },
];

export const DEFAULT_GUARDRAILS: Guardrails = {
  max_order_value: null,
  max_position_pct: null,
  max_orders_per_day: 200,
  max_daily_loss_pct: 5,
  max_drawdown_pct: 25,
};

/** Form text → guardrails (empty = off). Returns the names of invalid fields too. */
export function parseGuardrails(text: Record<keyof Guardrails, string>): {
  value: Guardrails;
  bad: (keyof Guardrails)[];
} {
  const value = { ...DEFAULT_GUARDRAILS };
  const bad: (keyof Guardrails)[] = [];
  for (const g of GUARDRAILS) {
    const raw = text[g.key].trim();
    if (raw === "") {
      value[g.key] = null;
      continue;
    }
    const n = Number(raw);
    if (!Number.isFinite(n) || n <= 0 || (g.integer && !Number.isInteger(n))) bad.push(g.key);
    else value[g.key] = n;
  }
  return { value, bad };
}

export function guardrailText(g: Guardrails): Record<keyof Guardrails, string> {
  const out = {} as Record<keyof Guardrails, string>;
  for (const def of GUARDRAILS) out[def.key] = g[def.key] == null ? "" : String(g[def.key]);
  return out;
}

export function describeGuardrail(key: keyof Guardrails, v: number | null): string {
  if (v == null) return "off";
  const def = GUARDRAILS.find((g) => g.key === key);
  if (def?.unit === "$") return `$${v.toLocaleString()}`;
  return `${v.toLocaleString()}${def?.unit ? (def.unit.startsWith("%") ? def.unit : ` ${def.unit}`) : ""}`;
}

/** "AAPL 5m, MSFT 5m" */
export function subscriptionText(bot: LiveBot): string {
  return bot.subscriptions.map(([s, tf]) => `${s} ${tf}`).join(", ") || bot.symbols.join(", ");
}

export function since(iso: string | null, now = Date.now()): string {
  if (!iso) return "—";
  const s = Math.max(0, Math.round((now - Date.parse(iso)) / 1000));
  if (s < 60) return `${s}s`;
  if (s < 3600) return `${Math.floor(s / 60)}m`;
  if (s < 86400) return `${Math.floor(s / 3600)}h ${Math.floor((s % 3600) / 60)}m`;
  return `${Math.floor(s / 86400)}d ${Math.floor((s % 86400) / 3600)}h`;
}

// ------------------------------------------------------------------ consistency checks

export interface CheckRequest {
  start?: string | null;
  end?: string | null;
  spread_bps: number;
  tolerance_bps: number;
}

export type Verdict = "consistent" | "close" | "different" | "no_trades";

export interface CheckSide {
  ts: string;
  qty: number;
  price: number;
  commission: number;
  fills: number;
}

export type CheckRowStatus = "matched" | "live_only" | "backtest_only" | "bot_off";

export interface CheckRow {
  status: CheckRowStatus;
  symbol: string;
  side: "buy" | "sell";
  tag: string | null;
  live: CheckSide | null;
  backtest: CheckSide | null;
  time_diff_s: number | null;
  /** Positive: the live fill was worse. */
  price_diff_bps: number | null;
  qty_diff_pct: number | null;
  ok: boolean;
}

export interface CheckSummary {
  live_orders: number;
  backtest_orders: number;
  matched: number;
  live_only: number;
  backtest_only: number;
  bot_off: number;
  qty_mismatches: number;
  outside_tolerance: number;
  match_rate: number | null;
  price_diff_bps: {
    mean: number | null;
    median: number | null;
    worst: number | null;
    best: number | null;
  };
  live_pnl: number;
  backtest_pnl: number;
  backtest_pnl_bot_on: number;
  live_fees: number;
  backtest_fees: number;
  suggested_spread_bps: number | null;
}

export interface Consistency {
  verdict: Verdict;
  reasons: string[];
  summary: CheckSummary;
  rows: CheckRow[];
  tolerance_bps: number;
  window_s: number;
  marks: Record<string, number>;
  bot_id: string;
  notes: string[];
  gaps: [string, string][];
  live_equity: Point[];
  initial_positions: [string, string, string][];
  warmup_bars: number;
}

export type CheckReport = Report & { consistency: Consistency };

export const VERDICTS: Record<Verdict, { label: string; tone: "ok" | "warn" | "bad" | "off" }> = {
  consistent: { label: "Consistent", tone: "ok" },
  close: { label: "Mostly consistent", tone: "warn" },
  different: { label: "Different", tone: "bad" },
  no_trades: { label: "No trades yet", tone: "off" },
};

export const ROW_STATUS: Record<CheckRowStatus, string> = {
  matched: "matched",
  live_only: "live only",
  backtest_only: "backtest only",
  bot_off: "bot was off",
};

export type CheckPeriod = "run" | "24h" | "7d" | "custom";

/** The period a preset stands for (empty: the server picks the bot's latest run). */
export function checkPeriod(
  preset: CheckPeriod,
  custom: { start: string; end: string },
  now = new Date(),
): { start?: string; end?: string } {
  if (preset === "run") return {};
  if (preset === "custom")
    return {
      start: custom.start ? new Date(custom.start).toISOString() : undefined,
      end: custom.end ? new Date(custom.end).toISOString() : undefined,
    };
  const hours = preset === "24h" ? 24 : 24 * 7;
  return {
    start: new Date(now.getTime() - hours * 3_600_000).toISOString(),
    end: now.toISOString(),
  };
}

/** "+3.2 bp" with the sign; "—" for none. */
export function bp(x: number | null | undefined, digits = 1): string {
  if (x == null) return "—";
  return `${x > 0 ? "+" : ""}${x.toFixed(digits)} bp`;
}

/** The fills of one side of the comparison as report fills (for chart markers). */
export function sideFills(rows: CheckRow[], side: "live" | "backtest"): ReportFill[] {
  return rows.flatMap((r) => {
    const s = r[side];
    return s
      ? [
          {
            ts: s.ts,
            symbol: r.symbol,
            side: r.side,
            qty: s.qty,
            price: s.price,
            commission: s.commission,
            realized_pnl: null,
            tag: r.tag,
          },
        ]
      : [];
  });
}
