import { useQuery } from "@tanstack/react-query";
import { useParams } from "react-router";
import { api } from "../api";
import { PriceChart } from "../components/PriceChart";
import { useWatchlists, WatchlistPanel } from "../components/WatchlistPanel";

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

  return (
    <div className="trade-layout">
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
      <WatchlistPanel activeId={id} />
    </div>
  );
}
