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

/** Suggested settings declared in the strategy (``presets = {...}``). */
export interface Preset {
  name: string;
  params: Record<string, ParamValue>;
}

export interface ClassInfo {
  name: string;
  doc: string | null;
  line: number;
  params: ParamInfo[];
  presets?: Preset[];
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
  /** Optimisations only: "optimize", what was ranked and what won. */
  kind?: "optimize";
  /** Consistency checks (replays of a live bot) only. */
  verdict?: "consistent" | "close" | "different" | "no_trades";
  match_rate?: number | null;
  live_orders?: number;
  backtest_orders?: number;
  objective?: string;
  backtests?: number;
  walk_forward?: boolean;
  efficiency?: number | null;
  best_params?: Record<string, ParamValue> | null;
  best_score?: number | null;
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
  warmup_bars?: number;
}

export type RunKind = "backtest" | "optimize" | "replay";

export interface WalkForwardSpec {
  folds: number;
  ratio: number;
  anchored: boolean;
}

export interface OptimizeSpec {
  space: Record<string, ParamValue[]>;
  method: "grid" | "random";
  samples: number;
  objective: string;
  min_trades: number;
  seed: number;
  walk_forward: WalkForwardSpec | null;
}

export interface Run {
  id: string;
  kind: RunKind;
  spec: OptimizeSpec | null;
  strategy_id: string | null;
  /** Consistency checks: the live bot replayed. */
  bot_id?: string | null;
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
  /** Bars of history fed in before the start (orders ignored), like a live bot's warm-up. */
  warmup_bars: number;
}

