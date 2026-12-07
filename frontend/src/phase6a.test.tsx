import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { RunLiveDialog, type LiveSource } from "./components/RunLiveDialog";
import {
  DEFAULT_GUARDRAILS,
  describeGuardrail,
  guardrailText,
  isLive,
  parseGuardrails,
  since,
  statusOf,
  type BotLogLine,
  type LiveBotDetail,
} from "./livebots";
import { LiveBotPage } from "./pages/LiveBotPage";
import { LiveBotsPage } from "./pages/LiveBotsPage";
import { ToastProvider } from "./toast";

vi.mock("lightweight-charts", async () => (await import("./test-utils")).chartLibraryMock());

function bot(over: Partial<LiveBotDetail> = {}): LiveBotDetail {
  return {
    id: "b1",
    name: "SMA live",
    strategy_id: "s1",
    class_name: "SmaCross",
    params: { fast: 10 },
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
    symbols: ["AAPL"],
    subscriptions: [["AAPL", "5m"]],
    started_at: new Date(Date.now() - 3_700_000).toISOString(),
    stopped_at: null,
    heartbeat_at: new Date().toISOString(),
    created_at: "2026-12-01T10:00:00Z",
    equity: "101250.5",
    pnl: "1250.5",
    capital: "100000",
    code: "class SmaCross(Strategy): ...",
    ...over,
  };
}

// ------------------------------------------------------------------ helpers

describe("live bot helpers", () => {
  it("parses guardrail fields (empty = off) and flags bad ones", () => {
    const text = { ...guardrailText(DEFAULT_GUARDRAILS), max_order_value: "5000" };
    expect(parseGuardrails(text).value).toEqual({ ...DEFAULT_GUARDRAILS, max_order_value: 5000 });
    const off = parseGuardrails({ ...text, max_daily_loss_pct: "" });
    expect(off.value.max_daily_loss_pct).toBeNull();
    const bad = parseGuardrails({ ...text, max_orders_per_day: "2.5", max_drawdown_pct: "-1" });
    expect(bad.bad).toEqual(["max_drawdown_pct", "max_orders_per_day"]);
  });

  it("describes status and limits", () => {
    expect(statusOf(bot())).toEqual({ label: "running", tone: "ok" });
    expect(statusOf(bot({ stale: true })).label).toBe("not responding");
    expect(statusOf(bot({ status: "error", desired: "stopped" })).tone).toBe("bad");
    expect(isLive(bot({ status: "stopped", desired: "stopped" }))).toBe(false);
    expect(isLive(bot({ status: "starting" }))).toBe(true);
    expect(describeGuardrail("max_order_value", 2500)).toBe("$2,500");
    expect(describeGuardrail("max_daily_loss_pct", 5)).toBe("5%");
    expect(describeGuardrail("max_position_pct", 40)).toBe("40% of equity");
    expect(describeGuardrail("max_orders_per_day", null)).toBe("off");
    const now = Date.parse("2026-12-01T12:00:00Z");
    expect(since("2026-12-01T11:58:30Z", now)).toBe("1m");
    expect(since("2026-11-29T09:00:00Z", now)).toBe("2d 3h");
  });
});

// ------------------------------------------------------------------ pages

type Handler = (body: unknown) => unknown;
let routes: Record<string, Handler> = {};
const calls: { method: string; path: string; body: unknown; search: string }[] = [];

function on(method: string, path: string, handler: Handler | object) {
  routes[`${method} ${path}`] =
    typeof handler === "function" ? (handler as Handler) : () => handler;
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
    calls.push({ method, path, body, search: url.search });
    const h = routes[`${method} ${path}`];
    if (!h) return Promise.resolve(new Response('{"detail":"not found"}', { status: 404 }));
    const out = h(body);
    return Promise.resolve(
      out === undefined ? new Response(null, { status: 204 }) : new Response(JSON.stringify(out)),
    );
  });
});

afterEach(() => vi.restoreAllMocks());

function renderAt(path: string, extra?: React.ReactNode) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <ToastProvider>
        <MemoryRouter initialEntries={[path]}>
          <Routes>
            <Route path="/live" element={<LiveBotsPage />} />
            <Route path="/live/:botId" element={<LiveBotPage />} />
            <Route path="/dialog" element={extra} />
          </Routes>
        </MemoryRouter>
      </ToastProvider>
    </QueryClientProvider>,
  );
}

