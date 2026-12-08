import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Account, BrokerConfig, Instrument, Order, OrderRequest, Watchlist } from "./api";
import { App } from "./App";
import { AuthProvider } from "./auth";
import { ToastProvider } from "./toast";
import { stream } from "./stream";
import { FakeSocket } from "./test-utils";

vi.mock("lightweight-charts", async () => (await import("./test-utils")).chartLibraryMock());

const inst = (id: string, symbol: string, name: string, asset_class: Instrument["asset_class"]) =>
  ({
    id, symbol, name, asset_class, exchange_code: asset_class === "crypto" ? "COINBASE" : "XNAS",
    currency: "USD", base_currency: null, tick_size: "0.01", lot_size: "1", min_qty: "1",
    multiplier: "1", shortable: true, marginable: true, easy_to_borrow: true,
    maint_margin_pct: null, status: "active",
  }) satisfies Instrument;

const BTC = {
  ...inst("btc", "BTC-USD", "Bitcoin / US Dollar", "crypto"),
  lot_size: "0.00000001",
  min_qty: "0.00000001",
};
const AAPL = inst("aapl", "AAPL", "Apple Inc.", "equity");
const WATCHLIST: Watchlist = { id: "wl", name: "Main", items: [{ instrument: BTC }] };
const ACCOUNT: Account = {
  id: "acct", name: "Paper", type: "cash", base_currency: "USD", starting_balance: "100000",
  cash: "100000", reserved: "0", buying_power: "100000", positions_value: "0", equity: "100000",
  capital: "100000", realized_pnl: "0", unrealized_pnl: "0", total_pnl: "0", day_pnl: "0",
  leverage: "cash", overnight_buying_power: "100000", non_marginable_buying_power: "100000",
  long_market_value: "0", short_market_value: "0", initial_margin: "0", maintenance_margin: "0",
  excess_liquidity: "100000", margin_loan: "0", day_trades: 0, margin_calls: [],
  dividends_receivable: "0",
};
const CONFIG: BrokerConfig = {
  crypto_taker_bps: "60", crypto_maker_bps: "40", equity_per_share: "0",
  equity_min_commission: "0", max_quote_age: 60, max_spread_pct: "5", market_buffer_pct: "2",
  sec_fee_per_million: "0", taf_per_share: "0.000166", taf_max: "8.30", fill_model: "size_limited",
  collar_pct: "10",
  margin_initial_pct: "50",
  margin_maint_long_pct: "25",
  margin_maint_short_pct: "30",
  margin_min_equity: "2000",
  day_trading_rules: "intraday",
  pdt_min_equity: "25000",
  margin_rate: "7",
  borrow_rate_etb: "0.3",
  borrow_rate_htb: "15",
};
const ORDER: Order = {
  id: "o1", client_order_id: "c1", account_id: "acct", instrument_id: "btc", symbol: "BTC-USD",
  side: "buy", type: "market", tif: "day", qty: "0.01", filled_qty: "0", limit_price: null,
  stop_price: null, avg_fill_price: null, status: "new", triggered: false, extended_hours: false,
  order_class: "simple", parent_id: null, oco_group: null, trail_amount: null, trail_percent: null,
  hwm: null,
  position_effect: null,
  reject_reason: null,
  source: "ui", created_at: null, updated_at: null, expires_at: null, closed_at: null,
};
let placed: OrderRequest[] = [];

function json(body: unknown, status = 200) {
  return Promise.resolve(new Response(JSON.stringify(body), { status }));
}

const ME = {
  id: "u1", username: "alice", display_name: null, role: "user", is_admin: false,
  can_run_code: false, created_at: "2026-01-01T00:00:00Z", last_login_at: null,
};