export interface OptimizeRequest extends BacktestRequest {
  space: Record<string, ParamValue[]>;
  method: "grid" | "random";
  samples: number;
  objective: string;
  min_trades: number;
  walk_forward: WalkForwardSpec | null;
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

export interface TrialMetrics {
  total_return: number | null;
  cagr: number | null;
  sharpe: number | null;
  sortino: number | null;
  calmar: number | null;
  max_drawdown: number | null;
  volatility: number | null;
  trades: number;
  win_rate: number | null;
  profit_factor: number | null;
  expectancy: number | null;
  time_in_market: number | null;
  fees: number | null;
  end_value: number | null;
  benchmark_return: number | null;
}

export interface Trial {
  params: Record<string, ParamValue>;
  /** Empty when the backtest failed. */
  metrics: Partial<TrialMetrics>;
  score: number | null;
  error: string | null;
}

export interface Fold {
  is_start: string;
  is_end: string;
  oos_start: string | null;
  oos_end: string | null;
  trials: Trial[];
  best_params: Record<string, ParamValue> | null;
  is_score: number | null;
  is_metrics: Partial<TrialMetrics> | null;
  oos_score: number | null;
  oos_metrics: Partial<TrialMetrics> | null;
  note: string | null;
}

export interface OptimizationReport {
  version: number;
  kind: "optimize";
  objective: string;
  objective_label: string;
  spec: OptimizeSpec;
  varied: string[];
  base_params: Record<string, ParamValue>;
  settings: Record<string, unknown>;
  folds: Fold[];
  oos: {
    metrics: Partial<TrialMetrics>;
    score: number | null;
    efficiency: number | null;
    equity: Point[];
    benchmark_equity: Point[];
    benchmark: string | null;
  } | null;
  warnings: string[];
  run: { backtests: number; failed: number; seconds: number; workers: number };
  first_error?: { message: string; line: number | null };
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
  optimizationReport: (id: string, signal?: AbortSignal) =>
    apiFetch<OptimizationReport>(`/backtests/${id}/report`, { signal }),
  startRun: (req: BacktestRequest) => apiFetch<Run>("/backtests", { method: "POST", body: req }),
  startOptimization: (req: OptimizeRequest) =>
    apiFetch<Run>("/optimizations", { method: "POST", body: req }),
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

/** Warm-up of a new backtest: covers a 200-day average or 12 months of momentum. */
export const DEFAULT_WARMUP = 300;

/** The preset whose values all match the form (unset parameters count as defaults). */
export function matchingPreset(
  cls: ClassInfo | undefined,
  values: Record<string, ParamValue | null>,
): number {
  const presets = cls?.presets ?? [];
  return presets.findIndex((preset) =>
    (cls?.params ?? []).every((p) => {
      const want = p.name in preset.params ? preset.params[p.name] : p.default;
      const have = values[p.name] ?? p.default;
      return want === have;
    }),
  );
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

/** Short description of a run's setup: "2024-12-01 → 2026-12-01 · fast=10". Optimisations
 * name what they varied: "… · vary fast, slow (12 sets, walk-forward ×4)". */
export function runLabel(
  run: Pick<Run, "params" | "settings"> & Partial<Pick<Run, "spec">>,
): string {
  const p = Object.entries(run.params)
    .map(([k, v]) => `${k}=${String(v)}`)
    .join(", ");
  let out = `${run.settings.start} → ${run.settings.end}${p ? ` · ${p}` : ""}`;
  const spec = run.spec;
  if (spec) {
    const sets =
      spec.method === "grid"
        ? comboCount(spec.space)
        : Math.min(comboCount(spec.space), spec.samples);
    const wf = spec.walk_forward ? `, walk-forward ×${spec.walk_forward.folds}` : "";
    out += ` · vary ${Object.keys(spec.space).join(", ")} (${sets} sets${wf})`;
  }
  return out;
}

// ------------------------------------------------------------------ optimisation

/** What an optimisation can rank by (higher is better for each). */
export const OBJECTIVES: [key: string, label: string, help: string][] = [
  ["sharpe", "Sharpe ratio", "Return per unit of volatility: rewards steady gains"],
  ["sortino", "Sortino ratio", "Like Sharpe, but only downside swings count against it"],
  ["calmar", "Calmar ratio", "Yearly return divided by the worst drawdown"],
  ["total_return", "Total return", "Plain profit; ignores how bumpy the ride was"],
  ["cagr", "Return per year", "Compound annual growth rate"],
  ["profit_factor", "Profit factor", "Gross profit ÷ gross loss"],
  ["expectancy", "Expectancy", "Average profit per trade"],
  ["max_drawdown", "Smallest drawdown", "The least painful fall from a peak"],
];

export function objectiveLabel(key: string): string {
  return OBJECTIVES.find((o) => o[0] === key)?.[1] ?? key;
}

export const MAX_TRIALS = 500;
export const MAX_BACKTESTS = 2000;

export function comboCount(space: Record<string, unknown[]>): number {
  const sizes = Object.values(space).map((v) => v.length);
  return sizes.length ? sizes.reduce((a, b) => a * b, 1) : 0;
}

/** from, from+step, … up to ``to`` (inclusive), rounded so 0.1 steps don't drift. Null when
 * the range is invalid or has more than ``max`` values. */
export function rangeValues(
  type: "int" | "float",
  from: string,
  to: string,
  step: string,
  max = 200,
): number[] | null {
  const a = Number(from);
  const b = Number(to);
  const d = Number(step);
  if (![a, b, d].every(Number.isFinite) || from.trim() === "" || to.trim() === "") return null;
  if (type === "int" && ![a, b, d].every(Number.isInteger)) return null;
  if (b < a) return null;
  if (a === b) return [a];
  if (!(d > 0)) return null;
  const n = Math.floor((b - a) / d + 1e-9) + 1;
  if (n > max) return null;
  const decimals = Math.max(...[from, step].map((x) => (x.split(".")[1] ?? "").length));
  return Array.from({ length: n }, (_, i) => Number((a + i * d).toFixed(decimals)));
}

/** Comma-separated values for a text parameter ("AAPL, MSFT"). */
export function listValues(text: string): string[] {
  return [
    ...new Set(
      text
        .split(",")
        .map((x) => x.trim())
        .filter(Boolean),
    ),
  ];
}

/** The best trial first; unranked ones (too few trades, failed) last. */
export function rankTrials(trials: Trial[]): Trial[] {
  return [...trials].sort((a, b) => {
    if (a.score === null || b.score === null)
      return a.score === null ? (b.score === null ? 0 : 1) : -1;
    return b.score - a.score;
  });
}

export function paramText(params: Record<string, ParamValue> | null | undefined): string {
  if (!params) return "—";
  return Object.entries(params)
    .map(([k, v]) => `${k}=${String(v)}`)
    .join(", ");
}

/** Drawdown (negative fractions) of an equity curve. */
export function drawdownOf(points: Point[]): Point[] {
  let peak = -Infinity;
  return points.map(([t, v]) => {
    if (v === null) return [t, null];
    peak = Math.max(peak, v);
    return [t, peak > 0 ? v / peak - 1 : 0];
  });
}