describe("live bots page", () => {
  it("lists bots with status and P&L, and the kill switch stops them all", async () => {
    on("GET", "/bots", [
      bot(),
      bot({
        id: "b2",
        name: "Grid",
        status: "error",
        desired: "stopped",
        stop_reason: "daily loss limit hit: down 5.10% today (limit 5%)",
        pnl: "-512",
      }),
    ]);
    on("POST", "/bots/stop-all", { stopped: 1, closed: ["SMA live: closing AAPL"] });
    renderAt("/live");
    const row = (await screen.findByRole("link", { name: "SMA live" })).closest("tr")!;
    expect(within(row).getByText("running")).toBeTruthy();
    expect(within(row).getByText("+1,250.50")).toBeTruthy();
    expect(within(row).getByText("1.25%")).toBeTruthy();
    expect(within(row).getByText("AAPL 5m")).toBeTruthy();
    expect(screen.getByText(/daily loss limit hit/)).toBeTruthy();

    await userEvent.click(screen.getByRole("button", { name: "Stop all bots" }));
    expect(screen.getByText(/Stop all 1 running bot\?/)).toBeTruthy();
    await userEvent.click(screen.getByRole("button", { name: "Stop and close out" }));
    await waitFor(() =>
      expect(calls.find((c) => c.path === "/bots/stop-all")?.body).toEqual({ flatten: true }),
    );
  });

  it("explains how to start when there are no bots", async () => {
    on("GET", "/bots", []);
    renderAt("/live");
    expect(await screen.findByText("No live bots yet.")).toBeTruthy();
  });
});

describe("bot dashboard", () => {
  const LOG: BotLogLine[] = [
    { id: 1, ts: "2026-12-01T14:30:00Z", level: "INFO", source: "system", message: "Starting" },
    { id: 2, ts: "2026-12-01T14:35:00Z", level: "INFO", source: "bot", message: "bar 101.2" },
  ];

  function dashboard(b: LiveBotDetail) {
    on("GET", "/bots/b1", b);
    on("GET", "/bots/b1/plots", { fast: [["2026-12-01T14:35:00Z", 101]] });
    on("GET", "/bots/b1/orders", []);
    on("GET", "/bots/b1/logs", LOG);
    on("GET", "/accounts/a1/positions", []);
    on("GET", "/accounts/a1/equity", []);
  }

  it("shows status, P&L, the log and stops the bot", async () => {
    dashboard(bot());
    on("POST", "/bots/b1/stop", (body) =>
      bot({ desired: "stopped", status: "stopping", ...(body as object) }),
    );
    renderAt("/live/b1");
    expect(await screen.findByRole("heading", { name: /SMA live/ })).toBeTruthy();
    expect(screen.getByText("+1,250.50")).toBeTruthy();
    expect(await screen.findByText("bar 101.2")).toBeTruthy();
    expect(screen.getByText("platform")).toBeTruthy(); // system lines are labelled
    expect(screen.getByText("Custom plots")).toBeTruthy();
    expect(screen.getByText("5%")).toBeTruthy(); // daily loss limit
    // Limits can't be edited while it runs.
    expect(
      (screen.getByRole("button", { name: "Edit limits" }) as HTMLButtonElement).disabled,
    ).toBe(true);

    await userEvent.click(screen.getByRole("button", { name: "Stop & close positions" }));
    await waitFor(() =>
      expect(calls.find((c) => c.path === "/bots/b1/stop")?.body).toEqual({ flatten: true }),
    );
  });

  it("shows why a bot stopped and lets you change its limits", async () => {
    dashboard(
      bot({
        status: "error",
        desired: "stopped",
        stop_reason: "ZeroDivisionError: division by zero\n  line 12, in on_bar: 1 / 0",
        error_line: 12,
      }),
    );
    on("PATCH", "/bots/b1", (body) =>
      bot({ status: "stopped", desired: "stopped", ...(body as object) }),
    );
    renderAt("/live/b1");
    expect(await screen.findByText(/stopped on line 12 of its code/)).toBeTruthy();
    expect(screen.getByRole("link", { name: "Show it in the editor" }).getAttribute("href")).toBe(
      "/bots/s1?line=12",
    );
    await userEvent.click(screen.getByRole("button", { name: "Edit limits" }));
    const box = screen.getByRole("textbox", { name: "Largest order" });
    await userEvent.type(box, "2500");
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => {
      const patch = calls.find((c) => c.method === "PATCH");
      expect(patch?.body).toEqual({ guardrails: { ...DEFAULT_GUARDRAILS, max_order_value: 2500 } });
    });
  });

  it("warns when the bot service isn't reporting", async () => {
    dashboard(bot({ stale: true, heartbeat_at: new Date(Date.now() - 300_000).toISOString() }));
    renderAt("/live/b1");
    expect(await screen.findByText(/bot service isn.t reporting/)).toBeTruthy();
  });
});

