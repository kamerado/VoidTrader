import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { Link, useNavigate, useParams } from "react-router";
import { ApiError } from "../api";
import {
  botKeys,
  bots,
  duration,
  heat,
  isActive,
  monthlyGrid,
  MONTHS,
  num,
  pct,
  runLabel,
  share,
  tone,
  usd,
  type Report,
  type Run,
} from "../backtest";
import { EquityChart, PlotsChart, PriceChart } from "../components/BacktestCharts";
import { RunLiveDialog } from "../components/RunLiveDialog";
import { OptimizationResults } from "./OptimizationReport";
import { useToast } from "../toast";

type Fmt = "pct" | "share" | "num" | "usd" | "int" | "days" | "hours";

/** Every metric in the report, in reading order: [key, label, format, explanation]. */
export const METRICS: [string, string, Fmt, string][] = [
  ["total_return", "Total return", "pct", "Gain or loss over the whole period"],
  [
    "cagr",
    "CAGR",
    "pct",
    "Compound annual growth rate: the yearly return that adds up to the total",
  ],
  ["benchmark_return", "Benchmark return", "pct", "What buying and holding the benchmark returned"],
  ["end_value", "End value", "usd", "Account value at the end"],
  ["volatility", "Volatility", "share", "How much daily returns swing, annualized"],
  ["sharpe", "Sharpe ratio", "num", "Return per unit of volatility (above 1 is good)"],
  ["sortino", "Sortino ratio", "num", "Like Sharpe, but only counts downside swings"],
  ["calmar", "Calmar ratio", "num", "CAGR divided by the worst drawdown"],
  ["max_drawdown", "Max drawdown", "pct", "Largest fall from a peak"],
  ["max_drawdown_days", "Longest drawdown", "days", "Longest time spent below a previous peak"],
  ["best_day", "Best day", "pct", ""],
  ["worst_day", "Worst day", "pct", ""],
  ["trades", "Trades", "int", "Closed round trips (flat → position → flat)"],
  ["open_trades", "Open at end", "int", "Trades still open when the backtest ended"],
  ["win_rate", "Win rate", "share", "Share of closed trades that made money"],
  ["profit_factor", "Profit factor", "num", "Gross profit ÷ gross loss (above 1 is profitable)"],
  ["avg_win", "Average win", "usd", ""],
  ["avg_loss", "Average loss", "usd", ""],
  ["largest_win", "Largest win", "usd", ""],
  ["largest_loss", "Largest loss", "usd", ""],
  ["expectancy", "Expectancy", "usd", "Average profit per trade"],
  ["avg_holding_hours", "Average holding time", "hours", ""],
  ["time_in_market", "Time in market", "share", "Share of the time a position was open"],
  ["avg_exposure", "Average exposure", "share", "Average share of equity invested"],
  ["traded_value", "Traded value", "usd", "Total value of all fills"],
  ["turnover", "Turnover", "num", "Traded value ÷ average equity, per year"],
  ["fees", "Fees", "usd", "Commissions paid"],
  ["orders", "Orders", "int", ""],
  ["rejected_orders", "Rejected orders", "int", "Orders the simulated broker refused"],
  ["benchmark_cagr", "Benchmark CAGR", "pct", ""],
  ["benchmark_max_drawdown", "Benchmark max drawdown", "pct", ""],
  ["alpha", "Alpha", "pct", "Yearly return not explained by following the benchmark"],
  ["beta", "Beta", "num", "How strongly the strategy moves with the benchmark"],
  ["correlation", "Correlation", "num", "−1 to 1: how alike the daily moves are"],
];

export function formatMetric(v: unknown, f: Fmt): string {
  if (typeof v !== "number") return "—";
  switch (f) {
    case "pct":
      return pct(v);
    case "share":
      return share(v);
    case "usd":
      return usd(v);
    case "int":
      return String(v);
    case "days":
      return `${v.toFixed(0)} d`;
    case "hours":
      return v < 48 ? `${v.toFixed(1)} h` : `${(v / 24).toFixed(1)} d`;
    default:
      return num(v);
  }
}

const HEADLINE = [
  "total_return",
  "cagr",
  "sharpe",
  "max_drawdown",
  "trades",
  "win_rate",
  "profit_factor",
  "end_value",
];

