import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  comboCount,
  drawdownOf,
  listValues,
  rangeValues,
  rankTrials,
  runLabel,
  type ClassInfo,
  type Fold,
  type OptimizationReport,
  type Run,
  type StrategyDetail,
  type Trial,
} from "./backtest";
import {
  buildSpace,
  defaultVary,
  optFromSpec,
  planOptimization,
  varyFromSpec,
} from "./components/OptimizeFields";
import { BacktestReportPage } from "./pages/BacktestReportPage";
import { BotsPage } from "./pages/BotsPage";
import { formatScore } from "./pages/OptimizationReport";
import { ToastProvider } from "./toast";

vi.mock("lightweight-charts", async () => (await import("./test-utils")).chartLibraryMock());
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
    { name: "fast", type: "int", default: 10, help: null },
    { name: "slow", type: "int", default: 50, help: null },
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

const SETTINGS = {
  start: "2024-01-01",
  end: "2026-01-01",
  cash: "100000.0",
  margin: false,
  spread_bps: 2,
  fill_model: "full" as const,
  extended_hours: false,
  benchmark: "auto",
};

const SPEC = {
  space: { fast: [5, 10], slow: [40, 60] },
  method: "grid" as const,
  samples: 50,
  objective: "sharpe",
  min_trades: 5,
  seed: 0,
  walk_forward: { folds: 2, ratio: 3, anchored: false },
};

function optRun(over: Partial<Run> = {}): Run {
  return {
    id: "o1",
    kind: "optimize",
    spec: SPEC,
    strategy_id: "s1",
    strategy_name: "My SMA",
    class_name: "SmaCross",
    params: { symbol: "MSFT" },
    settings: SETTINGS,
    status: "done",
    progress: 1,
    message: null,
    error: null,
    error_line: null,
    summary: {
      kind: "optimize",
      objective: "sharpe",
      backtests: 10,
      walk_forward: true,
      efficiency: 0.6,
      best_params: { fast: 10, slow: 60 },
      total_return: 0.08,
      cagr: 0.04,
      sharpe: 0.9,
      sortino: null,
      max_drawdown: -0.05,
      trades: 30,
      win_rate: 0.55,
      profit_factor: null,
      end_value: 108000,
      benchmark_return: null,
      fees: 0,
      time_in_market: 0,
      bars: 0,
    },
    created_at: "2026-11-03T10:00:00Z",
    started_at: "2026-11-03T10:00:00Z",
    finished_at: "2026-11-03T10:02:00Z",
    ...over,
  };
}

function trial(fast: number, slow: number, score: number | null, ret = 0.1): Trial {
  return {
    params: { fast, slow },
    metrics: { total_return: ret, sharpe: score, trades: score === null ? 1 : 12 },
    score,
    error: null,
  };
}

function fold(i: number, best: [number, number], isScore: number, oosScore: number): Fold {
  return {
    is_start: `202${4 + i}-01-01T00:00:00+00:00`,
    is_end: `202${4 + i}-09-01T00:00:00+00:00`,
    oos_start: `202${4 + i}-09-01T00:00:00+00:00`,
    oos_end: `202${5 + i}-01-01T00:00:00+00:00`,
    trials: [
      trial(5, 40, 0.4),
      trial(5, 60, 0.7),
      trial(10, 40, null),
      trial(best[0], best[1], isScore, 0.2),
    ],
    best_params: { fast: best[0], slow: best[1] },
    is_score: isScore,
    is_metrics: { total_return: 0.2, trades: 12, cagr: 0.25 },
    oos_score: oosScore,
    oos_metrics: { total_return: 0.03, trades: 5, cagr: 0.1 },
    note: null,
  };
}

