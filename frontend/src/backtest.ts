// Strategies and backtests: API client, query keys and pure helpers for the Bots pages.

import { apiFetch } from "./api";

export type ParamType = "int" | "float" | "bool" | "str";
export type ParamValue = number | boolean | string;

export interface ParamInfo {
  name: string;
  type: ParamType;
  default: ParamValue;
  help: string | null;
}

export interface ClassInfo {
  name: string;
  doc: string | null;
  line: number;
  params: ParamInfo[];
}

export interface CodeInfo {
  classes: ClassInfo[];
  error: { message: string; line: number | null; column: number | null } | null;
}

export interface StrategySummary {
  id: string;
  name: string;
  updated_at: string;
}

export interface StrategyDetail extends StrategySummary {
  code: string;
  created_at: string;
  info: CodeInfo;
}

export interface Template {
  id: string;
  name: string;
  description: string;
  code: string;
}

export type RunStatus = "queued" | "running" | "done" | "failed" | "canceled";

export interface RunSummary {
  total_return: number | null;
  cagr: number | null;
  sharpe: number | null;
  sortino: number | null;
  max_drawdown: number | null;
  trades: number;
  win_rate: number | null;
  profit_factor: number | null;
  end_value: number;
  benchmark_return: number | null;
  fees: number;
  time_in_market: number;
  bars: number;
}

export interface RunSettings {
  start: string;
  end: string;
  cash: string;
  margin: boolean;
  spread_bps: number;
  fill_model: "full" | "size_limited";
  extended_hours: boolean;
  benchmark: string;
}

export interface Run {
  id: string;
  strategy_id: string | null;
  strategy_name: string;
  class_name: string | null;
  params: Record<string, ParamValue>;
  settings: RunSettings;
  status: RunStatus;
  progress: number;
  message: string | null;
  error: string | null;
  error_line: number | null;
  summary: RunSummary | null;
  created_at: string;
  started_at: string | null;
  finished_at: string | null;
  code?: string;
}

export interface BacktestRequest {
  strategy_id: string;
  class_name?: string | null;
  params: Record<string, ParamValue>;
  start: string;
  end: string;
  cash: number;
  margin: boolean;
  spread_bps: number;
  fill_model: "full" | "size_limited";
  extended_hours: boolean;
  benchmark: string;
}

export type Point = [string, number | null];
export type Candle = [string, number, number, number, number];

export interface ReportTrade {
  symbol: string;
  direction: "long" | "short";
  entry_ts: string;
  entry_price: number;
  qty: number;
  exit_ts: string | null;
  exit_price: number | null;
  pnl: number;
  commission: number;
  fills: number;
  tags: string[];
  return_pct: number | null;
}

export interface ReportFill {
  ts: string;
  symbol: string;
  side: "buy" | "sell";
  qty: number;
  price: number;
  commission: number;
  realized_pnl: number | null;
  tag: string | null;
}

export interface Report {
  version: number;
  strategy: string;
  params: Record<string, ParamValue>;
  symbols: string[];
  subscriptions: { symbol: string; timeframe: string }[];
  settings: Record<string, unknown>;
  metrics: Record<string, number | string | null>;
  monthly_returns: Record<string, number | null>;
  yearly_returns: Record<string, number | null>;
  equity: Point[];
  drawdown: Point[];
  benchmark_equity: Point[];
  daily_equity: Point[];
  trades: ReportTrade[];
  fills: ReportFill[];
  final_positions: { symbol: string; qty: number; avg_price: number; last: number | null }[];
  plots: Record<string, Point[]>;
  prices: Record<string, Candle[]>;
  logs: [string, string, string][];
  warnings: string[];
  run: { bars: number; ticks: number; seconds: number };
}

export const bots = {
  templates: (signal?: AbortSignal) => apiFetch<Template[]>("/strategy-templates", { signal }),
  strategies: (signal?: AbortSignal) => apiFetch<StrategySummary[]>("/strategies", { signal }),
  strategy: (id: string, signal?: AbortSignal) =>
    apiFetch<StrategyDetail>(`/strategies/${id}`, { signal }),
  createStrategy: (name: string, code: string) =>
    apiFetch<StrategyDetail>("/strategies", { method: "POST", body: { name, code } }),
  updateStrategy: (id: string, body: { name?: string; code?: string }) =>
    apiFetch<StrategyDetail>(`/strategies/${id}`, { method: "PATCH", body }),
  deleteStrategy: (id: string) => apiFetch<void>(`/strategies/${id}`, { method: "DELETE" }),
  inspect: (code: string, signal?: AbortSignal) =>
    apiFetch<CodeInfo>("/strategies/inspect", { method: "POST", body: { code }, signal }),
  runs: (strategyId?: string, signal?: AbortSignal) =>
    apiFetch<Run[]>("/backtests", { params: { strategy_id: strategyId }, signal }),
  run: (id: string, signal?: AbortSignal) => apiFetch<Run>(`/backtests/${id}`, { signal }),
  report: (id: string, signal?: AbortSignal) =>
    apiFetch<Report>(`/backtests/${id}/report`, { signal }),
  startRun: (req: BacktestRequest) => apiFetch<Run>("/backtests", { method: "POST", body: req }),
  cancelRun: (id: string) => apiFetch<Run>(`/backtests/${id}/cancel`, { method: "POST" }),
  deleteRun: (id: string) => apiFetch<void>(`/backtests/${id}`, { method: "DELETE" }),
};

export const botKeys = {
  templates: ["strategy-templates"] as const,
  strategies: ["strategies"] as const,
  strategy: (id: string) => ["strategy", id] as const,
  runs: (strategyId?: string) => ["backtests", strategyId ?? "all"] as const,
  run: (id: string) => ["backtest", id] as const,
  report: (id: string) => ["backtest-report", id] as const,
};