export function BacktestReportPage() {
  const { runId = "" } = useParams();
  const run = useQuery({
    queryKey: botKeys.run(runId),
    queryFn: ({ signal }) => bots.run(runId, signal),
    refetchInterval: (q) => (q.state.data && isActive(q.state.data.status) ? 1000 : false),
  });
  if (run.isPending) return <section className="page muted">Loading…</section>;
  if (run.error)
    return (
      <section className="page">
        <p className="error">
          {run.error instanceof ApiError ? run.error.message : String(run.error)}
        </p>
        <Link to="/bots">Back to Bots</Link>
      </section>
    );
  return <RunView run={run.data} />;
}

function RunView({ run }: { run: Run }) {
  const qc = useQueryClient();
  const notify = useToast();
  const navigate = useNavigate();
  const report = useQuery({
    queryKey: botKeys.report(run.id),
    queryFn: ({ signal }) => bots.report(run.id, signal),
    enabled: run.status === "done" && run.kind !== "optimize",
    staleTime: Infinity,
  });
  const cancel = useMutation({
    mutationFn: () => bots.cancelRun(run.id),
    onSettled: () => qc.invalidateQueries({ queryKey: botKeys.run(run.id) }),
  });
  const remove = useMutation({
    mutationFn: () => bots.deleteRun(run.id),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["backtests"] });
      void navigate(back);
    },
    onError: (e) => notify("error", "Could not delete", String(e)),
  });
  const optimizing = run.kind === "optimize";
  const replay = run.kind === "replay";
  const back =
    replay && run.bot_id
      ? `/live/${run.bot_id}`
      : run.strategy_id
        ? `/bots/${run.strategy_id}`
        : "/bots";
  const [goLive, setGoLive] = useState(false);
  const what = optimizing ? "optimisation" : "backtest";
  const editLink = run.strategy_id
    ? `/bots/${run.strategy_id}${run.error_line ? `?line=${run.error_line}` : ""}`
    : null;

  return (
    <section className="page report">
      <div className="page-head report-head">
        <div>
          <p className="muted small crumbs">
            {replay && run.bot_id ? (
              <Link to={`/live/${run.bot_id}/checks/${run.id}`}>← Backtest vs live</Link>
            ) : (
              <Link to={back}>← {run.strategy_name}</Link>
            )}
          </p>
          <h1>
            {run.class_name ?? run.strategy_name}
            {optimizing && <span className="muted"> optimisation</span>}
            {replay && <span className="muted"> replay of the live bot</span>}{" "}
            <span className={`tag run-${run.status}`}>{run.status}</span>
          </h1>
          <p className="muted small">
            {runLabel(run)} · {usd(Number(run.settings.cash))}{" "}
            {run.settings.margin ? "margin" : "cash"} account · ran{" "}
            {duration(run.started_at, run.finished_at)}
          </p>
        </div>
        <div className="editor-actions">
          {run.status === "done" && !optimizing && !replay && (
            <button className="btn-primary" onClick={() => setGoLive(true)}>
              Run live on paper
            </button>
          )}
          {editLink && (
            <Link className="btn-ghost" to={editLink}>
              Edit strategy
            </Link>
          )}
          {isActive(run.status) ? (
            <button className="btn-ghost" onClick={() => cancel.mutate()}>
              Cancel
            </button>
          ) : (
            <button
              className="btn-ghost"
              onClick={() => {
                if (window.confirm(`Delete this ${what} and its report?`)) remove.mutate();
              }}
            >
              Delete
            </button>
          )}
        </div>
      </div>

      {goLive && (
        <RunLiveDialog
          source={{
            kind: "run",
            runId: run.id,
            className: run.class_name,
            params: run.params,
            warmup: run.settings.warmup_bars,
          }}
          defaultName={`${run.class_name ?? run.strategy_name} live`}
          onClose={() => setGoLive(false)}
        />
      )}
      {isActive(run.status) && (
        <div className="panel pad run-live">
          <p>
            {run.status === "queued"
              ? "Waiting for a free slot…"
              : run.message === "loading data"
                ? "Loading price data (the first run of a period downloads it)…"
                : optimizing
                  ? `Optimising… ${Math.round(run.progress * 100)}%${run.message ? ` · ${run.message}` : ""}`
                  : `Replaying bars… ${Math.round(run.progress * 100)}%`}
          </p>
          <div className="alloc-bar">
            <span style={{ width: `${Math.round(run.progress * 100)}%` }} />
          </div>
        </div>
      )}
      {run.status === "failed" && (
        <div className="panel pad">
          <p className="error">
            The {what} failed{run.error_line ? ` on line ${run.error_line}` : ""}.
          </p>
          <pre className="error-trace">{run.error}</pre>
          {editLink && <Link to={editLink}>Show it in the editor</Link>}
        </div>
      )}
      {run.status === "canceled" && (
        <div className="panel pad muted">This {what} was canceled.</div>
      )}
      {run.status === "done" && report.isPending && <p className="muted">Loading the report…</p>}
      {report.error && <p className="error">{String(report.error)}</p>}
      {optimizing && <OptimizationResults run={run} />}
      {report.data && !optimizing && <ReportBody report={report.data} />}
    </section>
  );
}

