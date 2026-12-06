import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  DEFAULT_EXTERNAL,
  curlSnippet,
  parseExternal,
  parseSymbols,
  pythonSnippet,
  type ApiKeyInfo,
  type WebhookInfo,
} from "./connect";
import { DEFAULT_GUARDRAILS } from "./livebots";
import { ConnectPage } from "./pages/ConnectPage";
import { ToastProvider } from "./toast";

const GUARDS = { ...DEFAULT_GUARDRAILS, max_drawdown_pct: null };

function key(over: Partial<ApiKeyInfo> = {}): ApiKeyInfo {
  return {
    id: "k1",
    name: "Python bot",
    key_id: "VKABCDEFGHJKLMNPQRST",
    account_id: "a1",
    account_name: "API: Python bot",
    permission: "trade",
    guardrails: GUARDS,
    created_at: "2026-12-01T10:00:00Z",
    last_used_at: null,
    ...over,
  };
}

function hook(over: Partial<WebhookInfo> = {}): WebhookInfo {
  return {
    id: "h1",
    name: "TV alerts",
    account_id: "a2",
    account_name: "Webhook: TV alerts",
    enabled: true,
    token_hint: "x9Zq",
    default_qty: "0.5",
    symbols: ["BTCUSD"],
    guardrails: GUARDS,
    created_at: "2026-12-01T10:00:00Z",
    last_signal_at: null,
    ...over,
  };
}

describe("connect helpers", () => {
  it("parses limits and symbol lists", () => {
    expect(parseExternal(DEFAULT_EXTERNAL).value).toEqual({
      max_order_value: null,
      max_position_pct: null,
      max_orders_per_day: 200,
      max_daily_loss_pct: 5,
    });
    expect(parseExternal({ ...DEFAULT_EXTERNAL, max_orders_per_day: "1.5" }).bad).toEqual([
      "max_orders_per_day",
    ]);
    expect(parseSymbols(" aapl, btcusd  ETH/USD,aapl ")).toEqual(["AAPL", "BTCUSD", "ETH/USD"]);
    expect(parseSymbols("  ")).toBeNull();
  });

  it("builds ready-to-run snippets", () => {
    const k = { key_id: "VKX", secret: "s3cret" };
    const py = pythonSnippet(k, "http://box:8080");
    expect(py).toContain('TradingClient("VKX", "s3cret"');
    expect(py).toContain('url_override="http://box:8080/api/bot"');
    expect(curlSnippet(k, "http://box:8080")).toContain("APCA-API-SECRET-KEY: s3cret");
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
  vi.spyOn(window, "confirm").mockReturnValue(true);
  vi.spyOn(globalThis, "fetch").mockImplementation((input, init) => {
    const url = new URL(String(input));
    const method = init?.method ?? "GET";
    const path = url.pathname.replace("/api/v1", "");
    const body: unknown = init?.body ? JSON.parse(String(init.body)) : undefined;
    calls.push({ method, path, body });
    const h = routes[`${method} ${path}`];
    if (!h) return Promise.resolve(new Response('{"detail":"not found"}', { status: 404 }));
    const out = h(body);
    return Promise.resolve(
      out === undefined ? new Response(null, { status: 204 }) : new Response(JSON.stringify(out)),
    );
  });
  on("GET", "/accounts", []);
});

afterEach(() => vi.restoreAllMocks());

function renderPage() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <ToastProvider>
        <MemoryRouter>
          <ConnectPage />
        </MemoryRouter>
      </ToastProvider>
    </QueryClientProvider>,
  );
}

