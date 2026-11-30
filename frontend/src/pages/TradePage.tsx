import { useQuery } from "@tanstack/react-query";
import { useEffect, useRef, useState, type PointerEvent as ReactPointerEvent } from "react";
import { useParams } from "react-router";
import { api } from "../api";
import { AccountPanel } from "../components/AccountPanel";
import { OrderTicket, TICKET_SIDE_EVENT } from "../components/OrderTicket";
import { PriceChart } from "../components/PriceChart";
import { useWatchlists, WatchlistPanel } from "../components/WatchlistPanel";

const PANEL_KEY = "vt.panel.height";

function usePanelHeight(): [number, (h: number) => void] {
  const [h, setH] = useState(() => {
    try {
      return Number(localStorage.getItem(PANEL_KEY)) || 260;
    } catch {
      return 260;
    }
  });
  const set = (v: number) => {
    setH(v);
    try {
      localStorage.setItem(PANEL_KEY, String(Math.round(v)));
    } catch {
      // ignore
    }
  };
  return [h, set];
}

/** B / S switch the ticket side; "/" jumps to symbol search. Ignored while typing. */
function useTradingShortcuts() {
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      const t = e.target as HTMLElement | null;
      if (e.ctrlKey || e.metaKey || e.altKey) return;
      if (t && (t.isContentEditable || ["INPUT", "TEXTAREA", "SELECT"].includes(t.tagName))) return;
      const key = e.key.toLowerCase();
      if (key === "b" || key === "s") {
        window.dispatchEvent(
          new CustomEvent(TICKET_SIDE_EVENT, { detail: key === "b" ? "buy" : "sell" }),
        );
      } else if (key === "/") {
        e.preventDefault();
        document.querySelector<HTMLInputElement>(".watchlist .symbol-search input")?.focus();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);
}

export function TradePage() {
  const { instrumentId } = useParams();
  const { data: lists } = useWatchlists();
  const id = instrumentId ?? lists?.[0]?.items[0]?.instrument.id;
  const { data: instrument, isError } = useQuery({
    queryKey: ["instrument", id],
    queryFn: ({ signal }) => api.instrument(id!, signal),
    enabled: !!id,
    staleTime: Infinity,
  });
  const [panelHeight, setPanelHeight] = usePanelHeight();
  const mainRef = useRef<HTMLDivElement>(null);
  useTradingShortcuts();

  const startResize = (e: ReactPointerEvent) => {
    const main = mainRef.current;
    if (!main) return;
    const bottom = main.getBoundingClientRect().bottom;
    const max = main.clientHeight - 200;
    const move = (ev: PointerEvent) =>
      setPanelHeight(Math.min(max, Math.max(120, bottom - ev.clientY)));
    const up = () => {
      window.removeEventListener("pointermove", move);
      window.removeEventListener("pointerup", up);
    };
    window.addEventListener("pointermove", move);
    window.addEventListener("pointerup", up);
    e.preventDefault();
  };

  return (
    <div className="trade-layout">
      <div
        className="trade-main"
        ref={mainRef}
        style={{ ["--panel-h" as string]: `${panelHeight}px` }}
      >
        <div className="chart-area">
          {instrument ? (
            <PriceChart key={instrument.id} instrument={instrument} />
          ) : (
            <section className="panel chart-panel chart-placeholder muted">
              {isError
                ? "Instrument not found."
                : id
                  ? "Loading…"
                  : "Pick a symbol from your watchlist, or search for one."}
            </section>
          )}
        </div>
        <div
          className="splitter"
          role="separator"
          aria-orientation="horizontal"
          aria-label="Resize panels"
          onPointerDown={startResize}
        />
        <AccountPanel />
      </div>
      <div className="trade-side">
        {instrument && <OrderTicket key={instrument.id} instrument={instrument} />}
        <WatchlistPanel activeId={id} />
      </div>
    </div>
  );
}
