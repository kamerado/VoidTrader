// One consistency check: what the live bot did against what its backtest would have done.

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { Link, useParams } from "react-router";
import { botKeys, bots, isActive, tone, usd, type Point, type Run } from "../backtest";
import { CompareChart, FillsCompareChart } from "../components/BacktestCharts";
import { CheckResultTag } from "../components/ConsistencyPanel";
import {
  bp,
  ROW_STATUS,
  sideFills,
  VERDICTS,
  type CheckReport,
  type CheckRow,
  type CheckSide,
} from "../livebots";

const MAX_ROWS = 500;

const when = (iso: string) =>
  new Date(iso).toLocaleString(undefined, { dateStyle: "short", timeStyle: "medium" });

const side = (s: CheckSide | null) => (s ? `${s.qty} @ ${s.price.toLocaleString()}` : "—");

function seconds(x: number | null): string {
  if (x == null) return "—";
  const a = Math.abs(x);
  const text =
    a < 120
      ? `${a.toFixed(0)} s`
      : a < 7200
        ? `${(a / 60).toFixed(0)} min`
        : `${(a / 3600).toFixed(1)} h`;
  return x < 0 ? `−${text}` : text;
}

const first = (points: Point[]) => points.find((p) => p[1] != null)?.[1] ?? 1;

export function ConsistencyPage() {
  const { botId = "", runId = "" } = useParams();
  const qc = useQueryClient();
  const run = useQuery({
    queryKey: botKeys.run(runId),
    queryFn: ({ signal }) => bots.run(runId, signal),
    refetchInterval: (q) => (q.state.data && isActive(q.state.data.status) ? 1_000 : false),
  });
  const report = useQuery({
    queryKey: botKeys.report(runId),
    queryFn: ({ signal }) => bots.report(runId, signal) as Promise<CheckReport>,
    enabled: run.data?.status === "done",
    staleTime: Infinity,
  });
  const cancel = useMutation({
    mutationFn: () => bots.cancelRun(runId),
    onSettled: () => qc.invalidateQueries({ queryKey: botKeys.run(runId) }),
  });

  const back = (
    <p className="muted small crumbs">
      <Link to={`/live/${botId}`}>← Live bot</Link>
    </p>
  );
  if (run.isPending) return <section className="page muted pad">Loading…</section>;
  if (run.isError)
    return (
      <section className="page pad">
        {back}
        <p className="error">Could not load the check: {String(run.error)}</p>
      </section>
    );
  const r = run.data;
  return (
    <section className="page consistency">
      <div className="page-head report-head">
        <div>
          {back}
          <h1>
            Backtest vs live <CheckResultTag run={r} />
          </h1>
          <p className="muted small">
            {r.class_name} · {when(r.settings.start)} – {when(r.settings.end)}
          </p>
        </div>
        <div className="editor-actions">
          {r.status === "done" && (
            <Link className="btn-ghost" to={`/bots/runs/${r.id}`}>
              Full replay report
            </Link>
          )}
          {isActive(r.status) && (
            <button className="btn-ghost" onClick={() => cancel.mutate()}>
              Cancel
            </button>
          )}
        </div>
      </div>
      {isActive(r.status) && (
        <div className="panel pad run-live">
          <p>
            {r.status === "queued"
              ? "Waiting for a free slot…"
              : r.message === "loading data"
                ? "Loading price data…"
                : `Replaying the period… ${Math.round(r.progress * 100)}%`}
          </p>
          <div className="alloc-bar">
            <span style={{ width: `${Math.round(r.progress * 100)}%` }} />
          </div>
        </div>
      )}
      {r.status === "failed" && (
        <div className="panel pad">
          <p className="error">
            The replay failed{r.error_line ? ` on line ${r.error_line}` : ""}.
          </p>
          <pre className="error-trace">{r.error}</pre>
        </div>
      )}
      {r.status === "canceled" && <div className="panel pad muted">This check was canceled.</div>}
      {report.error && <p className="error">{String(report.error)}</p>}
      {report.data && <CheckBody run={r} report={report.data} />}
    </section>
  );
}