function ReportBody({ report }: { report: Report }) {
  const m = report.metrics;
  const bench = report.settings.benchmark;
  return (
    <>
      {report.warnings.length > 0 && (
        <ul className="warnings">
          {report.warnings.map((w) => (
            <li key={w}>{w}</li>
          ))}
        </ul>
      )}
      <div className="cards report-cards">
        {HEADLINE.map((k) => {
          const [, label, fmt, help] = METRICS.find((x) => x[0] === k)!;
          const v = m[k];
          const colored = k === "total_return" || k === "cagr";
          return (
            <div key={k} className="panel card" title={help}>
              <span className="muted small">{label}</span>
              <b className={colored && typeof v === "number" ? tone(v) : ""}>
                {formatMetric(v, fmt)}
              </b>
              {k === "total_return" && typeof m.benchmark_return === "number" && (
                <span className="muted small">
                  {String(bench)} {pct(m.benchmark_return)}
                </span>
              )}
            </div>
          );
        })}
      </div>

      <section className="panel">
        <header className="panel-head">
          <h2>Equity{report.benchmark_equity.length ? ` vs ${String(bench)}` : ""} and drawdown</h2>
          <span className="muted small legend">
            <i className="swatch" style={{ background: "#4f8cff" }} /> strategy
            {report.benchmark_equity.length > 0 && (
              <>
                <i className="swatch" style={{ background: "#7d8696" }} /> {String(bench)} (same
                starting cash)
              </>
            )}
          </span>
        </header>
        <EquityChart report={report} />
      </section>

      <PriceChart report={report} />

      {Object.keys(report.plots).length > 0 && (
        <section className="panel">
          <header className="panel-head">
            <h2>Plots</h2>
            <span className="muted small">
              values recorded with <code>self.plot()</code>
            </span>
          </header>
          <PlotsChart plots={report.plots} />
        </section>
      )}

      <div className="report-grid">
        <MonthlyReturns report={report} />
        <MetricsTable report={report} />
      </div>

      <TradesTable report={report} />
      {report.final_positions.length > 0 && <Positions report={report} />}
      <Logs report={report} />
      <p className="muted small">
        {report.run.bars.toLocaleString()} bars, {report.run.ticks.toLocaleString()} simulated
        ticks, {report.run.seconds.toFixed(1)}s.
      </p>
    </>
  );
}

function MonthlyReturns({ report }: { report: Report }) {
  const rows = monthlyGrid(report.monthly_returns, report.yearly_returns);
  return (
    <section className="panel">
      <header className="panel-head">
        <h2>Monthly returns</h2>
      </header>
      <div className="table-wrap">
        <table className="heatmap">
          <thead>
            <tr>
              <th />
              {MONTHS.map((mo) => (
                <th key={mo}>{mo}</th>
              ))}
              <th>Year</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((r) => (
              <tr key={r.year}>
                <th>{r.year}</th>
                {r.months.map((v, i) => (
                  <td key={i} style={{ background: heat(v) }}>
                    {v === null ? "" : (v * 100).toFixed(1)}
                  </td>
                ))}
                <td className="year" style={{ background: heat(r.total) }}>
                  {r.total === null ? "" : (r.total * 100).toFixed(1)}
                </td>
              </tr>
            ))}
            {rows.length === 0 && (
              <tr>
                <td colSpan={14} className="muted">
                  Not enough history.
                </td>
              </tr>
            )}
          </tbody>
        </table>
      </div>
      <p className="muted small bt-note">Percent change of the account in each month.</p>
    </section>
  );
}

function MetricsTable({ report }: { report: Report }) {
  return (
    <section className="panel">
      <header className="panel-head">
        <h2>All metrics</h2>
      </header>
      <dl className="metric-list">
        {METRICS.filter(([k]) => k in report.metrics).map(([k, label, fmt, help]) => (
          <div key={k} title={help || undefined}>
            <dt>{label}</dt>
            <dd>{formatMetric(report.metrics[k], fmt)}</dd>
          </div>
        ))}
      </dl>
    </section>
  );
}

