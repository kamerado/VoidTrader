import { useQueries } from "@tanstack/react-query";
import { useMemo } from "react";
import { Link, useSearchParams } from "react-router";
import { botKeys, bots, runLabel, type Report, type Run } from "../backtest";
import { CompareChart, SERIES_COLORS, type CompareSeries } from "../components/BacktestCharts";
import { formatMetric, METRICS } from "./BacktestReportPage";

/** Metrics where a lower number is better (the rest: higher is better). */
const LOWER_IS_BETTER = new Set(["max_drawdown_days", "volatility", "fees", "rejected_orders"]);
const COMPARED = [
  "total_return",
  "cagr",
  "benchmark_return",
  "end_value",
  "volatility",
  "sharpe",
  "sortino",
  "calmar",
  "max_drawdown",
  "max_drawdown_days",
  "trades",
  "win_rate",
  "profit_factor",
  "expectancy",
  "avg_holding_hours",
  "time_in_market",
  "fees",
  "alpha",
  "beta",
];
/** Rows that describe the setup rather than the result: never highlighted. */
const NEUTRAL = new Set(["benchmark_return", "trades", "time_in_market", "beta"]);

export function BacktestComparePage() {
  const [search] = useSearchParams();
  const ids = (search.get("ids") ?? "").split(",").filter(Boolean).slice(0, 6);
  const runs = useQueries({
    queries: ids.map((id) => ({
      queryKey: botKeys.run(id),
      queryFn: ({ signal }: { signal: AbortSignal }) => bots.run(id, signal),
    })),
  });
  const reports = useQueries({
    queries: ids.map((id, i) => ({
      queryKey: botKeys.report(id),
      queryFn: ({ signal }: { signal: AbortSignal }) => bots.report(id, signal),
      enabled: runs[i]?.data?.status === "done",
      staleTime: Infinity,
    })),
  });

  const loaded = ids
    .map((id, i) => ({ id, run: runs[i]?.data, report: reports[i]?.data }))
    .filter((x): x is { id: string; run: Run; report: Report } => !!x.run && !!x.report);
  const pending = runs.some((q) => q.isPending) || reports.some((q) => q.isLoading);
  const failed = ids.length - loaded.length;

  const loadedKey = loaded.map((x) => x.id).join(",");
  const series = useMemo<CompareSeries[]>(
    () =>
      loaded.map(({ run, report }, i) => ({
        name: `#${i + 1} ${run.class_name ?? run.strategy_name}`,
        points: report.equity,
        start: Number(run.settings.cash),
      })),
    // Rebuild when the set of loaded reports changes, not on every render.
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [loadedKey],
  );

  const back = loaded[0]?.run.strategy_id ? `/bots/${loaded[0].run.strategy_id}` : "/bots";
  if (ids.length < 2)
    return (
      <section className="page">
        <p className="muted">Pick at least two finished backtests to compare.</p>
        <Link to="/bots">Back to Bots</Link>
      </section>
    );

  return (
    <section className="page report">
      <div className="page-head">
        <p className="muted small crumbs">
          <Link to={back}>← Bots</Link>
        </p>
        <h1>Compare backtests</h1>
      </div>
      {pending && <p className="muted">Loading…</p>}
      {!pending && failed > 0 && (
        <p className="muted small">
          {failed} of the selected backtests has no report (still running, failed or deleted).
        </p>
      )}
      {loaded.length > 0 && (
        <>
          <section className="panel">
            <header className="panel-head">
              <h2>Return over time</h2>
              <span className="muted small">percent change from each run&apos;s starting cash</span>
            </header>
            <CompareChart series={series} />
          </section>
          <section className="panel">
            <div className="table-wrap">
              <table className="grid compare">
                <thead>
                  <tr>
                    <th />
                    {loaded.map(({ id, run }, i) => (
                      <th key={id}>
                        <i
                          className="swatch"
                          style={{ background: SERIES_COLORS[i % SERIES_COLORS.length] }}
                        />
                        <Link to={`/bots/runs/${id}`}>
                          #{i + 1} {run.class_name ?? run.strategy_name}
                        </Link>
                        <div className="muted small run-setup">{runLabel(run)}</div>
                      </th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  {COMPARED.map((key) => {
                    const meta = METRICS.find((x) => x[0] === key);
                    if (!meta) return null;
                    const [, label, fmt, help] = meta;
                    const values = loaded.map(({ report }) => report.metrics[key]);
                    const nums = values.filter((v): v is number => typeof v === "number");
                    const best =
                      NEUTRAL.has(key) || nums.length < 2
                        ? null
                        : LOWER_IS_BETTER.has(key)
                          ? Math.min(...nums)
                          : Math.max(...nums);
                    return (
                      <tr key={key}>
                        <th title={help || undefined}>{label}</th>
                        {values.map((v, i) => (
                          <td key={i} className={`num ${v === best ? "best" : ""}`}>
                            {formatMetric(v, fmt)}
                          </td>
                        ))}
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          </section>
        </>
      )}
    </section>
  );
}
