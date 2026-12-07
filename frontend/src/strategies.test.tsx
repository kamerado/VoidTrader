// Suggested settings (presets) and the backtest warm-up in the strategy editor.

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { matchingPreset, type ClassInfo, type StrategyDetail } from "./backtest";
import { BotsPage } from "./pages/BotsPage";
import { ToastProvider } from "./toast";

vi.mock("lightweight-charts", async () => (await import("./test-utils")).chartLibraryMock());
vi.mock("./components/CodeEditor", () => ({
  default: ({ value, onChange }: { value: string; onChange: (v: string) => void }) => (
    <textarea aria-label="Code" value={value} onChange={(e) => onChange(e.target.value)} />
  ),
}));

const TREND: ClassInfo = {
  name: "TrendFilter",
  doc: null,
  line: 3,
  params: [
    { name: "symbol", type: "str", default: "SPY", help: null },
    { name: "sma", type: "int", default: 200, help: null },
    { name: "band", type: "float", default: 1, help: null },
  ],
  presets: [
    { name: "Classic: SPY, 200-day", params: { symbol: "SPY", sma: 200, band: 1 } },
    { name: "Bitcoin, 100-day", params: { symbol: "BTC-USD", sma: 100, band: 2 } },
  ],
};

const STRATEGY: StrategyDetail = {
  id: "s1",
  name: "Trend",
  code: "class TrendFilter(Strategy): ...",
  created_at: "2026-11-01T10:00:00Z",
  updated_at: "2026-11-02T10:00:00Z",
  info: { classes: [TREND], error: null },
};

type Handler = (body: unknown) => unknown;
let routes: Record<string, Handler> = {};
const posts: unknown[] = [];

beforeEach(() => {
  posts.length = 0;
  routes = {
    "GET /strategies": () => [STRATEGY],
    "GET /strategy-templates": () => [],
    "GET /strategies/s1": () => STRATEGY,
    "GET /backtests": () => [],
    "POST /backtests": (b) => {
      posts.push(b);
      return { id: "r1", status: "queued", ...(b as object) };
    },
  };
  vi.spyOn(globalThis, "fetch").mockImplementation((input, init) => {
    const url = new URL(String(input));
    const key = `${init?.method ?? "GET"} ${url.pathname.replace("/api/v1", "")}`;
    const h = routes[key];
    if (!h) return Promise.resolve(new Response('{"detail":"not found"}', { status: 404 }));
    const body = init?.body ? JSON.parse(String(init.body)) : undefined;
    return Promise.resolve(new Response(JSON.stringify(h(body))));
  });
});

afterEach(() => vi.restoreAllMocks());

function renderEditor() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <ToastProvider>
        <MemoryRouter initialEntries={["/bots/s1"]}>
          <Routes>
            <Route path="/bots/:strategyId" element={<BotsPage />} />
            <Route path="/bots/runs/:runId" element={<p>report</p>} />
          </Routes>
        </MemoryRouter>
      </ToastProvider>
    </QueryClientProvider>,
  );
}

describe("suggested settings", () => {
  it("finds the preset the form matches", () => {
    expect(matchingPreset(TREND, {})).toBe(0); // the defaults are the classic preset
    expect(matchingPreset(TREND, { symbol: "BTC-USD", sma: 100, band: 2 })).toBe(1);
    expect(matchingPreset(TREND, { symbol: "BTC-USD", sma: 50, band: 2 })).toBe(-1);
    expect(matchingPreset({ ...TREND, presets: undefined }, {})).toBe(-1);
  });

  it("fills the form from a preset and backtests it with a warm-up", async () => {
    const user = userEvent.setup();
    renderEditor();
    const picker = await screen.findByRole("combobox", { name: "Suggested settings" });
    expect(picker).toHaveValue("0");
    await user.selectOptions(picker, "Bitcoin, 100-day");
    expect(screen.getByRole("textbox", { name: "symbol" })).toHaveValue("BTC-USD");
    expect(screen.getByRole("textbox", { name: "sma" })).toHaveValue("100");
    // Editing a value by hand leaves the preset.
    await user.clear(screen.getByRole("textbox", { name: "sma" }));
    await user.type(screen.getByRole("textbox", { name: "sma" }), "90");
    expect(picker).toHaveValue("");
    await user.selectOptions(picker, "Bitcoin, 100-day");

    const warmup = screen.getByRole("textbox", { name: "Warm-up (bars)" });
    expect(warmup).toHaveValue("300");
    await user.clear(warmup);
    await user.type(warmup, "1.5");
    expect(screen.getByText(/warm-up must be a whole number/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Run backtest" })).toBeDisabled();
    await user.clear(warmup);
    await user.type(warmup, "150");
    await user.click(screen.getByRole("button", { name: "Run backtest" }));

    await waitFor(() => expect(posts).toHaveLength(1));
    expect(posts[0]).toMatchObject({
      class_name: "TrendFilter",
      params: { symbol: "BTC-USD", sma: 100, band: 2 },
      warmup_bars: 150,
    });
  });
});