describe("API keys", () => {
  it("creates a key, shows the secret once with a snippet, and revokes keys", async () => {
    on("GET", "/api-keys", [key({ last_used_at: new Date(Date.now() - 120_000).toISOString() })]);
    on("GET", "/webhooks", []);
    on("POST", "/api-keys", (body) => ({
      ...key({ id: "k2", name: (body as { name: string }).name }),
      key_id: "VKNEWNEWNEWNEWNEWNEW",
      secret: "the-secret-value",
    }));
    on("DELETE", "/api-keys/k1", () => undefined);
    renderPage();

    const row = (await screen.findByText("VKABCDEFGHJKLMNPQRST")).closest("tr")!;
    expect(within(row).getByText("2m ago")).toBeTruthy();
    expect(within(row).getByText(/daily loss limit 5%/)).toBeTruthy();

    await userEvent.click(screen.getByRole("button", { name: "New API key" }));
    const dialog = screen.getByRole("dialog", { name: "New API key" });
    const name = within(dialog).getByLabelText("Name");
    await userEvent.clear(name);
    await userEvent.type(name, "Rust bot");
    await userEvent.click(within(dialog).getByLabelText(/Read only/));
    await userEvent.click(within(dialog).getByRole("button", { name: "Create key" }));

    const created = await screen.findByRole("dialog", { name: "Your new API key" });
    const post = calls.find((c) => c.method === "POST" && c.path === "/api-keys");
    expect(post?.body).toMatchObject({
      name: "Rust bot",
      permission: "read",
      new_account: { cash: 100000, type: "cash" },
      guardrails: { max_orders_per_day: 200, max_daily_loss_pct: 5 },
    });
    expect(within(created).getAllByText("the-secret-value").length).toBeGreaterThan(0);
    expect(within(created).getByText(/shown only this once/)).toBeTruthy();
    expect(within(created).getByText(/url_override=/)).toBeTruthy();
    await userEvent.click(within(created).getByRole("button", { name: "Done" }));

    await userEvent.click(within(row).getByRole("button", { name: "Revoke" }));
    await waitFor(() =>
      expect(calls.some((c) => c.method === "DELETE" && c.path === "/api-keys/k1")).toBe(true),
    );
  });

  it("blocks an invalid form", async () => {
    on("GET", "/api-keys", []);
    on("GET", "/webhooks", []);
    renderPage();
    expect(await screen.findByText("No API keys yet.")).toBeTruthy();
    await userEvent.click(screen.getByRole("button", { name: "New API key" }));
    const dialog = screen.getByRole("dialog", { name: "New API key" });
    await userEvent.click(within(dialog).getByRole("button", { name: "Existing account" }));
    expect(within(dialog).getByText("Choose an account")).toBeTruthy();
    expect(
      (within(dialog).getByRole("button", { name: "Create key" }) as HTMLButtonElement).disabled,
    ).toBe(true);
  });
});

describe("webhooks", () => {
  it("creates a webhook and shows its URL with TradingView templates", async () => {
    on("GET", "/api-keys", []);
    on("GET", "/webhooks", []);
    on("POST", "/webhooks", () => ({
      ...hook({ id: "h2" }),
      token: "tok_abcdefghijklmnopqrstuvwx",
      path: "/api/hooks/tok_abcdefghijklmnopqrstuvwx",
    }));
    renderPage();
    await userEvent.click(await screen.findByRole("button", { name: "New webhook" }));
    const dialog = screen.getByRole("dialog", { name: "New webhook" });
    await userEvent.type(within(dialog).getByLabelText("Default quantity"), "2");
    await userEvent.type(within(dialog).getByLabelText("Allowed symbols"), "aapl, btcusd");
    await userEvent.click(within(dialog).getByRole("button", { name: "Create webhook" }));

    const created = await screen.findByRole("dialog", { name: "Your webhook URL" });
    expect(calls.find((c) => c.method === "POST" && c.path === "/webhooks")?.body).toMatchObject({
      name: "TradingView alerts",
      default_qty: "2",
      symbols: ["AAPL", "BTCUSD"],
    });
    expect(
      within(created).getByText(`${window.location.origin}/api/hooks/tok_abcdefghijklmnopqrstuvwx`),
    ).toBeTruthy();
    expect(within(created).getByText(/strategy\.order\.action/)).toBeTruthy();
  });

  it("shows the signal log, sends a test signal and pauses", async () => {
    on("GET", "/api-keys", []);
    on("GET", "/webhooks", [hook()]);
    on("GET", "/webhooks/h1/events", [
      {
        id: "e1",
        ts: "2026-12-01T14:30:00Z",
        status: "rejected",
        message: "AAPL is not one of this webhook's symbols",
        payload: "buy 1 AAPL",
        order_id: null,
      },
    ]);
    on("POST", "/webhooks/h1/test", {
      ok: true,
      status: "ok",
      message: "buy: buy 0.01 BTC-USD market → new",
      order_id: "o1",
    });
    on("PATCH", "/webhooks/h1", (body) => hook(body as Partial<WebhookInfo>));
    renderPage();

    await userEvent.click(await screen.findByRole("button", { name: /TV alerts/ }));
    expect(await screen.findByText("AAPL is not one of this webhook's symbols")).toBeTruthy();
    expect(screen.getByText("URL ends …x9Zq")).toBeTruthy();
    await userEvent.click(screen.getByRole("button", { name: "Send" }));
    await waitFor(() =>
      expect(calls.find((c) => c.path === "/webhooks/h1/test")?.body).toEqual({
        message: '{"symbol": "BTCUSD", "action": "buy", "qty": 0.01}',
      }),
    );
    expect(await screen.findByText(/buy 0.01 BTC-USD market/)).toBeTruthy();
    await userEvent.click(screen.getByRole("button", { name: "Pause" }));
    await waitFor(() =>
      expect(calls.find((c) => c.method === "PATCH")?.body).toEqual({ enabled: false }),
    );
  });
});
