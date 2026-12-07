// The results of an optimisation: the winning parameters, walk-forward in-sample vs
// out-of-sample results, the stitched out-of-sample equity curve, a sensitivity heatmap
// and every parameter set ranked.

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useMemo, useState } from "react";
import { useNavigate } from "react-router";
import {
  botKeys,
  bots,
  drawdownOf,
  num,
  objectiveLabel,
  paramText,
  pct,
  rankTrials,
  share,
  tone,
  usd,
  type Fold,
  type OptimizationReport,
  type ParamValue,
  type Run,
  type Trial,
  type TrialMetrics,
} from "../backtest";
import { CurveChart } from "../components/BacktestCharts";
import { useToast } from "../toast";

/** An objective's value, formatted the way that metric usually is. */
export function formatScore(objective: string, v: number | null | undefined): string {
  if (v === null || v === undefined) return "—";
  if (objective === "total_return" || objective === "cagr" || objective === "max_drawdown")
    return pct(v);
  if (objective === "expectancy") return usd(v);
  return num(v);
}

function day(iso: string | null): string {
  return iso ? iso.slice(0, 10) : "—";
}

/** Green for the best, red for the worst, scaled between them. */
function scoreColor(v: number | null, lo: number, hi: number): string | undefined {
  if (v === null || hi === lo) return undefined;
  const t = (v - lo) / (hi - lo);
  const color = t >= 0.5 ? "38,166,154" : "239,83,80";
  const strength = Math.abs(t - 0.5) * 2;
  return `rgba(${color},${(0.1 + 0.55 * strength).toFixed(2)})`;
}

export function OptimizationResults({ run }: { run: Run }) {
  const report = useQuery({
    queryKey: botKeys.report(run.id),
    queryFn: ({ signal }) => bots.optimizationReport(run.id, signal),
    enabled: run.status === "done",
    staleTime: Infinity,
  });
  if (run.status !== "done") return null;
  if (report.isPending) return <p className="muted">Loading the results…</p>;
  if (report.error) return <p className="error">{String(report.error)}</p>;
  return <OptimizationBody run={run} report={report.data} />;
}

export function OptimizationBody({ run, report }: { run: Run; report: OptimizationReport }) {
  const wf = report.oos !== null || report.spec.walk_forward !== null;
  const folds = report.folds;
  const recommended = wf ? folds[folds.length - 1]?.best_params : folds[0]?.best_params;
  const [shownFold, setShownFold] = useState(folds.length - 1);
  const fold = folds[Math.min(shownFold, folds.length - 1)]!;
  return (
    <>
      {report.warnings.length > 0 && (
        <ul className="warnings">
          {report.warnings.map((w) => (
            <li key={w}>{w}</li>
          ))}
        </ul>
      )}
      {wf ? (
        <WalkForwardHeadline run={run} report={report} recommended={recommended ?? null} />
      ) : (
        <BestHeadline run={run} report={report} recommended={recommended ?? null} />
      )}
      {wf && <WalkForwardPanels report={report} />}
      <section className="panel">
        <header className="panel-head">
          <h2>Every parameter set</h2>
          {folds.length > 1 && (
            <label className="inline-field small">
              <span className="muted">Search window</span>
              <select value={shownFold} onChange={(e) => setShownFold(Number(e.target.value))}>
                {folds.map((f, i) => (
                  <option key={f.is_start} value={i}>
                    {i + 1}: {day(f.is_start)} → {day(f.is_end)}
                  </option>
                ))}
              </select>
            </label>
          )}
        </header>
        <Sensitivity report={report} trials={fold.trials} />
        <TrialsTable key={shownFold} report={report} fold={fold} />
      </section>
      <p className="muted small">
        {report.run.backtests.toLocaleString()} backtests
        {report.run.failed ? ` (${report.run.failed} failed)` : ""} in{" "}
        {report.run.seconds.toFixed(1)}s on {report.run.workers} worker
        {report.run.workers === 1 ? "" : "s"} · ranked by {report.objective_label}, at least{" "}
        {report.spec.min_trades} trades ·{" "}
        {report.spec.method === "grid"
          ? "every combination"
          : `${report.spec.samples} random samples`}
      </p>
    </>
  );
}

// ------------------------------------------------------------------ headline