function CheckBody({ run, report }: { run: Run; report: CheckReport }) {
  const c = report.consistency;
  const s = c.summary;
  const v = VERDICTS[c.verdict];
  const symbols = Object.keys(report.prices);
  const [symbol, setSymbol] = useState(symbols[0] ?? "");
  const [onlyDiffs, setOnlyDiffs] = useState(false);
  const rows = c.rows.filter((row) => !onlyDiffs || !row.ok);
  const live = sideFills(c.rows, "live").filter((f) => f.symbol === symbol);
  const backtest = sideFills(c.rows, "backtest").filter((f) => f.symbol === symbol);
  const curves =
    c.live_equity.length > 1
      ? [
          { name: "live", points: c.live_equity, start: first(c.live_equity) },
          { name: "backtest", points: report.equity, start: first(report.equity) },
        ]
      : null;

  return (
    <>
      <div className={`panel pad verdict verdict-${v.tone}`}>
        <h2>{v.label}</h2>
        <ul>
          {c.reasons.map((reason) => (
            <li key={reason}>{reason}</li>
          ))}
        </ul>
        {c.notes.length > 0 && (
          <ul className="muted small">
            {c.notes.map((note) => (
              <li key={note}>{note}</li>
            ))}
          </ul>
        )}
      </div>

      <div className="tiles">
        <div className="tile">
          <span className="muted small">Orders live / backtest</span>
          <b>
            {s.live_orders} / {s.backtest_orders}
          </b>
        </div>
        <div className="tile">
          <span className="muted small">Matched</span>
          <b>
            {s.matched}
            {s.match_rate != null && (
              <span className="small"> ({Math.round(s.match_rate * 100)}%)</span>
            )}
          </b>
        </div>
        <div className="tile" title="Positive: live fills were worse than the backtest's">
          <span className="muted small">Price difference (average)</span>
          <b className={tone(s.price_diff_bps.mean == null ? null : -s.price_diff_bps.mean)}>
            {bp(s.price_diff_bps.mean)}
          </b>
        </div>
        <div
          className="tile"
          title="Cash from the fills plus what they left held, at the same final prices"
        >
          <span className="muted small">P&amp;L live / backtest</span>
          <b>
            <span className={tone(s.live_pnl)}>{usd(s.live_pnl)}</span> /{" "}
            <span className={tone(s.backtest_pnl)}>{usd(s.backtest_pnl)}</span>
          </b>
        </div>
        <div className="tile">
          <span className="muted small">Fees live / backtest</span>
          <b>
            {usd(s.live_fees)} / {usd(s.backtest_fees)}
          </b>
        </div>
      </div>

      <div className="live-grid">
        {symbols.length > 0 && (
          <section className="panel">
            <header className="panel-head">
              <h2>Fills on the price</h2>
              {symbols.length > 1 && (
                <div className="seg" role="group" aria-label="Symbol">
                  {symbols.map((sym) => (
                    <button
                      key={sym}
                      className={sym === symbol ? "on" : ""}
                      onClick={() => setSymbol(sym)}
                    >
                      {sym}
                    </button>
                  ))}
                </div>
              )}
            </header>
            <FillsCompareChart
              candles={report.prices[symbol] ?? []}
              live={live}
              backtest={backtest}
            />
            <p className="muted small bt-note">
              Arrows: live fills. Dots: the backtest&apos;s. They should sit on the same candles.
            </p>
          </section>
        )}
        {curves && (
          <section className="panel">
            <header className="panel-head">
              <h2>Account value</h2>
              <span className="muted small">change since the start</span>
            </header>
            <CompareChart series={curves} />
          </section>
        )}
      </div>

      <section className="panel">
        <header className="panel-head">
          <h2>Orders side by side</h2>
          <label className="small">
            <input
              type="checkbox"
              checked={onlyDiffs}
              onChange={(e) => setOnlyDiffs(e.target.checked)}
            />{" "}
            Differences only
          </label>
        </header>
        {rows.length === 0 ? (
          <p className="empty-tab muted">
            {c.rows.length ? "No differences." : "No orders in this period."}
          </p>
        ) : (
          <table className="grid compact check-rows">
            <thead>
              <tr>
                <th>Time</th>
                <th>Order</th>
                <th>Tag</th>
                <th className="num">Live</th>
                <th className="num">Backtest</th>
                <th className="num">Later by</th>
                <th className="num" title="Positive: the live fill was worse">
                  Price diff.
                </th>
                <th>Result</th>
              </tr>
            </thead>
            <tbody>
              {rows.slice(0, MAX_ROWS).map((row, i) => (
                <Row key={i} row={row} tolerance={c.tolerance_bps} />
              ))}
            </tbody>
          </table>
        )}
        {rows.length > MAX_ROWS && (
          <p className="muted small bt-note">
            Showing the first {MAX_ROWS} of {rows.length}.
          </p>
        )}
      </section>
      <p className="muted small">
        Replay settings: {run.settings.spread_bps} bp spread, warm-up {c.warmup_bars} bars,
        tolerance {c.tolerance_bps} bp
        {c.initial_positions.length > 0 &&
          `, starting with ${c.initial_positions.map(([sym, q]) => `${Number(q)} ${sym}`).join(", ")}`}
        . Orders match when they have the same symbol and side and filled at most{" "}
        {seconds(c.window_s)} apart.
      </p>
    </>
  );
}

function Row({ row, tolerance }: { row: CheckRow; tolerance: number }) {
  const ts = (row.live ?? row.backtest)!.ts;
  const worse = row.price_diff_bps != null && row.price_diff_bps > tolerance;
  const qtyOff = row.qty_diff_pct != null && Math.abs(row.qty_diff_pct) > 1;
  return (
    <tr className={row.ok ? "" : "check-diff"}>
      <td className="small">{when(ts)}</td>
      <td>
        <span className={row.side === "buy" ? "up" : "down"}>{row.side}</span> {row.symbol}
      </td>
      <td className="small muted">{row.tag ?? ""}</td>
      <td className={`num ${qtyOff ? "down" : ""}`}>{side(row.live)}</td>
      <td className="num">{side(row.backtest)}</td>
      <td className="num small">{seconds(row.time_diff_s)}</td>
      <td className={`num ${worse ? "down" : ""}`}>{bp(row.price_diff_bps)}</td>
      <td>
        <span className={`tag check-${row.status}`}>{ROW_STATUS[row.status]}</span>
      </td>
    </tr>
  );
}
