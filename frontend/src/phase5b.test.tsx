import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  changedParams,
  duration,
  heat,
  monthlyGrid,
  parseParam,
  presetPeriod,
  runLabel,
  type ClassInfo,
  type Report,
  type Run,
  type StrategyDetail,
  type Template,
} from "./backtest";
import { candleIndex, fillMarkers, toTime } from "./components/BacktestCharts";
import { BacktestComparePage } from "./pages/BacktestComparePage";
import { BacktestReportPage, formatMetric } from "./pages/BacktestReportPage";
import { BotsPage } from "./pages/BotsPage";
import { ToastProvider } from "./toast";

vi.mock("lightweight-charts", async () => (await import("./test-utils")).chartLibraryMock());
// Monaco needs a real browser; a textarea stands in for it.
vi.mock("./components/CodeEditor", () => ({
  default: ({ value, onChange }: { value: string; onChange: (v: string) => void }) => (
    <textarea aria-label="Code" value={value} onChange={(e) => onChange(e.target.value)} />
  ),
}));

// ------------------------------------------------------------------ fixtures

const SMA: ClassInfo = {
  name: "SmaCross",
  doc: null,
  line: 5,
  params: [
    { name: "symbol", type: "str", default: "AAPL", help: null },
    { name: "fast", type: "int", default: 10, help: "fast average length" },
    { name: "risk", type: "float", default: 0.5, help: null },
    { name: "short", type: "bool", default: false, help: null },
  ],
};

const STRATEGY: StrategyDetail = {
  id: "s1",
  name: "My SMA",
  code: "class SmaCross(Strategy): ...",
  created_at: "2026-11-01T10:00:00Z",
  updated_at: "2026-11-02T10:00:00Z",
  info: { classes: [SMA], error: null },
};

const TEMPLATES: Template[] = [
  { id: "blank", name: "MyStrategy", description: "A minimal starting point", code: "blank" },
  { id: "sma_cross", name: "SmaCross", description: "Moving-average crossover", code: "sma" },
];

const SETTINGS = {
  start: "2025-01-01",
  end: "2026-01-01",
  cash: "100000.0",
  margin: false,
  spread_bps: 2,
  fill_model: "full" as const,
  extended_hours: false,
  benchmark: "auto",
};

const SUMMARY = {
  total_return: 0.12,
  cagr: 0.12,
  sharpe: 1.3,
  sortino: 1.8,
  max_drawdown: -0.08,
  trades: 14,
  win_rate: 0.5,
  profit_factor: 1.6,
  end_value: 112000,
  benchmark_return: 0.2,
  fees: 12,
  time_in_market: 0.4,
  bars: 1000,
};

function run(over: Partial<Run> = {}): Run {
  return {
    id: "r1",
    kind: "backtest",
    spec: null,
    strategy_id: "s1",
    strategy_name: "My SMA",
    class_name: "SmaCross",
    params: {},
    settings: SETTINGS,
    status: "done",
    progress: 1,
    message: null,
    error: null,
    error_line: null,
    summary: SUMMARY,
    created_at: "2026-11-03T10:00:00Z",
    started_at: "2026-11-03T10:00:00Z",
    finished_at: "2026-11-03T10:00:20Z",
    ...over,
  };
}

function report(over: Partial<Report> = {}): Report {
  return {
    version: 1,
    strategy: "SmaCross",
    params: {},
    symbols: ["AAPL"],
    subscriptions: [{ symbol: "AAPL", timeframe: "1h" }],
    settings: { ...SETTINGS, benchmark: "SPY" },
    metrics: {
      total_return: 0.12,
      cagr: 0.12,
      sharpe: 1.3,
      max_drawdown: -0.08,
      trades: 1,
      win_rate: 1,
      profit_factor: null,
      end_value: 112000,
      benchmark_return: 0.2,
      volatility: 0.15,
      fees: 12,
    },
    monthly_returns: { "2025-01": 0.02, "2025-02": -0.01 },
    yearly_returns: { "2025": 0.01 },
    equity: [
      ["2025-01-02T15:00:00Z", 100000],
      ["2025-02-28T21:00:00Z", 101000],
    ],
    drawdown: [
      ["2025-01-02T15:00:00Z", 0],
      ["2025-02-28T21:00:00Z", -0.01],
    ],
    benchmark_equity: [],
    daily_equity: [],
    trades: [
      {
        symbol: "AAPL",
        direction: "long",
        entry_ts: "2025-01-02T15:00:00Z",
        entry_price: 100,
        qty: 10,
        exit_ts: "2025-01-03T15:00:00Z",
        exit_price: 110,
        pnl: 99,
        commission: 1,
        fills: 2,
        tags: [],
        return_pct: 9.9,
      },
    ],
    fills: [],
    final_positions: [],
    plots: {},
    prices: { AAPL: [["2025-01-02T14:30:00Z", 100, 101, 99, 100.5]] },
    logs: [["2025-01-02T15:00:00Z", "INFO", "bought AAPL"]],
    warnings: ["No data for MSFT"],
    run: { bars: 1000, ticks: 4000, seconds: 1.5 },
    ...over,
  };
}