const TRADE_PAGE = 200;

function TradesTable({ report }: { report: Report }) {
  const [shown, setShown] = useState(TRADE_PAGE);
  const trades = report.trades;
  return (
    <section className="panel">
      <header className="panel-head">
        <h2>Trades ({trades.length})</h2>
      </header>
      <div className="table-wrap trades-wrap">
        <table className="grid">
          <thead>
            <tr>
              <th>Symbol</th>
              <th>Side</th>
              <th>Entry</th>
              <th className="num">Price</th>
              <th>Exit</th>
              <th className="num">Price</th>
              <th className="num">Qty</th>
              <th className="num">P&amp;L</th>
              <th className="num">Return</th>
              <th className="num">Held</th>
              <th>Tags</th>
            </tr>
          </thead>
          <tbody>
            {trades.slice(0, shown).map((t, i) => (
              <tr key={i}>
                <td className="sym">{t.symbol}</td>
                <td className={t.direction === "long" ? "up" : "down"}>{t.direction}</td>
                <td>{new Date(t.entry_ts).toLocaleString()}</td>
                <td className="num">{t.entry_price.toFixed(2)}</td>
                <td>
                  {t.exit_ts ? new Date(t.exit_ts).toLocaleString() : <i className="muted">open</i>}
                </td>
                <td className="num">{t.exit_price?.toFixed(2) ?? "—"}</td>
                <td className="num">{+t.qty.toFixed(6)}</td>
                <td className={`num ${tone(t.pnl)}`}>{usd(t.pnl)}</td>
                <td className={`num ${tone(t.return_pct)}`}>
                  {t.return_pct === null ? "—" : pct(t.return_pct / 100)}
                </td>
                <td className="num">{duration(t.entry_ts, t.exit_ts)}</td>
                <td className="muted small">{t.tags.join(", ")}</td>
              </tr>
            ))}
            {trades.length === 0 && (
              <tr>
                <td colSpan={11} className="empty">
                  The strategy made no trades.
                </td>
              </tr>
            )}
          </tbody>
        </table>
      </div>
      {trades.length > shown && (
        <button className="link-btn more" onClick={() => setShown((n) => n + TRADE_PAGE * 5)}>
          Show more ({trades.length - shown} left)
        </button>
      )}
    </section>
  );
}

function Positions({ report }: { report: Report }) {
  return (
    <section className="panel">
      <header className="panel-head">
        <h2>Open at the end</h2>
      </header>
      <div className="table-wrap">
        <table className="grid">
          <thead>
            <tr>
              <th>Symbol</th>
              <th className="num">Qty</th>
              <th className="num">Avg price</th>
              <th className="num">Last</th>
            </tr>
          </thead>
          <tbody>
            {report.final_positions.map((p) => (
              <tr key={p.symbol}>
                <td className="sym">{p.symbol}</td>
                <td className="num">{+p.qty.toFixed(6)}</td>
                <td className="num">{p.avg_price.toFixed(2)}</td>
                <td className="num">{p.last?.toFixed(2) ?? "—"}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  );
}

function Logs({ report }: { report: Report }) {
  const [level, setLevel] = useState<"all" | "warn">("all");
  const logs =
    level === "all" ? report.logs : report.logs.filter(([, l]) => l === "WARNING" || l === "ERROR");
  return (
    <section className="panel">
      <header className="panel-head">
        <h2>Log ({report.logs.length})</h2>
        <div className="seg" role="group" aria-label="Log level">
          <button className={level === "all" ? "on" : ""} onClick={() => setLevel("all")}>
            All
          </button>
          <button className={level === "warn" ? "on" : ""} onClick={() => setLevel("warn")}>
            Warnings
          </button>
        </div>
      </header>
      {logs.length === 0 ? (
        <p className="muted small pad">
          Nothing logged. Use <code>self.log.info(...)</code> in your strategy.
        </p>
      ) : (
        <div className="log-lines">
          {logs.map(([ts, lvl, msg], i) => (
            <div key={i} className={`log-line log-${lvl.toLowerCase()}`}>
              <span className="muted">{new Date(ts).toLocaleString()}</span>
              <span className="lvl">{lvl}</span>
              <span>{msg}</span>
            </div>
          ))}
        </div>
      )}
    </section>
  );
}
