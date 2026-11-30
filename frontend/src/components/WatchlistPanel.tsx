import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { useNavigate } from "react-router";
import { api, type Instrument, type Watchlist } from "../api";
import { changePct, formatDecimal, formatPct } from "../format";
import { useFeedStatuses, useQuote } from "../hooks";
import { SymbolSearch } from "./SymbolSearch";

export function useWatchlists() {
  return useQuery({ queryKey: ["watchlists"], queryFn: ({ signal }) => api.watchlists(signal) });
}

function WatchRow({
  inst,
  active,
  onOpen,
  onRemove,
}: {
  inst: Instrument;
  active: boolean;
  onOpen: () => void;
  onRemove: () => void;
}) {
  const q = useQuote(inst.id);
  const statuses = useFeedStatuses();
  const last = q?.last ?? null;

  // Tick direction vs the previous last price ("storing information from previous renders").
  const [prev, setPrev] = useState(last);
  const [tick, setTick] = useState<"up" | "down" | null>(null);
  if (last !== prev) {
    setPrev(last);
    if (last && prev) setTick(Number(last) > Number(prev) ? "up" : Number(last) < Number(prev) ? "down" : tick);
  }

  const pct = changePct(last, q?.ref_price);
  const live = q ? statuses[q.source]?.state === "connected" : false;
  const title = !q
    ? inst.asset_class === "crypto"
      ? "Waiting for data…"
      : "No data — US stock data needs Alpaca API keys (see README)"
    : live
      ? undefined
      : "Feed not connected — prices may be stale";

  return (
    <tr className={`${active ? "active" : ""} ${q && !live ? "stale" : ""}`} onClick={onOpen} title={title}>
      <td className="sym">{inst.symbol}</td>
      {/* Re-keyed only when the price changes, so the flash marks real ticks. */}
      <td key={last ?? "none"} className={`num ${tick ? `flash-${tick}` : ""}`}>
        {formatDecimal(last)}
      </td>
      <td className={`num ${pct === null ? "" : pct >= 0 ? "up" : "down"}`}>{formatPct(pct)}</td>
      <td className="num wl-wide">{formatDecimal(q?.bid)}</td>
      <td className="num wl-wide">{formatDecimal(q?.ask)}</td>
      <td className="row-action">
        <button
          type="button"
          className="icon-btn"
          aria-label={`Remove ${inst.symbol}`}
          onClick={(e) => {
            e.stopPropagation();
            onRemove();
          }}
        >
          ×
        </button>
      </td>
    </tr>
  );
}

export function WatchlistPanel({ activeId }: { activeId?: string }) {
  const qc = useQueryClient();
  const navigate = useNavigate();
  const { data: lists, isError } = useWatchlists();
  const [selected, setSelected] = useState<string | undefined>();
  const wl = lists?.find((w) => w.id === selected) ?? lists?.[0];

  const replace = (updated: Watchlist) =>
    qc.setQueryData<Watchlist[]>(["watchlists"], (old) =>
      old?.map((w) => (w.id === updated.id ? updated : w)),
    );
  const add = useMutation({
    mutationFn: (inst: Instrument) => api.addToWatchlist(wl!.id, inst.id),
    onSuccess: replace,
  });
  const remove = useMutation({
    mutationFn: (id: string) => api.removeFromWatchlist(wl!.id, id),
    onSuccess: replace,
  });
  const create = useMutation({
    mutationFn: () => api.createWatchlist("Main"),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["watchlists"] }),
  });

  return (
    <aside className="panel watchlist">
      <div className="panel-head">
        {lists && lists.length > 1 ? (
          <select value={wl?.id} onChange={(e) => setSelected(e.target.value)} aria-label="Watchlist">
            {lists.map((w) => (
              <option key={w.id} value={w.id}>
                {w.name}
              </option>
            ))}
          </select>
        ) : (
          <h2>{wl?.name ?? "Watchlist"}</h2>
        )}
      </div>
      {wl ? (
        <>
          <div className="panel-tools">
            <SymbolSearch
              onPick={(inst) => {
                add.mutate(inst);
                navigate(`/trade/${inst.id}`);
              }}
            />
          </div>
          <div className="table-wrap">
            <table className="grid compact">
              <thead>
                <tr>
                  <th>Symbol</th>
                  <th className="num">Last</th>
                  <th className="num">Chg</th>
                  <th className="num wl-wide">Bid</th>
                  <th className="num wl-wide">Ask</th>
                  <th />
                </tr>
              </thead>
              <tbody>
                {wl.items.map(({ instrument }) => (
                  <WatchRow
                    key={instrument.id}
                    inst={instrument}
                    active={instrument.id === activeId}
                    onOpen={() => navigate(`/trade/${instrument.id}`)}
                    onRemove={() => remove.mutate(instrument.id)}
                  />
                ))}
                {wl.items.length === 0 && (
                  <tr>
                    <td colSpan={6} className="empty">
                      Empty. Search above to add symbols.
                    </td>
                  </tr>
                )}
              </tbody>
            </table>
          </div>
        </>
      ) : isError ? (
        <p className="error pad">Could not load watchlists.</p>
      ) : lists ? (
        <div className="pad">
          <button className="btn-primary" onClick={() => create.mutate()}>
            Create a watchlist
          </button>
        </div>
      ) : (
        <p className="muted pad">Loading…</p>
      )}
    </aside>
  );
}
