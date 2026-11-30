import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Instrument, Watchlist } from "./api";
import { App } from "./App";
import { AuthProvider } from "./auth";
import { stream } from "./stream";
import { FakeSocket } from "./test-utils";

vi.mock("lightweight-charts", async () => (await import("./test-utils")).chartLibraryMock());

const inst = (id: string, symbol: string, name: string, asset_class: Instrument["asset_class"]) =>
  ({
    id, symbol, name, asset_class, exchange_code: asset_class === "crypto" ? "COINBASE" : "XNAS",
    currency: "USD", base_currency: null, tick_size: "0.01", lot_size: "1", min_qty: "1",
    multiplier: "1", shortable: true, marginable: true, status: "active",
  }) satisfies Instrument;

const BTC = inst("btc", "BTC-USD", "Bitcoin / US Dollar", "crypto");
const AAPL = inst("aapl", "AAPL", "Apple Inc.", "equity");
const WATCHLIST: Watchlist = { id: "wl", name: "Main", items: [{ instrument: BTC }] };

function json(body: unknown, status = 200) {
  return Promise.resolve(new Response(JSON.stringify(body), { status }));
}

function mockBackend(validKey: string) {
  return vi.spyOn(globalThis, "fetch").mockImplementation((input, init) => {
    const url = new URL(String(input));
    const key = new Headers(init?.headers).get("X-API-Key");
    const path = url.pathname.replace("/api/v1", "");
    if (path === "/health")
      return json({ status: "ok", version: "0.1.0", env: "test", checks: { database: "ok" } });
    if (key !== validKey) return json({ detail: "invalid or missing API key" }, 401);
    if (path === "/auth/check") return json({ ok: true });
    if (path === "/instruments") return json([AAPL]);
    if (path === "/instruments/btc") return json(BTC);
    if (path === "/watchlists") return json([WATCHLIST]);
    if (path === "/bars")
      return json({
        instrument_id: "btc", symbol: "BTC-USD", timeframe: url.searchParams.get("timeframe"),
        source: "coinbase", errors: [],
        bars: [{ t: "2026-01-02T10:00:00Z", o: "1", h: "2", l: "0.5", c: "1.5", v: "10", n: 3 }],
      });
    return json({ detail: "not found" }, 404);
  });
}

function renderApp(path = "/") {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <AuthProvider>
        <MemoryRouter initialEntries={[path]}>
          <App />
        </MemoryRouter>
      </AuthProvider>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  FakeSocket.instances = [];
  vi.stubGlobal("WebSocket", FakeSocket);
});

afterEach(() => {
  stream.stop();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("App", () => {
  it("signs in, shows the live watchlist and chart, then searches markets", async () => {
    mockBackend("secret");
    const user = userEvent.setup();
    renderApp();

    const input = await screen.findByLabelText("API key");
    await user.type(input, "wrong");
    await user.click(screen.getByRole("button", { name: "Sign in" }));
    expect(await screen.findByText("That API key was rejected.")).toBeInTheDocument();

    await user.clear(input);
    await user.type(input, "secret");
    await user.click(screen.getByRole("button", { name: "Sign in" }));

    // Trade workspace: chart header for the first watchlist symbol.
    expect(await screen.findByRole("heading", { name: "BTC-USD" })).toBeInTheDocument();
    expect(localStorage.getItem("voidtrader.apiKey")).toBe("secret");

    // Live stream: authenticates, subscribes, and renders a pushed quote.
    const ws = FakeSocket.instances.at(-1)!;
    act(() => ws.open());
    expect(ws.sent[0]).toEqual({ action: "auth", key: "secret" });
    act(() => ws.receive({ type: "auth", ok: true }));
    expect(ws.sent).toContainEqual({ action: "subscribe", instruments: ["btc"] });
    act(() =>
      ws.receive({
        type: "quote", instrument_id: "btc", symbol: "BTC-USD", source: "coinbase",
        bid: "50000", ask: "50001", last: "50000.5", ref_price: "49000", ref_kind: "open_24h",
        bid_size: "1", ask_size: "1", last_size: "1", quote_ts: null, trade_ts: "x",
      }),
    );
    expect((await screen.findAllByText("50,000.5")).length).toBeGreaterThan(0);
    expect(screen.getAllByText("+2.04%").length).toBeGreaterThan(0);

    await user.click(screen.getByRole("link", { name: "Markets" }));
    expect(await screen.findByText("Apple Inc.")).toBeInTheDocument();
    expect(screen.getByText("Stock")).toBeInTheDocument();
  });

  it("signs out when the stored key stops working", async () => {
    localStorage.setItem("voidtrader.apiKey", "stale");
    mockBackend("secret");
    renderApp();
    expect(await screen.findByLabelText("API key")).toBeInTheDocument();
    expect(localStorage.getItem("voidtrader.apiKey")).toBeNull();
  });
});
