import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Instrument } from "../api";
import { fakeTimeScale } from "../test-utils";
import { AccountProvider } from "../account";
import { ToastProvider } from "../toast";
import { PriceChart } from "./PriceChart";

vi.mock("lightweight-charts", async () => (await import("../test-utils")).chartLibraryMock());

const BTC: Instrument = {
  id: "btc", symbol: "BTC-USD", name: "Bitcoin / US Dollar", asset_class: "crypto",
  exchange_code: "COINBASE", currency: "USD", base_currency: "BTC", tick_size: "0.01",
  lot_size: "0.00000001", min_qty: "0.00000001", multiplier: "1", shortable: false,
  marginable: false, easy_to_borrow: true, maint_margin_pct: null, status: "active",
};

beforeEach(() => {
  fakeTimeScale.reset();
  vi.spyOn(globalThis, "fetch").mockImplementation((input) =>
    Promise.resolve(
      new Response(
        new URL(String(input)).pathname.endsWith("/bars") ? JSON.stringify({
          instrument_id: "btc", symbol: "BTC-USD", timeframe: "5m", source: "coinbase",
          errors: [],
          bars: [{ t: "2026-01-02T10:00:00Z", o: "1", h: "2", l: "0.5", c: "1.5", v: "3", n: 1 }],
        }) : "[]",
      ),
    ),
  );
});

afterEach(() => vi.restoreAllMocks());

describe("PriceChart jump to latest", () => {
  it("appears only when the newest candles are scrolled off-screen, and jumps back", async () => {
    const user = userEvent.setup();
    render(
      <QueryClientProvider client={new QueryClient()}>
        <ToastProvider>
          <AccountProvider>
            <PriceChart instrument={BTC} />
          </AccountProvider>
        </ToastProvider>
      </QueryClientProvider>,
    );
    await screen.findByRole("heading", { name: "BTC-USD" });
    expect(screen.queryByRole("button", { name: /latest/i })).toBeNull();

    act(() => fakeTimeScale.scrollTo(-1)); // newest candle just at the edge: no button
    expect(screen.queryByRole("button", { name: /latest/i })).toBeNull();

    act(() => fakeTimeScale.scrollTo(-48)); // scrolled four hours back on 5m bars
    const button = screen.getByRole("button", { name: /latest/i });

    await user.click(button);
    expect(fakeTimeScale.scrollToRealTime).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole("button", { name: /latest/i })).toBeNull();
  });
});
