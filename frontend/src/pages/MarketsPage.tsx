import { keepPreviousData, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { useNavigate } from "react-router";
import { api, type AssetClass } from "../api";
import { useWatchlists } from "../components/WatchlistPanel";
import { ASSET_CLASS_LABEL } from "../format";
import { useDebounced } from "../useDebounced";

const FILTERS: { value: AssetClass | ""; label: string }[] = [
  { value: "", label: "All" },
  { value: "equity", label: "Stocks" },
  { value: "etf", label: "ETFs" },
  { value: "crypto", label: "Crypto" },
];

export function MarketsPage() {
  const [query, setQuery] = useState("");
  const [assetClass, setAssetClass] = useState<AssetClass | "">("");
  const q = useDebounced(query.trim());

  const { data, isFetching, isError, error } = useQuery({
    queryKey: ["instruments", q, assetClass],
    queryFn: ({ signal }) =>
      api.searchInstruments({ q, asset_class: assetClass, limit: 100 }, signal),
    placeholderData: keepPreviousData,
  });

  const navigate = useNavigate();
  const qc = useQueryClient();
  const { data: lists } = useWatchlists();
  const wl = lists?.[0];
  const watched = new Set(wl?.items.map((x) => x.instrument.id));
  const add = useMutation({
    mutationFn: (id: string) => api.addToWatchlist(wl!.id, id),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["watchlists"] }),
  });

  return (
    <section className="page">
      <div className="page-head">
        <h1>Markets</h1>
        <p className="muted">
          Search every listed instrument. Click a row to open its chart; ☆ adds it to your
          watchlist.
        </p>
      </div>

      <div className="toolbar">
        <input
          className="search"
          type="search"
          placeholder="Search symbol or name — e.g. AAPL, bitcoin, s&p"
          aria-label="Search instruments"
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          autoFocus
        />
        <div className="chips" role="group" aria-label="Asset class">
          {FILTERS.map((f) => (
            <button
              key={f.label}
              className={`chip ${assetClass === f.value ? "chip-on" : ""}`}
              aria-pressed={assetClass === f.value}
              onClick={() => setAssetClass(f.value)}
            >
              {f.label}
            </button>
          ))}
        </div>
        {isFetching && <span className="muted small">Searching…</span>}
      </div>

      {isError ? (
        <p className="error">Search failed: {(error as Error).message}</p>
      ) : (
        <div className="panel table-wrap">
          <table className="grid">
            <thead>
              <tr>
                <th>Symbol</th>
                <th>Name</th>
                <th>Type</th>
                <th>Exchange</th>
                <th>Ccy</th>
                <th className="num">Tick</th>
                <th className="num">Lot</th>
                <th />
              </tr>
            </thead>
            <tbody>
              {data?.map((i) => (
                <tr key={i.id} className="clickable" onClick={() => navigate(`/trade/${i.id}`)}>
                  <td className="sym">{i.symbol}</td>
                  <td className="name">{i.name}</td>
                  <td>
                    <span className={`tag tag-${i.asset_class}`}>
                      {ASSET_CLASS_LABEL[i.asset_class]}
                    </span>
                  </td>
                  <td>{i.exchange_code}</td>
                  <td>{i.currency}</td>
                  <td className="num">{i.tick_size}</td>
                  <td className="num">{i.lot_size}</td>
                  <td className="row-action always">
                    <button
                      type="button"
                      className={`icon-btn star ${watched.has(i.id) ? "on" : ""}`}
                      aria-label={
                        watched.has(i.id) ? `${i.symbol} is on your watchlist` : `Watch ${i.symbol}`
                      }
                      title={watched.has(i.id) ? "On your watchlist" : "Add to watchlist"}
                      disabled={!wl || watched.has(i.id)}
                      onClick={(e) => {
                        e.stopPropagation();
                        add.mutate(i.id);
                      }}
                    >
                      {watched.has(i.id) ? "★" : "☆"}
                    </button>
                  </td>
                </tr>
              ))}
              {data?.length === 0 && (
                <tr>
                  <td colSpan={8} className="empty">
                    No instruments match “{q}”.
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}
