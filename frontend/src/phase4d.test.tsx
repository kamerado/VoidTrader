import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { broker, type Account, type CorporateAction, type Instrument } from "./api";
import { liveSummary } from "./components/AccountPanel";
import { CorporateEvents } from "./components/CorporateEvents";

const AAPL = {
  id: "aapl", symbol: "AAPL", name: "Apple Inc.", asset_class: "equity", exchange_code: "XNAS",
  currency: "USD", base_currency: null, tick_size: "0.01", lot_size: "1", min_qty: "1",
  multiplier: "1", shortable: true, marginable: true, easy_to_borrow: true,
  maint_margin_pct: null, status: "active",
} satisfies Instrument; // prettier-ignore

describe("corporate actions", () => {
  it("counts unpaid dividends towards equity", () => {
    const account = {
      cash: "1000",
      dividends_receivable: "25",
      capital: "1000",
      equity: "1025",
      day_pnl: null,
    } as Account;
    const s = liveSummary(account, []);
    expect(s.receivable).toBe(25);
    expect(s.equity).toBe(1025);
    expect(s.total).toBe(25);
  });

  it("shows upcoming events in the ticket", async () => {
    const actions: CorporateAction[] = [
      {
        id: "d1", type: "cash_dividend", symbol: "AAPL", description: "Dividend $0.25/share",
        effective_date: "2026-12-09", record_date: null, payable_date: "2026-12-15",
        rate: null, cash: "0.25", new_symbol: null, special: false, status: "pending", note: null,
      },
      {
        id: "s1", type: "forward_split", symbol: "AAPL", description: "4-for-1 split",
        effective_date: "2026-11-02", record_date: null, payable_date: null, rate: "4",
        cash: null, new_symbol: null, special: false, status: "applied", note: null,
      },
    ]; // prettier-ignore
    vi.spyOn(broker, "instrumentActions").mockResolvedValue(actions);
    render(
      <QueryClientProvider client={new QueryClient()}>
        <CorporateEvents instrument={AAPL} />
      </QueryClientProvider>,
    );
    const item = await screen.findByText(/Dividend \$0.25\/share/);
    expect(item.textContent).toMatch(/Ex-dividend .*Dec.* 9: Dividend \$0\.25\/share, paid .*15/);
    expect(screen.queryByText(/4-for-1 split/)).toBeNull(); // already applied
  });
});