function useBacktestParams(run: Run) {
  const qc = useQueryClient();
  const notify = useToast();
  const navigate = useNavigate();
  return useMutation({
    mutationFn: (params: Record<string, ParamValue>) => {
      const s = run.settings;
      return bots.startRun({
        strategy_id: run.strategy_id!,
        class_name: run.class_name,
        params: { ...run.params, ...params },
        start: s.start,
        end: s.end,
        cash: Number(s.cash),
        margin: s.margin,
        spread_bps: s.spread_bps,
        fill_model: s.fill_model,
        extended_hours: s.extended_hours,
        benchmark: s.benchmark,
        warmup_bars: s.warmup_bars ?? 0,
      });
    },
    onSuccess: (r) => {
      void qc.invalidateQueries({ queryKey: ["backtests"] });
      void navigate(`/bots/runs/${r.id}`);
    },
    onError: (e) => notify("error", "Could not start the backtest", String(e)),
  });
}

function BacktestButton({ run, params }: { run: Run; params: Record<string, ParamValue> | null }) {
  const start = useBacktestParams(run);
  if (!params || !run.strategy_id) return null;
  return (
    <button
      className="btn-primary"
      disabled={start.isPending}
      title="A full backtest (with trades, charts and all metrics) of these parameters over the whole period, using the strategy's current code"
      onClick={() => start.mutate(params)}
    >
      {start.isPending ? "Starting…" : "Backtest these parameters"}
    </button>
  );
}

function Card({
  label,
  value,
  sub,
  help,
  className = "",
}: {
  label: string;
  value: string;
  sub?: string;
  help?: string;
  className?: string;
}) {
  return (
    <div className="panel card" title={help}>
      <span className="muted small">{label}</span>
      <b className={className}>{value}</b>
      {sub && <span className="muted small">{sub}</span>}
    </div>
  );
}

function BestHeadline({
  run,
  report,
  recommended,
}: {
  run: Run;
  report: OptimizationReport;
  recommended: Record<string, ParamValue> | null;
}) {
  const fold = report.folds[0]!;
  const m = fold.is_metrics ?? {};
  return (
    <>
      <div className="panel pad best-params">
        <div>
          <span className="muted small">Best parameters (in-sample)</span>
          <p className="params-line">{recommended ? paramText(recommended) : "none ranked"}</p>
          {fold.note && <p className="muted small">{fold.note}</p>}
        </div>
        <BacktestButton run={run} params={recommended} />
      </div>
      <div className="cards report-cards">
        <Card
          label={report.objective_label}
          value={formatScore(report.objective, fold.is_score)}
          help="The value being maximised"
        />
        <Card
          label="Total return"
          value={pct(m.total_return)}
          className={tone(m.total_return)}
          sub={typeof m.benchmark_return === "number" ? `benchmark ${pct(m.benchmark_return)}` : ""}
        />
        <Card label="Sharpe ratio" value={num(m.sharpe)} />
        <Card label="Max drawdown" value={pct(m.max_drawdown)} />
        <Card label="Trades" value={String(m.trades ?? "—")} />
        <Card label="Win rate" value={share(m.win_rate)} />
      </div>
    </>
  );
}

function WalkForwardHeadline({
  run,
  report,
  recommended,
}: {
  run: Run;
  report: OptimizationReport;
  recommended: Record<string, ParamValue> | null;
}) {
  const oos = report.oos;
  const m = oos?.metrics ?? {};
  const eff = oos?.efficiency ?? null;
  const verdict =
    eff === null
      ? "Not enough profitable in-sample results to judge."
      : eff >= 0.5
        ? "Out-of-sample results held up reasonably well: the parameters may capture something real."
        : eff > 0
          ? "Out-of-sample results were much weaker than in-sample: likely partly overfitted."
          : "The winning parameters lost money on unseen data: the in-sample results were probably luck.";
  return (
    <>
      <div className="panel pad best-params">
        <div>
          <span className="muted small">
            Latest window&apos;s winner (what you would trade next)
          </span>
          <p className="params-line">{recommended ? paramText(recommended) : "none ranked"}</p>
          <p className="muted small">{verdict}</p>
        </div>
        <BacktestButton run={run} params={recommended} />
      </div>
      {oos ? (
        <div className="cards report-cards">
          <Card
            label="Out-of-sample return"
            value={pct(m.total_return)}
            className={tone(m.total_return)}
            help="All test windows chained together: re-optimise, trade the winner, repeat"
            sub={
              typeof m.benchmark_return === "number"
                ? `${oos.benchmark ?? "benchmark"} ${pct(m.benchmark_return)}`
                : ""
            }
          />
          <Card label="Return per year" value={pct(m.cagr)} />
          <Card label="Sharpe ratio" value={num(m.sharpe)} />
          <Card label="Max drawdown" value={pct(m.max_drawdown)} />
          <Card label="Trades" value={String(m.trades ?? "—")} />
          <Card
            label="Walk-forward efficiency"
            value={eff === null ? "—" : share(eff, 0)}
            help="Out-of-sample return per year as a share of in-sample return per year. Around 50% or more is good; near or below 0 means the search found noise."
            className={eff === null ? "" : eff >= 0.5 ? "up" : eff <= 0 ? "down" : ""}
          />
        </div>
      ) : (
        <p className="muted">No window produced a parameter set to test out of sample.</p>
      )}
    </>
  );
}