// ------------------------------------------------------------------ fake API

type Handler = (body: unknown, url: URL) => unknown;
let routes: Record<string, Handler> = {};
const calls: { method: string; path: string; body: unknown }[] = [];

/** Answer a request with a fixed body. */
function api(method: string, path: string, body: unknown) {
  routes[`${method} ${path}`] = () => body;
}

/** Answer a request with a function of its body. */
function on(method: string, path: string, handler: Handler) {
  routes[`${method} ${path}`] = handler;
}

beforeEach(() => {
  routes = {};
  calls.length = 0;
  vi.spyOn(window, "confirm").mockReturnValue(true);
  vi.spyOn(globalThis, "fetch").mockImplementation((input, init) => {
    const url = new URL(String(input));
    const method = init?.method ?? "GET";
    const path = url.pathname.replace("/api/v1", "");
    const body = init?.body ? JSON.parse(String(init.body)) : undefined;
    calls.push({ method, path, body });
    const h = routes[`${method} ${path}`];
    if (!h) return Promise.resolve(new Response('{"detail":"not found"}', { status: 404 }));
    const out = h(body, url);
    return Promise.resolve(
      out === undefined ? new Response(null, { status: 204 }) : new Response(JSON.stringify(out)),
    );
  });
});

afterEach(() => vi.restoreAllMocks());

function renderAt(path: string) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <ToastProvider>
        <MemoryRouter initialEntries={[path]}>
          <Routes>
            <Route path="/bots" element={<BotsPage />} />
            <Route path="/bots/compare" element={<BacktestComparePage />} />
            <Route path="/bots/runs/:runId" element={<BacktestReportPage />} />
            <Route path="/bots/:strategyId" element={<BotsPage />} />
          </Routes>
        </MemoryRouter>
      </ToastProvider>
    </QueryClientProvider>,
  );
}

// ------------------------------------------------------------------ helpers

describe("backtest helpers", () => {
  it("parses parameters by type", () => {
    const [sym, fast, risk, short] = SMA.params as [
      (typeof SMA.params)[0],
      (typeof SMA.params)[0],
      (typeof SMA.params)[0],
      (typeof SMA.params)[0],
    ];
    expect(parseParam(fast, " 12 ")).toBe(12);
    expect(parseParam(fast, "1.5")).toBeNull();
    expect(parseParam(fast, "")).toBeNull();
    expect(parseParam(risk, "0.25")).toBe(0.25);
    expect(parseParam(risk, "abc")).toBeNull();
    expect(parseParam(sym, " MSFT ")).toBe("MSFT");
    expect(parseParam(short, true)).toBe(true);
  });

  it("sends only parameters that differ from the defaults", () => {
    expect(changedParams(SMA, { symbol: "AAPL", fast: 20, risk: 0.5, short: true })).toEqual({
      fast: 20,
      short: true,
    });
  });

  it("builds period presets ending today", () => {
    const today = new Date(2026, 11, 5, 23, 30); // local time: late evening still counts as that day;
    expect(presetPeriod("1y", today)).toEqual(["2025-12-05", "2026-12-05"]);
    expect(presetPeriod("3m", today)).toEqual(["2026-09-05", "2026-12-05"]);
  });

  it("lays out the monthly heatmap by year", () => {
    const rows = monthlyGrid(
      { "2025-11": 0.01, "2026-01": -0.02 },
      { "2025": 0.01, "2026": -0.02 },
    );
    expect(rows.map((r) => r.year)).toEqual(["2025", "2026"]);
    expect(rows[0]!.months[10]).toBe(0.01);
    expect(rows[0]!.months[0]).toBeNull();
    expect(rows[1]!.total).toBe(-0.02);
    expect(heat(null)).toBeUndefined();
    expect(heat(0.2)).toBe("rgba(38,166,154,0.67)");
    expect(heat(-0.05)).toContain("239,83,80");
  });

  it("describes a run's setup", () => {
    expect(runLabel(run({ params: { fast: 20 } }))).toBe("2025-01-01 → 2026-01-01 · fast=20");
  });

  it("formats metrics", () => {
    expect(formatMetric(0.1234, "pct")).toBe("+12.34%");
    expect(formatMetric(-1234.5, "usd")).toBe("-$1,234.50");
    expect(formatMetric(null, "num")).toBe("—");
    expect(formatMetric(72, "hours")).toBe("3.0 d");
    expect(formatMetric(0.3333, "share")).toBe("33.3%");
    expect(duration("2026-01-01T00:00:00Z", "2026-01-01T00:00:12Z")).toBe("12s");
    expect(duration("2026-01-01T00:00:00Z", "2026-01-01T00:05:00Z")).toBe("5m");
  });

  it("puts fills on the candle they happened in, one marker per side and candle", () => {
    const candles: Report["prices"][string] = [
      ["2025-01-02T14:00:00Z", 1, 1, 1, 1],
      ["2025-01-02T16:00:00Z", 1, 1, 1, 1],
    ];
    const starts = candles.map((c) => toTime(c[0]));
    expect(candleIndex(starts, toTime("2025-01-02T13:00:00Z"))).toBe(-1);
    expect(candleIndex(starts, toTime("2025-01-02T15:59:00Z"))).toBe(0);
    expect(candleIndex(starts, toTime("2025-01-03T00:00:00Z"))).toBe(1);
    const fill = (ts: string, side: "buy" | "sell") => ({
      ts,
      side,
      symbol: "AAPL",
      qty: 1,
      price: 1,
      commission: 0,
      realized_pnl: null,
      tag: null,
    });
    const markers = fillMarkers(candles, [
      fill("2025-01-02T14:05:00Z", "buy"),
      fill("2025-01-02T15:00:00Z", "buy"),
      fill("2025-01-02T16:30:00Z", "sell"),
    ]);
    expect(markers).toHaveLength(2);
    expect(markers[0]).toMatchObject({ position: "belowBar", text: "B×2" });
    expect(markers[1]).toMatchObject({ position: "aboveBar", text: "S" });
  });
});

