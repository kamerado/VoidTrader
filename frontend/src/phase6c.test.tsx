import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Run } from "./backtest";
import { ConsistencyPanel } from "./components/ConsistencyPanel";
import {
  bp,
  checkPeriod,
  DEFAULT_GUARDRAILS,
  sideFills,
  type CheckReport,
  type CheckRow,
  type LiveBot,
} from "./livebots";
import { ConsistencyPage } from "./pages/ConsistencyPage";
import { ToastProvider } from "./toast";

vi.mock("lightweight-charts", async () => (await import("./test-utils")).chartLibraryMock());

const BOT: LiveBot = {
  id: "b1",
  name: "SMA live",
  strategy_id: "s1",
  class_name: "SmaCross",
  params: {},
  account_id: "a1",
  account_name: "Bot: SMA live",
  guardrails: { ...DEFAULT_GUARDRAILS },
  warmup_bars: 200,
  extended_hours: false,
  desired: "running",
  status: "running",
  stale: false,
  stop_reason: null,
  error_line: null,
  symbols: ["BTC-USD"],
  subscriptions: [["BTC-USD", "1m"]],
  started_at: "2026-12-01T10:00:00Z",
  stopped_at: null,
  heartbeat_at: "2026-12-01T12:00:00Z",
  created_at: "2026-12-01T09:00:00Z",
  equity: "100000",
  pnl: "0",
  capital: "100000",
};

function run(over: Partial<Run> = {}): Run {
  return {
    id: "c1",
    kind: "replay",
    bot_id: "b1",
    spec: null,
    strategy_id: null,
    strategy_name: "Check: SMA live",
    class_name: "SmaCross",
    params: {},
    settings: {
      start: "2026-12-01T10:00:00Z",
      end: "2026-12-01T12:00:00Z",
      cash: "100000",
      margin: false,
      spread_bps: 2,
      fill_model: "full",
      extended_hours: false,
      benchmark: "",
    },
    status: "done",
    progress: 1,
    message: null,
    error: null,
    error_line: null,
    summary: {
      verdict: "close",
      match_rate: 0.75,
      live_orders: 3,
      backtest_orders: 4,
      total_return: 0.01,
      cagr: null,
      sharpe: null,
      sortino: null,
      max_drawdown: null,
      trades: 2,
      win_rate: null,
      profit_factor: null,
      end_value: 100100,
      benchmark_return: null,
      fees: 3,
      time_in_market: 0.5,
      bars: 120,
    },
    created_at: "2026-12-01T12:05:00Z",
    started_at: "2026-12-01T12:05:00Z",
    finished_at: "2026-12-01T12:05:03Z",
    ...over,
  };
}

const side = (ts: string, price: number, qty = 0.5) => ({
  ts,
  qty,
  price,
  commission: 0.3,
  fills: 1,
});

const ROWS: CheckRow[] = [
  {
    status: "matched",
    symbol: "BTC-USD",
    side: "buy",
    tag: "entry",
    live: side("2026-12-01T10:30:04Z", 100.03),
    backtest: side("2026-12-01T10:30:00Z", 100),
    time_diff_s: 4,
    price_diff_bps: 3,
    qty_diff_pct: 0,
    ok: true,
  },
  {
    status: "matched",
    symbol: "BTC-USD",
    side: "sell",
    tag: "exit",
    live: side("2026-12-01T11:00:04Z", 99),
    backtest: side("2026-12-01T11:00:00Z", 101),
    time_diff_s: 4,
    price_diff_bps: 198,
    qty_diff_pct: 0,
    ok: false,
  },
  {
    status: "backtest_only",
    symbol: "BTC-USD",
    side: "buy",
    tag: "entry",
    live: null,
    backtest: side("2026-12-01T11:30:00Z", 100),
    time_diff_s: null,
    price_diff_bps: null,
    qty_diff_pct: null,
    ok: false,
  },
  {
    status: "bot_off",
    symbol: "BTC-USD",
    side: "sell",
    tag: "exit",
    live: null,
    backtest: side("2026-12-01T11:45:00Z", 100),
    time_diff_s: null,
    price_diff_bps: null,
    qty_diff_pct: null,
    ok: true,
  },
];