function optReport(over: Partial<OptimizationReport> = {}): OptimizationReport {
  return {
    version: 1,
    kind: "optimize",
    objective: "sharpe",
    objective_label: "Sharpe ratio",
    spec: SPEC,
    varied: ["fast", "slow"],
    base_params: { symbol: "MSFT" },
    settings: SETTINGS,
    folds: [fold(0, [10, 60], 1.8, 0.9), fold(1, [10, 60], 1.5, -0.2)],
    oos: {
      metrics: { total_return: 0.08, cagr: 0.04, sharpe: 0.9, max_drawdown: -0.05, trades: 10 },
      score: 0.9,
      efficiency: 0.4,
      equity: [
        ["2024-09-02T20:00:00Z", 100000],
        ["2025-12-31T21:00:00Z", 108000],
      ],
      benchmark_equity: [],
      benchmark: "SPY",
    },
    warnings: ["2 result(s) made fewer than 5 trades and are not ranked."],
    run: { backtests: 10, failed: 0, seconds: 42, workers: 4 },
    ...over,
  };
}

// ------------------------------------------------------------------ fake API

type Handler = (body: unknown) => unknown;
let routes: Record<string, Handler> = {};
const calls: { method: string; path: string; body: unknown }[] = [];

function api(method: string, path: string, body: unknown) {
  routes[`${method} ${path}`] = () => body;
}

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
    const out = h(body);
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
            <Route path="/bots/runs/:runId" element={<BacktestReportPage />} />
            <Route path="/bots/:strategyId" element={<BotsPage />} />
          </Routes>
        </MemoryRouter>
      </ToastProvider>
    </QueryClientProvider>,
  );
}

function workspace(runs: Run[] = []) {
  api("GET", "/strategies", [STRATEGY]);
  api("GET", "/strategy-templates", []);
  api("GET", "/strategies/s1", STRATEGY);
  api("GET", "/backtests", runs);
}

// ------------------------------------------------------------------ helpers

describe("optimisation helpers", () => {
  it("expands ranges without float drift", () => {
    expect(rangeValues("int", "10", "30", "5")).toEqual([10, 15, 20, 25, 30]);
    expect(rangeValues("float", "0.1", "0.5", "0.1")).toEqual([0.1, 0.2, 0.3, 0.4, 0.5]);
    expect(rangeValues("int", "10", "29", "5")).toEqual([10, 15, 20, 25]);
    expect(rangeValues("int", "7", "7", "0")).toEqual([7]);
    expect(rangeValues("int", "1", "2", "0.5")).toBeNull();
    expect(rangeValues("int", "30", "10", "5")).toBeNull();
    expect(rangeValues("int", "1", "1000", "1")).toBeNull(); // more than 200 values
    expect(rangeValues("float", "", "1", "0.1")).toBeNull();
  });

  it("splits lists, counts combinations and ranks trials", () => {
    expect(listValues(" AAPL, MSFT,,AAPL ")).toEqual(["AAPL", "MSFT"]);
    expect(comboCount({ a: [1, 2, 3], b: [true, false] })).toBe(6);
    expect(comboCount({})).toBe(0);
    const ranked = rankTrials([trial(1, 1, null), trial(2, 2, 0.5), trial(3, 3, 1.2)]);
    expect(ranked.map((t) => t.params.fast)).toEqual([3, 2, 1]);
  });

  it("computes drawdowns and describes optimisation runs", () => {
    expect(
      drawdownOf([
        ["a", 100],
        ["b", 120],
        ["c", 90],
      ]).map((p) => p[1]),
    ).toEqual([0, 0, -0.25]);
    expect(runLabel(optRun())).toBe(
      "2024-01-01 → 2026-01-01 · symbol=MSFT · vary fast, slow (4 sets, walk-forward ×2)",
    );
  });

  it("plans the search and explains what blocks it", () => {
    const opt = optFromSpec(null);
    expect(opt.wf).toBe(true);
    const ok = planOptimization({ fast: [5, 10, 15], slow: [40, 60] }, [], opt, 365);
    expect(ok).toMatchObject({ sets: 6, backtests: 6 * 4 + 4, problem: null });
    expect(planOptimization({}, [], opt, 365).problem).toMatch(/Tick at least one/);
    expect(planOptimization({ fast: [1] }, ["slow"], opt, 365).problem).toMatch(/slow/);
    const huge = {
      a: Array.from({ length: 30 }, (_, i) => i),
      b: Array.from({ length: 30 }, (_, i) => i),
    };
    expect(planOptimization(huge, [], opt, 365).problem).toMatch(/900 parameter sets/);
    expect(planOptimization(huge, [], { ...opt, method: "random" }, 365).sets).toBe(50);
    expect(planOptimization({ fast: [1, 2] }, [], opt, 30).problem).toMatch(/too short/);
    expect(planOptimization({ fast: [1, 2] }, [], { ...opt, wf: false }, 30)).toMatchObject({
      backtests: 2,
      walkForward: null,
      problem: null,
    });
  });

  it("suggests a range around the current value and restores an earlier one", () => {
    const [sym, fast, , short] = SMA.params;
    expect(defaultVary(fast!, 20)).toMatchObject({ from: "10", to: "40", step: "5" });
    expect(defaultVary(sym!, "AAPL").list).toBe("AAPL");
    const vary = varyFromSpec({ ...SPEC, space: { fast: [5, 10, 15], symbol: ["A", "B"] } });
    expect(vary.fast).toMatchObject({ on: true, from: "5", to: "15", step: "5" });
    expect(vary.symbol!.list).toBe("A, B");
    const { space, bad } = buildSpace(SMA.params, { ...vary, short: defaultVary(short!, false) });
    expect(space).toEqual({ symbol: ["A", "B"], fast: [5, 10, 15], short: [true, false] });
    expect(bad).toEqual([]);
  });

  it("formats objective values like their metric", () => {
    expect(formatScore("sharpe", 1.234)).toBe("1.23");
    expect(formatScore("total_return", 0.1)).toBe("+10.00%");
    expect(formatScore("expectancy", 12.5)).toBe("$12.50");
    expect(formatScore("sharpe", null)).toBe("—");
  });
});

