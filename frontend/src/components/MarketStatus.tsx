import { useQuery } from "@tanstack/react-query";
import { market, type Instrument, type MarketSession } from "../api";

/** Polls the instrument's market session (US stocks: NYSE calendar; crypto: 24/7). */
export function useMarketSession(instrument: Instrument | undefined) {
  return useQuery({
    queryKey: ["session", instrument?.id],
    queryFn: ({ signal }) => market.session(instrument!.id, signal),
    enabled: !!instrument,
    refetchInterval: 30_000,
  });
}

const etTime = (iso: string) =>
  new Date(iso).toLocaleTimeString("en-US", {
    timeZone: "America/New_York",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  });

const etDay = (iso: string) =>
  new Date(iso).toLocaleDateString("en-US", { timeZone: "America/New_York", weekday: "short" });

const isToday = (iso: string) =>
  new Date(iso).toLocaleDateString("en-US", { timeZone: "America/New_York" }) ===
  new Date().toLocaleDateString("en-US", { timeZone: "America/New_York" });

/** "Open · closes 16:00 ET", "Pre-market · opens 09:30 ET", "Closed (Thanksgiving Day) · opens Fri 09:30 ET". */
export function describeSession(s: MarketSession): { label: string; detail: string; tone: string } {
  if (s.calendar === "24/7")
    return { label: "24/7", detail: "Crypto trades around the clock", tone: "ok" };
  const opens = s.next_open
    ? `opens ${isToday(s.next_open) ? "" : `${etDay(s.next_open)} `}${etTime(s.next_open)} ET`
    : "";
  switch (s.state) {
    case "regular":
      return {
        label: "Market open",
        detail: `closes ${s.next_close ? etTime(s.next_close) : ""} ET${s.early_close ? " (early close)" : ""}`,
        tone: "ok",
      };
    case "pre":
      return { label: "Pre-market", detail: `${opens} · extended-hours orders only`, tone: "warn" };
    case "post":
      return {
        label: "After hours",
        detail: `until 20:00 ET · extended-hours orders only · next ${opens}`,
        tone: "warn",
      };
    default:
      return {
        label: s.holiday ? `Closed — ${s.holiday}` : "Market closed",
        detail: opens,
        tone: "off",
      };
  }
}

export function MarketStatus({
  instrument,
  compact = false,
}: {
  instrument: Instrument;
  /** Label only (details in the tooltip), for narrow places like the ticket. */
  compact?: boolean;
}) {
  const { data } = useMarketSession(instrument);
  if (!data) return null;
  const d = describeSession(data);
  return (
    <span className={`market-status tone-${d.tone}`} title={d.detail}>
      <span className="dot" /> {d.label}
      {!compact && data.calendar !== "24/7" && <span className="muted small"> · {d.detail}</span>}
    </span>
  );
}