function checkReport(): CheckReport {
  return {
    version: 1,
    strategy: "SmaCross",
    params: {},
    symbols: ["BTC-USD"],
    subscriptions: [{ symbol: "BTC-USD", timeframe: "1m" }],
    settings: {},
    metrics: {},
    monthly_returns: {},
    yearly_returns: {},
    equity: [
      ["2026-12-01T10:01:00Z", 100000],
      ["2026-12-01T12:00:00Z", 100100],
    ],
    drawdown: [],
    benchmark_equity: [],
    daily_equity: [],
    trades: [],
    fills: [],
    final_positions: [],
    plots: {},
    prices: { "BTC-USD": [["2026-12-01T10:00:00Z", 100, 101, 99, 100]] },
    logs: [],
    warnings: [],
    run: { bars: 120, ticks: 480, seconds: 1 },
    consistency: {
      verdict: "close",
      reasons: [
        "1 order filled in the backtest but not live.",
        "On average live fills were 100.5 bp worse",
      ],
      summary: {
        live_orders: 2,
        backtest_orders: 4,
        matched: 2,
        live_only: 0,
        backtest_only: 1,
        bot_off: 1,
        qty_mismatches: 0,
        outside_tolerance: 1,
        match_rate: 0.6667,
        price_diff_bps: { mean: 100.5, median: 100.5, worst: 198, best: 3 },
        live_pnl: -12.5,
        backtest_pnl: 20,
        backtest_pnl_bot_on: 18,
        live_fees: 0.6,
        backtest_fees: 1.2,
        suggested_spread_bps: null,
      },
      rows: ROWS,
      tolerance_bps: 25,
      window_s: 180,
      marks: { "BTC-USD": 100 },
      bot_id: "b1",
      notes: ["The bot wasn't running for 20 min of this period (1 gap)"],
      gaps: [["2026-12-01T11:40:00Z", "2026-12-01T12:00:00Z"]],
      live_equity: [
        ["2026-12-01T10:00:00Z", 100000],
        ["2026-12-01T12:00:00Z", 99990],
      ],
      initial_positions: [["BTC-USD", "0.5", "50"]],
      warmup_bars: 200,
    },
  };
}

describe("check helpers", () => {
  it("turns period presets into times", () => {
    const now = new Date("2026-12-06T12:00:00Z");
    expect(checkPeriod("run", { start: "", end: "" }, now)).toEqual({});
    expect(checkPeriod("24h", { start: "", end: "" }, now)).toEqual({
      start: "2026-12-05T12:00:00.000Z",
      end: "2026-12-06T12:00:00.000Z",
    });
    expect(checkPeriod("7d", { start: "", end: "" }, now).start).toBe("2026-11-29T12:00:00.000Z");
    const custom = checkPeriod("custom", { start: "2026-12-01T10:00", end: "" }, now);
    expect(custom.start).toBe(new Date("2026-12-01T10:00").toISOString());
    expect(custom.end).toBeUndefined();
  });

  it("formats basis points and splits rows into fills", () => {
    expect(bp(3.04)).toBe("+3.0 bp");
    expect(bp(-1.25, 2)).toBe("-1.25 bp");
    expect(bp(null)).toBe("—");
    expect(sideFills(ROWS, "live").map((f) => f.price)).toEqual([100.03, 99]);
    expect(sideFills(ROWS, "backtest")).toHaveLength(4);
  });
});

type Handler = (body: unknown) => unknown;
let routes: Record<string, Handler> = {};
const calls: { method: string; path: string; body: unknown }[] = [];

function on(method: string, path: string, handler: Handler | object) {
  routes[`${method} ${path}`] =
    typeof handler === "function" ? (handler as Handler) : () => handler;
}

beforeEach(() => {
  routes = {};
  calls.length = 0;
  vi.spyOn(globalThis, "fetch").mockImplementation((input, init) => {
    const url = new URL(String(input));
    const method = init?.method ?? "GET";
    const path = url.pathname.replace("/api/v1", "");
    const body: unknown = init?.body ? JSON.parse(String(init.body)) : undefined;
    calls.push({ method, path, body });
    const h = routes[`${method} ${path}`];
    if (!h) return Promise.resolve(new Response('{"detail":"not found"}', { status: 404 }));
    const out = h(body);
    if (out instanceof Response) return Promise.resolve(out);
    return Promise.resolve(new Response(JSON.stringify(out)));
  });
});

afterEach(() => vi.restoreAllMocks());