// ------------------------------------------------------------------ the form

describe("Optimise form", () => {
  it("varies parameters and starts a walk-forward optimisation", async () => {
    const user = userEvent.setup();
    workspace();
    on("POST", "/optimizations", (b) => optRun({ ...(b as object), status: "queued" }));
    renderAt("/bots/s1");

    await user.click(await screen.findByRole("button", { name: "Optimise" }));
    await user.click(screen.getByRole("checkbox", { name: "Vary fast" }));
    for (const [k, v] of [
      ["from", "5"],
      ["to", "20"],
      ["step", "5"],
    ]) {
      const box = screen.getByRole("textbox", { name: `fast ${k}` });
      await user.clear(box);
      await user.type(box, v!);
    }
    expect(screen.getByText(/4 values: 5, 10, 15, 20/)).toBeInTheDocument();
    await user.click(screen.getByRole("checkbox", { name: "Vary short" }));
    const slow = screen.getByRole("textbox", { name: "slow" });
    await user.clear(slow);
    await user.type(slow, "60");
    await user.selectOptions(screen.getByRole("combobox", { name: /Rank by/ }), "total_return");

    // 4 x 2 sets, 4 windows (the default) plus 4 out-of-sample tests.
    const go = screen.getByRole("button", { name: "Optimise (36 backtests)" });
    await user.click(go);

    await waitFor(() => expect(calls.some((c) => c.path === "/optimizations")).toBe(true));
    const body = calls.find((c) => c.path === "/optimizations")!.body as Record<string, unknown>;
    expect(body).toMatchObject({
      strategy_id: "s1",
      class_name: "SmaCross",
      params: { slow: 60 },
      space: { fast: [5, 10, 15, 20], short: [true, false] },
      method: "grid",
      objective: "total_return",
      min_trades: 5,
      walk_forward: { folds: 4, ratio: 3, anchored: false },
    });
  });

  it("blocks searches that are too big", async () => {
    const user = userEvent.setup();
    workspace();
    renderAt("/bots/s1");
    await user.click(await screen.findByRole("button", { name: "Optimise" }));
    expect(screen.getByText("Tick at least one parameter to vary.")).toBeInTheDocument();
    await user.click(screen.getByRole("checkbox", { name: "Vary fast" }));
    const step = screen.getByRole("textbox", { name: "fast step" });
    await user.clear(step);
    await user.type(step, "0.5");
    expect(screen.getByText("Check the values of fast.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /^Optimise \(/ })).toBeDisabled();
  });

  it("starts from the last optimisation and tags it in the list", async () => {
    workspace([optRun()]);
    renderAt("/bots/s1");
    expect(await screen.findByRole("textbox", { name: "slow from" })).toHaveValue("40");
    expect(screen.getByRole("textbox", { name: "slow step" })).toHaveValue("20");
    expect(screen.getByRole("checkbox", { name: "Vary fast" })).toBeChecked();
    expect(screen.getByRole("textbox", { name: "Windows" })).toHaveValue("2");
    const row = screen.getByText("walk-fwd").closest("tr")!;
    expect(within(row).getByRole("checkbox", { name: "Select for comparison" })).toBeDisabled();
    expect(within(row).getByText("+8.00%")).toBeInTheDocument();
  });
});

// ------------------------------------------------------------------ the report

describe("Optimisation report", () => {
  it("shows in-sample vs out-of-sample results and every parameter set", async () => {
    api("GET", "/backtests/o1", optRun());
    api("GET", "/backtests/o1/report", optReport());
    renderAt("/bots/runs/o1");

    expect((await screen.findAllByText("fast=10, slow=60"))[0]).toHaveClass("params-line");
    expect(screen.getByText("Out-of-sample return")).toBeInTheDocument();
    expect(screen.getByText("40%")).toBeInTheDocument(); // walk-forward efficiency
    expect(screen.getByText(/much weaker than in-sample/)).toBeInTheDocument();
    expect(screen.getByText(/fewer than 5 trades/)).toBeInTheDocument();

    const wf = screen.getByRole("columnheader", { name: "Tested on" }).closest("table")!;
    const rows = within(wf).getAllByRole("row").slice(1);
    expect(rows).toHaveLength(2);
    expect(within(rows[0]!).getByText("1.80")).toBeInTheDocument();
    expect(within(rows[1]!).getByText("-0.20")).toBeInTheDocument();

    // The latest window's trials, best first; the unranked one last.
    const trials = screen.getByRole("columnheader", { name: "Profit f." }).closest("table")!;
    const trialRows = within(trials).getAllByRole("row").slice(1);
    expect(within(trialRows[0]!).getAllByText("1.50")).toHaveLength(2); // score = Sharpe
    expect(trialRows[0]).toHaveClass("best-row");
    expect(within(trialRows[3]!).getAllByText("—").length).toBeGreaterThan(0);
    // Heatmap: fast across, slow down.
    expect(screen.getByText("slow ↓ / fast →")).toBeInTheDocument();
  });

  it("backtests the winning parameters with one click", async () => {
    const user = userEvent.setup();
    api("GET", "/backtests/o1", optRun());
    api("GET", "/backtests/o1/report", optReport());
    on("POST", "/backtests", () => ({ ...optRun(), id: "b2", kind: "backtest", spec: null }));
    api("GET", "/backtests/b2", {
      ...optRun(),
      id: "b2",
      kind: "backtest",
      spec: null,
      status: "queued",
    });
    renderAt("/bots/runs/o1");
    await user.click(await screen.findByRole("button", { name: "Backtest these parameters" }));
    await waitFor(() => expect(calls.some((c) => c.method === "POST")).toBe(true));
    const body = calls.find((c) => c.method === "POST")!.body as Record<string, unknown>;
    expect(body).toMatchObject({
      strategy_id: "s1",
      params: { symbol: "MSFT", fast: 10, slow: 60 },
      start: "2024-01-01",
      end: "2026-01-01",
    });
    await waitFor(() => expect(calls.some((c) => c.path === "/backtests/b2")).toBe(true));
  });

  it("warns that a plain optimisation is in-sample", async () => {
    const plain = optReport({
      spec: { ...SPEC, walk_forward: null },
      oos: null,
      folds: [{ ...fold(0, [10, 60], 1.8, 0), oos_start: null, oos_end: null, oos_score: null }],
      warnings: ["These results are in-sample: the best of 4 parameter sets…"],
    });
    api("GET", "/backtests/o1", optRun({ spec: { ...SPEC, walk_forward: null } }));
    api("GET", "/backtests/o1/report", plain);
    renderAt("/bots/runs/o1");
    expect(await screen.findByText("Best parameters (in-sample)")).toBeInTheDocument();
    expect(screen.getByText(/These results are in-sample/)).toBeInTheDocument();
    expect(screen.queryByText("In-sample vs out-of-sample")).not.toBeInTheDocument();
  });
});
