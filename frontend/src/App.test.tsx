import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { Instrument } from "./api";
import { App } from "./App";
import { AuthProvider } from "./auth";

const AAPL: Instrument = {
  id: "1", symbol: "AAPL", exchange_code: "XNAS", asset_class: "equity", name: "Apple Inc.",
  currency: "USD", base_currency: null, tick_size: "0.01", lot_size: "1", min_qty: "1",
  multiplier: "1", shortable: true, marginable: true, status: "active",
};

function json(body: unknown, status = 200) {
  return Promise.resolve(new Response(JSON.stringify(body), { status }));
}

function mockBackend(validKey: string) {
  return vi.spyOn(globalThis, "fetch").mockImplementation((input, init) => {
    const url = new URL(String(input));
    const key = new Headers(init?.headers).get("X-API-Key");
    if (url.pathname.endsWith("/health"))
      return json({ status: "ok", version: "0.1.0", env: "test", checks: { database: "ok" } });
    if (key !== validKey) return json({ detail: "invalid or missing API key" }, 401);
    if (url.pathname.endsWith("/auth/check")) return json({ ok: true });
    if (url.pathname.endsWith("/instruments")) return json([AAPL]);
    return json({ detail: "not found" }, 404);
  });
}

function renderApp() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <AuthProvider>
        <MemoryRouter initialEntries={["/"]}>
          <App />
        </MemoryRouter>
      </AuthProvider>
    </QueryClientProvider>,
  );
}

afterEach(() => vi.restoreAllMocks());

describe("App", () => {
  it("rejects a bad key, accepts a good one, then shows instruments", async () => {
    const fetchMock = mockBackend("secret");
    const user = userEvent.setup();
    renderApp();

    const input = await screen.findByLabelText("API key");
    await user.type(input, "wrong");
    await user.click(screen.getByRole("button", { name: "Sign in" }));
    expect(await screen.findByText("That API key was rejected.")).toBeInTheDocument();

    await user.clear(input);
    await user.type(input, "secret");
    await user.click(screen.getByRole("button", { name: "Sign in" }));

    expect(await screen.findByRole("heading", { name: "Markets" })).toBeInTheDocument();
    expect(await screen.findByText("Apple Inc.")).toBeInTheDocument();
    expect(screen.getByText("Stock")).toBeInTheDocument();
    expect(localStorage.getItem("voidtrader.apiKey")).toBe("secret");
    expect(fetchMock).toHaveBeenCalled();
  });

  it("signs out when the stored key stops working", async () => {
    localStorage.setItem("voidtrader.apiKey", "stale");
    mockBackend("secret");
    renderApp();
    expect(await screen.findByLabelText("API key")).toBeInTheDocument();
    expect(localStorage.getItem("voidtrader.apiKey")).toBeNull();
  });
});