// ------------------------------------------------------------------ pages

describe("Bots page", () => {
  it("creates a strategy from a template", async () => {
    const user = userEvent.setup();
    api("GET", "/strategies", []);
    api("GET", "/strategy-templates", TEMPLATES);
    on("POST", "/strategies", (b) => ({ ...STRATEGY, ...(b as object), id: "s2" }));
    api("GET", "/backtests", []);
    renderAt("/bots");
    await user.click(await screen.findByRole("button", { name: /SmaCross/ }));
    expect(await screen.findByLabelText("Strategy name")).toHaveValue("SmaCross");
    expect(calls.find((c) => c.method === "POST")?.body).toEqual({ name: "SmaCross", code: "sma" });
    expect(await screen.findByLabelText("Code")).toHaveValue("sma");
  });

  it("builds the parameter form from the code and runs a backtest", async () => {
    const user = userEvent.setup();
    api("GET", "/strategies", [STRATEGY]);
    api("GET", "/strategy-templates", TEMPLATES);
    api("GET", "/strategies/s1", STRATEGY);
    api("GET", "/backtests", []);
    on("POST", "/backtests", (b) => run({ ...(b as object), status: "queued", summary: null }));
    renderAt("/bots/s1");

    const fast = await screen.findByRole("textbox", { name: /fast/ });
    expect(fast).toHaveValue("10");
    expect(screen.getByText("fast average length")).toBeInTheDocument();
    await user.clear(fast);
    await user.type(fast, "1.5");
    expect(screen.getByText("Check fast.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Run backtest" })).toBeDisabled();
    await user.clear(fast);
    await user.type(fast, "20");
    await user.click(screen.getByRole("checkbox", { name: "short" }));
    await user.click(screen.getByRole("button", { name: "3M" }));
    await user.click(screen.getByRole("button", { name: "Margin" }));
    await user.click(screen.getByRole("button", { name: "Run backtest" }));

    await waitFor(() => expect(calls.some((c) => c.method === "POST")).toBe(true));
    const body = calls.find((c) => c.method === "POST")!.body as Record<string, unknown>;
    const [start, end] = presetPeriod("3m");
    expect(body).toMatchObject({
      strategy_id: "s1",
      class_name: "SmaCross",
      params: { fast: 20, short: true },
      start,
      end,
      cash: 100000,
      margin: true,
      benchmark: "auto",
    });
  });

  it("saves edited code before running it", async () => {
    const user = userEvent.setup();
    api("GET", "/strategies", [STRATEGY]);
    api("GET", "/strategy-templates", TEMPLATES);
    api("GET", "/strategies/s1", STRATEGY);
    api("POST", "/strategies/inspect", STRATEGY.info);
    on("PATCH", "/strategies/s1", (b) => ({ ...STRATEGY, ...(b as object) }));
    api("GET", "/backtests", []);
    on("POST", "/backtests", () => run({ status: "queued" }));
    renderAt("/bots/s1");

    await user.type(await screen.findByLabelText("Code"), "  # tweak");
    expect(screen.getByText("Unsaved changes")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Run backtest" }));
    await waitFor(() =>
      expect(calls.some((c) => c.path === "/backtests" && c.method === "POST")).toBe(true),
    );
    const methods = calls.filter((c) => c.method !== "GET").map((c) => `${c.method} ${c.path}`);
    expect(methods.indexOf("PATCH /strategies/s1")).toBeLessThan(
      methods.indexOf("POST /backtests"),
    );
    expect(await screen.findByText("Saved")).toBeInTheDocument();
  });

  it("shows syntax errors and blocks the run", async () => {
    const broken = {
      ...STRATEGY,
      info: { classes: [], error: { message: "invalid syntax", line: 3, column: 5 } },
    };
    api("GET", "/strategies", [broken]);
    api("GET", "/strategy-templates", TEMPLATES);
    api("GET", "/strategies/s1", broken);
    api("GET", "/backtests", []);
    renderAt("/bots/s1");
    expect(await screen.findByText("Line 3: invalid syntax")).toBeInTheDocument();
    expect(screen.getByText("Fix the error in the code first.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Run backtest" })).toBeDisabled();
  });

  it("lists runs with progress and their last settings", async () => {
    api("GET", "/strategies", [STRATEGY]);
    api("GET", "/strategy-templates", TEMPLATES);
    api("GET", "/strategies/s1", STRATEGY);
    api("GET", "/backtests", [
      run({ id: "r2", status: "running", progress: 0.42, message: "replaying", summary: null }),
      run({ params: { fast: 30 } }),
    ]);
    renderAt("/bots/s1");
    expect(await screen.findByText("42%")).toBeInTheDocument();
    expect(screen.getByText("+12.00%")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Cancel" })).toBeInTheDocument();
    // The form starts from the latest run's settings.
    await waitFor(() => expect(screen.getByLabelText("Start date")).toHaveValue("2025-01-01"));
  });
});