// ------------------------------------------------------------------ helpers

export function isActive(status: RunStatus): boolean {
  return status === "queued" || status === "running";
}

/** "+12.34%" from a fraction (0.1234). */
export function pct(x: number | null | undefined, digits = 2): string {
  if (x === null || x === undefined || !Number.isFinite(x)) return "—";
  const v = x * 100;
  return `${v > 0 ? "+" : ""}${v.toFixed(digits)}%`;
}

/** "33.3%" from a fraction: for shares and rates, which have no sign. */
export function share(x: number | null | undefined, digits = 1): string {
  if (x === null || x === undefined || !Number.isFinite(x)) return "—";
  return `${(x * 100).toFixed(digits)}%`;
}

export function num(x: number | null | undefined, digits = 2): string {
  if (x === null || x === undefined || !Number.isFinite(x)) return "—";
  return x.toFixed(digits);
}

export function usd(x: number | null | undefined): string {
  if (x === null || x === undefined || !Number.isFinite(x)) return "—";
  const s = Math.abs(x).toLocaleString("en-US", {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  });
  return `${x < 0 ? "-" : ""}$${s}`;
}

export function tone(x: number | null | undefined): "up" | "down" | "" {
  if (x === null || x === undefined || x === 0 || !Number.isFinite(x)) return "";
  return x > 0 ? "up" : "down";
}

/** Values a parameter form starts with: the run's or else the code's defaults. */
export function initialParams(
  cls: ClassInfo | undefined,
  saved?: Record<string, ParamValue>,
): Record<string, ParamValue> {
  const out: Record<string, ParamValue> = {};
  for (const p of cls?.params ?? []) {
    const v = saved?.[p.name];
    out[p.name] = v !== undefined && typeof v === typeof p.default ? v : p.default;
  }
  return out;
}

/** Parse a form field into the parameter's type; null when it isn't valid. */
export function parseParam(p: ParamInfo, raw: string | boolean): ParamValue | null {
  if (p.type === "bool") return Boolean(raw);
  const s = String(raw).trim();
  if (p.type === "str") return s;
  if (s === "") return null;
  const n = Number(s);
  if (!Number.isFinite(n)) return null;
  if (p.type === "int" && !Number.isInteger(n)) return null;
  return n;
}

/** Only parameters that differ from the code's defaults (keeps run requests readable). */
export function changedParams(
  cls: ClassInfo | undefined,
  values: Record<string, ParamValue>,
): Record<string, ParamValue> {
  const out: Record<string, ParamValue> = {};
  for (const p of cls?.params ?? []) {
    if (p.name in values && values[p.name] !== p.default) out[p.name] = values[p.name]!;
  }
  return out;
}

export type PeriodPreset = "3m" | "1y" | "2y" | "5y";
export const PERIOD_PRESETS: PeriodPreset[] = ["3m", "1y", "2y", "5y"];

function isoDay(d: Date): string {
  return d.toISOString().slice(0, 10);
}

/** [start, end) for a preset ending today (the viewer's local date). */
export function presetPeriod(p: PeriodPreset, today = new Date()): [string, string] {
  const end = new Date(Date.UTC(today.getFullYear(), today.getMonth(), today.getDate()));
  const start = new Date(end);
  if (p === "3m") start.setUTCMonth(start.getUTCMonth() - 3);
  else start.setUTCFullYear(start.getUTCFullYear() - { "1y": 1, "2y": 2, "5y": 5 }[p]);
  return [isoDay(start), isoDay(end)];
}

export const MONTHS = [
  "Jan",
  "Feb",
  "Mar",
  "Apr",
  "May",
  "Jun",
  "Jul",
  "Aug",
  "Sep",
  "Oct",
  "Nov",
  "Dec",
];

/** Rows of the monthly-returns heatmap: one per year, 12 months + the year's return. */
export function monthlyGrid(
  monthly: Record<string, number | null>,
  yearly: Record<string, number | null>,
): { year: string; months: (number | null)[]; total: number | null }[] {
  const years = [...new Set(Object.keys(monthly).map((k) => k.slice(0, 4)))].sort();
  return years.map((year) => ({
    year,
    months: MONTHS.map((_, i) => monthly[`${year}-${String(i + 1).padStart(2, "0")}`] ?? null),
    total: yearly[year] ?? null,
  }));
}

/** Background for a return cell: green/red, stronger for bigger moves (saturates at ±10%). */
export function heat(x: number | null): string | undefined {
  if (x === null || !Number.isFinite(x) || x === 0) return undefined;
  const strength = Math.min(1, Math.abs(x) / 0.1);
  const color = x > 0 ? "38,166,154" : "239,83,80";
  return `rgba(${color},${(0.12 + 0.55 * strength).toFixed(2)})`;
}

export function duration(from: string | null, to: string | null): string {
  if (!from || !to) return "—";
  const h = (Date.parse(to) - Date.parse(from)) / 3_600_000;
  if (h < 1 / 60) return `${Math.round(h * 3600)}s`;
  if (h < 1) return `${Math.round(h * 60)}m`;
  if (h < 48) return `${h.toFixed(1)}h`;
  return `${(h / 24).toFixed(1)}d`;
}

/** Short description of a run's setup: "AAPL 5m · 2024-12-01 → 2026-12-01 · fast=10". */
export function runLabel(run: Pick<Run, "params" | "settings">): string {
  const p = Object.entries(run.params)
    .map(([k, v]) => `${k}=${String(v)}`)
    .join(", ");
  return `${run.settings.start} → ${run.settings.end}${p ? ` · ${p}` : ""}`;
}