// ------------------------------------------------------------------ walk-forward

function WalkForwardPanels({ report }: { report: OptimizationReport }) {
  const oos = report.oos;
  const markers = useMemo(
    () =>
      report.folds
        .filter((f) => f.oos_start)
        .map((f, i) => ({ time: f.oos_start!, text: `W${i + 1}` })),
    [report],
  );
  const drawdown = useMemo(() => drawdownOf(oos?.equity ?? []), [oos]);
  return (
    <>
      {oos && oos.equity.length > 0 && (
        <section className="panel">
          <header className="panel-head">
            <h2>Out-of-sample equity{oos.benchmark_equity.length ? ` vs ${oos.benchmark}` : ""}</h2>
            <span className="muted small">
              test windows only, chained (W1, W2… mark their starts)
            </span>
          </header>
          <CurveChart
            equity={oos.equity}
            drawdown={drawdown}
            benchmark={oos.benchmark_equity}
            benchmarkName={oos.benchmark ?? "benchmark"}
            markers={markers}
          />
        </section>
      )}
      <section className="panel">
        <header className="panel-head">
          <h2>In-sample vs out-of-sample</h2>
          <span className="muted small">
            {report.objective_label} of each window&apos;s winner: where it was found, and on the
            data after
          </span>
        </header>
        <IsOosBars report={report} />
        <div className="table-wrap">
          <table className="grid wf-table">
            <thead>
              <tr>
                <th>#</th>
                <th>Searched on</th>
                <th>Tested on</th>
                <th>Winner</th>
                <th className="num">In-sample</th>
                <th className="num">Out-of-sample</th>
                <th className="num">IS return</th>
                <th className="num">OOS return</th>
                <th className="num">OOS trades</th>
              </tr>
            </thead>
            <tbody>
              {report.folds.map((f, i) => (
                <tr key={f.is_start}>
                  <td>{i + 1}</td>
                  <td className="small">
                    {day(f.is_start)} → {day(f.is_end)}
                  </td>
                  <td className="small">
                    {day(f.oos_start)} → {day(f.oos_end)}
                  </td>
                  <td className="small">{f.best_params ? paramText(f.best_params) : f.note}</td>
                  <td className="num">{formatScore(report.objective, f.is_score)}</td>
                  <td className={`num ${scoreTone(f)}`}>
                    {formatScore(report.objective, f.oos_score)}
                  </td>
                  <td className={`num ${tone(f.is_metrics?.total_return)}`}>
                    {pct(f.is_metrics?.total_return)}
                  </td>
                  <td className={`num ${tone(f.oos_metrics?.total_return)}`}>
                    {pct(f.oos_metrics?.total_return)}
                  </td>
                  <td className="num">{f.oos_metrics?.trades ?? "—"}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>
    </>
  );
}

function scoreTone(f: Fold): string {
  if (f.oos_score === null || f.is_score === null) return "";
  return f.oos_score >= f.is_score * 0.5 && f.oos_score > 0 ? "up" : "down";
}

/** Grouped bars: each window's in-sample and out-of-sample objective, around a zero line. */
function IsOosBars({ report }: { report: OptimizationReport }) {
  const folds = report.folds;
  const values = folds.flatMap((f) => [f.is_score ?? 0, f.oos_score ?? 0]);
  const hi = Math.max(0, ...values);
  const lo = Math.min(0, ...values);
  if (hi === lo) return null;
  const W = 640;
  const H = 150;
  const pad = 18;
  const y = (v: number) => pad + ((hi - v) / (hi - lo)) * (H - 2 * pad);
  const group = (W - 40) / folds.length;
  const bar = Math.min(28, group / 3);
  return (
    <svg
      className="is-oos-bars"
      viewBox={`0 0 ${W} ${H}`}
      role="img"
      aria-label="In-sample and out-of-sample results per window"
    >
      <line x1={30} x2={W} y1={y(0)} y2={y(0)} className="zero" />
      {folds.map((f, i) => {
        const x = 40 + i * group + group / 2;
        return (
          <g key={f.is_start}>
            {[
              [f.is_score, x - bar - 2, "is"],
              [f.oos_score, x + 2, "oos"],
            ].map(([v, bx, cls]) =>
              v === null ? null : (
                <rect
                  key={String(cls)}
                  x={Number(bx)}
                  width={bar}
                  y={Math.min(y(Number(v)), y(0))}
                  height={Math.max(1, Math.abs(y(Number(v)) - y(0)))}
                  className={`bar-${String(cls)}`}
                >
                  <title>
                    {`Window ${i + 1} ${cls === "is" ? "in-sample" : "out-of-sample"}: ${formatScore(report.objective, Number(v))}`}
                  </title>
                </rect>
              ),
            )}
            <text x={x} y={H - 2} className="axis" textAnchor="middle">
              W{i + 1}
            </text>
          </g>
        );
      })}
      <text x={0} y={y(hi) + 4} className="axis">
        {formatScore(report.objective, hi)}
      </text>
      <text x={0} y={y(lo) + 4} className="axis">
        {formatScore(report.objective, lo)}
      </text>
      <g className="legend-g">
        <rect x={W - 190} y={2} width={10} height={10} className="bar-is" />
        <text x={W - 176} y={11} className="axis">
          in-sample
        </text>
        <rect x={W - 100} y={2} width={10} height={10} className="bar-oos" />
        <text x={W - 86} y={11} className="axis">
          out-of-sample
        </text>
      </g>
    </svg>
  );
}

// ------------------------------------------------------------------ sensitivity

function keyOf(v: ParamValue): string {
  return String(v);
}

/** How the objective changes with the parameters: a heatmap for two of them (the best
 * result in each cell), or a row of cells for one. A good region is a broad patch of
 * green, not a single bright cell surrounded by red. */
function Sensitivity({ report, trials }: { report: OptimizationReport; trials: Trial[] }) {
  const varied = report.varied.filter(
    (p) => new Set(trials.map((t) => keyOf(t.params[p]!))).size > 1,
  );
  const [xName, setX] = useState(varied[0] ?? "");
  const [yName, setY] = useState(varied[1] ?? "");
  if (varied.length === 0) return null;
  const x = varied.includes(xName) ? xName : varied[0]!;
  const y =
    varied.length > 1
      ? varied.includes(yName) && yName !== x
        ? yName
        : varied.find((v) => v !== x)!
      : null;
  const sortVals = (name: string) =>
    [...new Map(trials.map((t) => [keyOf(t.params[name]!), t.params[name]!])).values()].sort(
      (a, b) =>
        typeof a === "number" && typeof b === "number" ? a - b : String(a).localeCompare(String(b)),
    );
  const xs = sortVals(x);
  const ys = y ? sortVals(y) : [null];
  const cell = new Map<string, number | null>();
  for (const t of trials) {
    const k = `${keyOf(t.params[x]!)}|${y ? keyOf(t.params[y]!) : ""}`;
    const prev = cell.get(k);
    if (t.score !== null && (prev === undefined || prev === null || t.score > prev))
      cell.set(k, t.score);
    else if (prev === undefined) cell.set(k, null);
  }
  const scores = [...cell.values()].filter((v): v is number => v !== null);
  const lo = Math.min(...scores);
  const hi = Math.max(...scores);
  return (
    <div className="sensitivity">
      <div className="sensitivity-head small">
        <span className="muted">{report.objective_label} by parameter</span>
        {varied.length > 2 && (
          <>
            <select value={x} onChange={(e) => setX(e.target.value)} aria-label="Columns">
              {varied.map((v) => (
                <option key={v}>{v}</option>
              ))}
            </select>
            <span className="muted">×</span>
            <select value={y ?? ""} onChange={(e) => setY(e.target.value)} aria-label="Rows">
              {varied
                .filter((v) => v !== x)
                .map((v) => (
                  <option key={v}>{v}</option>
                ))}
            </select>
            <span className="muted">(best of the other parameters)</span>
          </>
        )}
      </div>
      <div className="table-wrap">
        <table className="heatmap sens-map">
          <thead>
            <tr>
              <th className="muted small">{y ? `${y} ↓ / ${x} →` : `${x} →`}</th>
              {xs.map((xv) => (
                <th key={keyOf(xv)}>{String(xv)}</th>
              ))}
            </tr>
          </thead>
          <tbody>
            {ys.map((yv) => (
              <tr key={yv === null ? "-" : keyOf(yv)}>
                <th>{yv === null ? "" : String(yv)}</th>
                {xs.map((xv) => {
                  const k = `${keyOf(xv)}|${yv === null ? "" : keyOf(yv)}`;
                  const v = cell.has(k) ? cell.get(k)! : undefined;
                  return (
                    <td
                      key={k}
                      style={{ background: v === undefined ? undefined : scoreColor(v, lo, hi) }}
                      title={v === undefined ? "not tried" : v === null ? "not ranked" : undefined}
                    >
                      {v === undefined ? "" : formatScore(report.objective, v)}
                    </td>
                  );
                })}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}

// ------------------------------------------------------------------ all trials

const PAGE = 100;

const COLUMNS: [keyof TrialMetrics, string, (v: number | null | undefined) => string][] = [
  ["total_return", "Return", (v) => pct(v)],
  ["sharpe", "Sharpe", (v) => num(v)],
  ["max_drawdown", "Max DD", (v) => pct(v, 1)],
  ["trades", "Trades", (v) => (v === null || v === undefined ? "—" : String(v))],
  ["win_rate", "Win rate", (v) => share(v)],
  ["profit_factor", "Profit f.", (v) => num(v)],
];

function TrialsTable({ report, fold }: { report: OptimizationReport; fold: Fold }) {
  const [page, setPage] = useState(0);
  const ranked = useMemo(() => rankTrials(fold.trials), [fold]);
  const shown = ranked.slice(page * PAGE, (page + 1) * PAGE);
  const pages = Math.ceil(ranked.length / PAGE);
  const best = fold.best_params ? paramText(fold.best_params) : null;
  return (
    <>
      <div className="table-wrap">
        <table className="grid trials">
          <thead>
            <tr>
              <th className="num">#</th>
              {report.varied.map((p) => (
                <th key={p}>{p}</th>
              ))}
              <th className="num">{objectiveLabel(report.objective)}</th>
              {COLUMNS.map(([k, label]) => (
                <th key={k} className="num">
                  {label}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {shown.map((t, i) => {
              const isBest = best !== null && paramText(t.params) === best;
              return (
                <tr key={paramText(t.params)} className={isBest ? "best-row" : ""}>
                  <td className="num muted">{t.score === null ? "—" : page * PAGE + i + 1}</td>
                  {report.varied.map((p) => (
                    <td key={p}>{String(t.params[p])}</td>
                  ))}
                  {t.error ? (
                    <td colSpan={COLUMNS.length + 1} className="error small">
                      {t.error}
                    </td>
                  ) : (
                    <>
                      <td className="num">
                        {t.score === null ? (
                          <span className="muted" title="Too few trades to rank">
                            —
                          </span>
                        ) : (
                          formatScore(report.objective, t.score)
                        )}
                      </td>
                      {COLUMNS.map(([k, , fmt]) => (
                        <td
                          key={k}
                          className={`num ${k === "total_return" ? tone(t.metrics.total_return) : ""}`}
                        >
                          {fmt(t.metrics[k])}
                        </td>
                      ))}
                    </>
                  )}
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
      {pages > 1 && (
        <div className="pager small">
          <button className="link-btn" disabled={page === 0} onClick={() => setPage(page - 1)}>
            ← previous
          </button>
          <span className="muted">
            {page + 1} / {pages}
          </span>
          <button
            className="link-btn"
            disabled={page >= pages - 1}
            onClick={() => setPage(page + 1)}
          >
            next →
          </button>
        </div>
      )}
    </>
  );
}