describe("Backtest report", () => {
  it("shows metrics, monthly returns, trades, logs and warnings", async () => {
    api("GET", "/backtests/r1", { ...run(), code: "..." });
    api("GET", "/backtests/r1/report", report());
    renderAt("/bots/runs/r1");
    expect(await screen.findByText("No data for MSFT")).toBeInTheDocument();
    const cards = document.querySelector(".report-cards") as HTMLElement;
    expect(within(cards).getByText("Total return").nextSibling).toHaveTextContent("+12.00%");
    expect(within(cards).getByText("SPY +20.00%")).toBeInTheDocument();
    expect(screen.getByText("Monthly returns")).toBeInTheDocument();
    expect(screen.getByText("2.0")).toBeInTheDocument();
    expect(screen.getByText("-1.0")).toBeInTheDocument();
    expect(screen.getByText("Trades (1)")).toBeInTheDocument();
    expect(screen.getByText("$99.00")).toBeInTheDocument();
    expect(screen.getByText("bought AAPL")).toBeInTheDocument();
  });

  it("explains a failed run and links to the line", async () => {
    api("GET", "/backtests/r1", {
      ...run({
        status: "failed",
        summary: null,
        error: "ZeroDivisionError: division by zero\n  line 12, in on_bar: x = 1 / 0",
        error_line: 12,
      }),
      code: "...",
    });
    renderAt("/bots/runs/r1");
    expect(await screen.findByText("The backtest failed on line 12.")).toBeInTheDocument();
    expect(screen.getByText(/ZeroDivisionError/)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Show it in the editor" })).toHaveAttribute(
      "href",
      "/bots/s1?line=12",
    );
  });
});

describe("Compare page", () => {
  it("puts runs side by side and highlights the better number", async () => {
    api("GET", "/backtests/a", run({ id: "a" }));
    api("GET", "/backtests/b", run({ id: "b", params: { fast: 30 } }));
    api("GET", "/backtests/a/report", report());
    api("GET", "/backtests/b/report", report({ metrics: { ...report().metrics, sharpe: 2.1 } }));
    renderAt("/bots/compare?ids=a,b");
    const row = (await screen.findByText("Sharpe ratio")).closest("tr")!;
    const cells = within(row).getAllByRole("cell");
    expect(cells.map((c) => c.textContent)).toEqual(["1.30", "2.10"]);
    expect(cells[1]).toHaveClass("best");
    expect(cells[0]).not.toHaveClass("best");
  });
});