function renderAt(path: string, bot: LiveBot = BOT) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <ToastProvider>
        <MemoryRouter initialEntries={[path]}>
          <Routes>
            <Route path="/live/:botId" element={<ConsistencyPanel bot={bot} />} />
            <Route path="/live/:botId/checks/:runId" element={<ConsistencyPage />} />
          </Routes>
        </MemoryRouter>
      </ToastProvider>
    </QueryClientProvider>,
  );
}

describe("consistency panel", () => {
  it("starts a check for the chosen period and opens it", async () => {
    on("GET", "/bots/b1/checks", [
      run(),
      run({ id: "c0", status: "running", progress: 0.4, summary: null }),
    ]);
    on("POST", "/bots/b1/checks", run({ id: "c2", status: "queued", summary: null }));
    on("GET", "/backtests/c2", run({ id: "c2", status: "queued", summary: null }));
    renderAt("/live/b1");

    const table = await screen.findByRole("table");
    expect(within(table).getByText("Mostly consistent")).toBeTruthy();
    expect(within(table).getByText("40%")).toBeTruthy();
    expect(within(table).getByText("3 / 4")).toBeTruthy();

    await userEvent.click(screen.getByRole("button", { name: "Last 7 days" }));
    const spread = screen.getByLabelText("Spread (bp)");
    await userEvent.clear(spread);
    await userEvent.type(spread, "5");
    await userEvent.click(screen.getByRole("button", { name: "Run check" }));
    await waitFor(() => expect(calls.some((c) => c.method === "POST")).toBe(true));
    const body = calls.find((c) => c.method === "POST")!.body as Record<string, unknown>;
    expect(body.spread_bps).toBe(5);
    expect(body.tolerance_bps).toBe(25);
    const days = (Date.parse(body.end as string) - Date.parse(body.start as string)) / 86_400_000;
    expect(Math.round(days)).toBe(7);
    expect(await screen.findByText(/Waiting for a free slot/)).toBeTruthy(); // the check page
  });

  it("needs a complete custom period, and a bot that has run", async () => {
    on("GET", "/bots/b1/checks", []);
    const { unmount } = renderAt("/live/b1");
    await userEvent.click(await screen.findByRole("button", { name: "Custom" }));
    expect((screen.getByRole("button", { name: "Run check" }) as HTMLButtonElement).disabled).toBe(
      true,
    );
    unmount();
    renderAt("/live/b1", { ...BOT, started_at: null });
    expect(await screen.findByText(/Start the bot first/)).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Run check" })).toBeNull();
  });
});

describe("check page", () => {
  it("shows the verdict, the numbers and the orders side by side", async () => {
    on("GET", "/backtests/c1", run());
    on("GET", "/backtests/c1/report", checkReport());
    renderAt("/live/b1/checks/c1");

    expect(await screen.findByRole("heading", { name: "Mostly consistent" })).toBeTruthy();
    expect(screen.getByText("1 order filled in the backtest but not live.")).toBeTruthy();
    expect(screen.getByText(/wasn't running for 20 min/)).toBeTruthy();
    expect(screen.getByText("+100.5 bp")).toBeTruthy();
    expect(screen.getByText(/starting with 0.5 BTC-USD/)).toBeTruthy();
    expect(screen.getByRole("link", { name: "Full replay report" }).getAttribute("href")).toBe(
      "/bots/runs/c1",
    );

    const table = screen.getAllByRole("table").at(-1)!;
    expect(within(table).getAllByRole("row")).toHaveLength(5);
    expect(within(table).getByText("backtest only")).toBeTruthy();
    expect(within(table).getByText("bot was off")).toBeTruthy();
    expect(within(table).getByText("+198.0 bp")).toBeTruthy();
    await userEvent.click(screen.getByLabelText("Differences only"));
    expect(within(table).getAllByRole("row")).toHaveLength(3); // the bad fill + backtest only
  });

  it("shows progress and failures", async () => {
    on(
      "GET",
      "/backtests/c1",
      run({ status: "failed", error: "ZeroDivisionError", error_line: 7, summary: null }),
    );
    renderAt("/live/b1/checks/c1");
    expect(await screen.findByText("The replay failed on line 7.")).toBeTruthy();
    expect(screen.getByText("ZeroDivisionError")).toBeTruthy();
  });
});
