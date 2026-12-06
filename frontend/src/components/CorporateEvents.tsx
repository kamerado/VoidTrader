import { useQuery } from "@tanstack/react-query";
import { broker, type CorporateAction, type Instrument } from "../api";

const HELP: Partial<Record<CorporateAction["type"], string>> = {
  cash_dividend:
    "Hold the shares before the ex-date's open to get the dividend (shorts owe it). " +
    "The price usually drops by about the dividend on the ex-date. " +
    "Working buy limits and sell stops are lowered by the dividend that morning.",
  forward_split:
    "Your shares multiply and the price divides; the value stays the same. " +
    "Working orders are adjusted (more shares, lower prices).",
  reverse_split:
    "Shares are combined and the price multiplies. Fractional shares are paid out in cash, " +
    "and working orders are canceled.",
  stock_dividend: "Extra shares instead of cash; fractions are paid out in cash.",
  name_change: "The ticker changes; your position moves with it.",
  cash_merger: "The company is bought out: positions are closed at the deal price.",
  stock_merger: "Shares are exchanged for the acquirer's shares; the cost basis carries over.",
  stock_and_cash_merger: "Shares are exchanged for the acquirer's shares plus cash.",
  spin_off: "Holders receive shares of a new company; the cost basis is split between the two.",
  worthless_removal: "The stock is delisted with no value.",
};

const day = (d: string) =>
  new Date(`${d}T12:00:00`).toLocaleDateString(undefined, { month: "short", day: "numeric" });

/** Announced splits, dividends, mergers … for a stock (shown in the order ticket). */
export function CorporateEvents({ instrument }: { instrument: Instrument }) {
  const { data } = useQuery({
    queryKey: ["instrument-actions", instrument.id],
    queryFn: ({ signal }) => broker.instrumentActions(instrument.id, signal),
    staleTime: 10 * 60_000,
    enabled: instrument.asset_class !== "crypto",
  });
  const upcoming = (data ?? []).filter((a) => a.status === "pending").slice(0, 2);
  if (!upcoming.length) return null;
  return (
    <ul className="corp-events" aria-label="Upcoming corporate actions">
      {upcoming.map((a) => (
        <li key={a.id} title={HELP[a.type]}>
          <b>
            {a.type === "cash_dividend"
              ? `Ex-dividend ${day(a.effective_date)}`
              : day(a.effective_date)}
          </b>
          {": "}
          {a.description}
          {a.type === "cash_dividend" && a.payable_date && `, paid ${day(a.payable_date)}`}
        </li>
      ))}
    </ul>
  );
}