describe("run live dialog", () => {
  it("starts with the backtest's warm-up", async () => {
    on("GET", "/accounts", []);
    const source: LiveSource = {
      kind: "run",
      runId: "r1",
      className: "DualMomentum",
      params: {},
      warmup: 300,
    };
    renderAt("/dialog", <RunLiveDialog source={source} defaultName="x" onClose={() => {}} />);
    expect(await screen.findByRole("textbox", { name: /Warm-up bars/ })).toHaveValue("300");
  });

  it("creates a bot from a backtest on a new account and opens it", async () => {
    on("GET", "/accounts", []);
    on("POST", "/bots", bot({ id: "b9" }));
    dashboard9();
    const source: LiveSource = {
      kind: "run",
      runId: "r1",
      className: "SmaCross",
      params: { fast: 10 },
    };
    renderAt(
      "/dialog",
      <RunLiveDialog source={source} defaultName="SMA live" onClose={() => {}} />,
    );
    expect(await screen.findByText(/exactly as backtested: fast=10/)).toBeTruthy();
    const cash = screen.getByRole("textbox", { name: "Starting cash" });
    await userEvent.clear(cash);
    await userEvent.type(cash, "25000");
    const loss = screen.getByRole("textbox", { name: /Daily loss limit/ });
    await userEvent.clear(loss);
    await userEvent.click(screen.getByRole("button", { name: "Create and start" }));
    await waitFor(() =>
      expect(calls.some((c) => c.method === "POST" && c.path === "/bots")).toBe(true),
    );
    const req = calls.find((c) => c.method === "POST" && c.path === "/bots")!.body;
    expect(req).toEqual({
      name: "SMA live",
      run_id: "r1",
      new_account: { cash: 25000, type: "cash" },
      guardrails: { ...DEFAULT_GUARDRAILS, max_daily_loss_pct: null },
      warmup_bars: 200,
      extended_hours: false,
      start: true,
    });
    expect(await screen.findByRole("heading", { name: /SMA live/ })).toBeTruthy(); // navigated
  });

  it("checks strategy parameters before sending", async () => {
    on("GET", "/accounts", []);
    const source: LiveSource = {
      kind: "strategy",
      strategyId: "s1",
      cls: {
        name: "SmaCross",
        doc: null,
        line: 1,
        params: [{ name: "fast", type: "int", default: 10, help: null }],
      },
      params: { fast: 10 },
    };
    renderAt("/dialog", <RunLiveDialog source={source} defaultName="x" onClose={() => {}} />);
    const fast = await screen.findByRole("textbox", { name: "fast" });
    await userEvent.clear(fast);
    await userEvent.type(fast, "1.5");
    expect(screen.getByText("fast must be a whole number")).toBeTruthy();
    expect(
      (screen.getByRole("button", { name: "Create and start" }) as HTMLButtonElement).disabled,
    ).toBe(true);
  });
});

function dashboard9() {
  const b = bot({ id: "b9" });
  on("GET", "/bots/b9", b);
  on("GET", "/bots/b9/plots", {});
  on("GET", "/bots/b9/orders", []);
  on("GET", "/bots/b9/logs", []);
  on("GET", "/accounts/a1/positions", []);
  on("GET", "/accounts/a1/equity", []);
}