/** A fake backend with a session: signed in after /auth/login with `password`. */
function mockBackend(password: string, signedIn = false) {
  let session = signedIn;
  return vi.spyOn(globalThis, "fetch").mockImplementation((input, init) => {
    const url = new URL(String(input));
    const path = url.pathname.replace("/api/v1", "");
    if (path === "/health")
      return json({ status: "ok", version: "0.1.0", env: "test", checks: { database: "ok" } });
    if (path === "/auth/config")
      return json({ signup_enabled: true, signup_requires_approval: false, site_notice: "",
                    password_min_length: 10 });
    if (path === "/auth/login") {
      const body = JSON.parse(String(init?.body)) as { password: string };
      if (body.password !== password)
        return json({ detail: "wrong username or password" }, 401);
      session = true;
      return json(ME);
    }
    if (!session) return json({ detail: "sign in first" }, 401);
    if (path === "/auth/me") return json(ME);
    if (path === "/instruments") return json([AAPL]);
    if (path === "/instruments/btc") return json(BTC);
    if (path === "/watchlists") return json([WATCHLIST]);
    if (path === "/accounts") return json([ACCOUNT]);
    if (path === "/broker/config") return json(CONFIG);
    if (path.endsWith("/positions") || path === "/fills") return json([]);
    if (path === "/orders" && (init?.method ?? "GET") === "GET") return json([]);
    if (path === "/orders") {
      placed.push(JSON.parse(String(init?.body)));
      return json({ ...ORDER, status: "new" }, 201);
    }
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
      <ToastProvider>
        <AuthProvider>
          <MemoryRouter initialEntries={[path]}>
            <App />
          </MemoryRouter>
        </AuthProvider>
      </ToastProvider>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  placed = [];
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
    mockBackend("secret password");
    const user = userEvent.setup();
    renderApp();

    await user.type(await screen.findByLabelText("Username"), "alice");
    const input = screen.getByLabelText("Password");
    await user.type(input, "wrong");
    await user.click(screen.getByRole("button", { name: "Sign in" }));
    expect(await screen.findByText("wrong username or password")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Create an account" })).toBeInTheDocument();

    await user.clear(input);
    await user.type(input, "secret password");
    await user.click(screen.getByRole("button", { name: "Sign in" }));

    // Trade workspace: chart header for the first watchlist symbol.
    expect(await screen.findByRole("heading", { name: "BTC-USD" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "alice" })).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "Admin" })).toBeNull();

    // Live stream: authenticates (by the session cookie), subscribes, renders a pushed quote.
    const ws = FakeSocket.instances.at(-1)!;
    act(() => ws.open());
    expect(ws.sent[0]).toEqual({ action: "auth" });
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

    // Trade from the ticket: market buy 0.01 BTC.
    await user.type(screen.getByLabelText("Quantity"), "0.01");
    expect(screen.getByText("503.01")).toBeInTheDocument(); // 500.01 at the ask + 3.00 fee (0.60%)
    await user.click(screen.getByRole("button", { name: "Buy 0.01 BTC-USD" }));
    await waitFor(() => expect(placed).toHaveLength(1));
    expect(placed[0]).toMatchObject({
      account_id: "acct", instrument_id: "btc", side: "buy", type: "market", qty: "0.01",
      tif: "day", source: "ui",
    });
    expect(placed[0]?.client_order_id).toBeTruthy();

    // The fill arrives on the stream → toast.
    expect(ws.sent).toContainEqual({ action: "subscribe_account", account_id: "acct" });
    act(() =>
      ws.receive({
        type: "fill",
        fill: { id: "f1", order_id: "o1", account_id: "acct", instrument_id: "btc", symbol: "BTC-USD",
                ts: null, side: "buy", qty: "0.01", price: "50001", notional: "500.01",
                commission: "3.01", liquidity: "taker", realized_pnl: null },
      }),
    );
    expect(await screen.findByText("Bought 0.01 BTC-USD @ 50,001")).toBeInTheDocument();

    await user.click(screen.getByRole("link", { name: "Markets" }));
    expect(await screen.findByText("Apple Inc.")).toBeInTheDocument();
    expect(screen.getByText("Stock")).toBeInTheDocument();
  });

  it("shows the sign-in page when the session has ended", async () => {
    mockBackend("secret password");
    renderApp("/portfolio");
    expect(await screen.findByLabelText("Username")).toBeInTheDocument();
  });

  it("stays signed in with a live session", async () => {
    mockBackend("secret password", true);
    renderApp();
    expect(await screen.findByRole("heading", { name: "BTC-USD" })).toBeInTheDocument();
  });
});
