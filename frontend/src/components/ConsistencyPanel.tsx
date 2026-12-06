// "Backtest vs live" on a live bot's page: start a consistency check and list past ones.

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { Link, useNavigate } from "react-router";
import { isActive, type Run } from "../backtest";
import { checkPeriod, live, liveKeys, VERDICTS, type CheckPeriod, type LiveBot } from "../livebots";
import { useToast } from "../toast";

const PERIODS: [CheckPeriod, string][] = [
  ["run", "Latest run"],
  ["24h", "Last 24 h"],
  ["7d", "Last 7 days"],
  ["custom", "Custom"],
];

const when = (iso: string) =>
  new Date(iso).toLocaleString(undefined, { dateStyle: "short", timeStyle: "short" });

export function CheckResultTag({ run }: { run: Run }) {
  if (run.status !== "done" || !run.summary?.verdict) {
    const label =
      run.status === "running"
        ? `${Math.round(run.progress * 100)}%`
        : run.status.replace("_", " ");
    return <span className={`tag run-${run.status}`}>{label}</span>;
  }
  const v = VERDICTS[run.summary.verdict];
  return (
    <span className={`tag bot-${v.tone}`}>
      <span className={`dot dot-${v.tone}`} /> {v.label}
    </span>
  );
}

export function ConsistencyPanel({ bot }: { bot: LiveBot }) {
  const qc = useQueryClient();
  const notify = useToast();
  const navigate = useNavigate();
  const [period, setPeriod] = useState<CheckPeriod>("run");
  const [custom, setCustom] = useState({ start: "", end: "" });
  const [spread, setSpread] = useState("2");
  const [tolerance, setTolerance] = useState("25");
  const checks = useQuery({
    queryKey: liveKeys.checks(bot.id),
    queryFn: ({ signal }) => live.checks(bot.id, signal),
    refetchInterval: (q) => (q.state.data?.some((r) => isActive(r.status)) ? 2_000 : false),
  });
  const create = useMutation({
    mutationFn: () =>
      live.createCheck(bot.id, {
        ...checkPeriod(period, custom),
        spread_bps: Number(spread),
        tolerance_bps: Number(tolerance),
      }),
    onSuccess: (run) => {
      void qc.invalidateQueries({ queryKey: liveKeys.checks(bot.id) });
      void navigate(`/live/${bot.id}/checks/${run.id}`);
    },
    onError: (e) => notify("error", "Could not start the check", String(e)),
  });

  const spreadOk = spread.trim() !== "" && Number(spread) >= 0 && Number(spread) <= 500;
  const toleranceOk = Number(tolerance) > 0 && Number(tolerance) <= 1000;
  const customOk = period !== "custom" || (custom.start !== "" && custom.end !== "");
  const neverRan = bot.started_at == null;
  const valid = spreadOk && toleranceOk && customOk && !neverRan;

  return (
    <section className="panel consistency-panel">
      <header className="panel-head">
        <h2>Backtest vs live</h2>
      </header>
      <div className="pad">
        <p className="muted small">
          Replays a stretch of this bot&apos;s live trading in the backtester (same code, same
          starting cash and positions, same warm-up) and compares the fills: are the trades the
          same, and how far apart are the prices?
        </p>
        {neverRan ? (
          <p className="muted">Start the bot first; check it once it has run for a while.</p>
        ) : (
          <form
            className="check-form"
            onSubmit={(e) => {
              e.preventDefault();
              if (valid) create.mutate();
            }}
          >
            <div className="seg" role="group" aria-label="Period">
              {PERIODS.map(([key, label]) => (
                <button
                  type="button"
                  key={key}
                  className={period === key ? "on" : ""}
                  onClick={() => setPeriod(key)}
                >
                  {label}
                </button>
              ))}
            </div>
            {period === "custom" && (
              <div className="check-custom">
                <label>
                  From
                  <input
                    type="datetime-local"
                    value={custom.start}
                    onChange={(e) => setCustom({ ...custom, start: e.target.value })}
                  />
                </label>
                <label>
                  To
                  <input
                    type="datetime-local"
                    value={custom.end}
                    onChange={(e) => setCustom({ ...custom, end: e.target.value })}
                  />
                </label>
              </div>
            )}
            <div className="check-custom">
              <label title="The bid/ask spread the replay assumes, as in a backtest">
                Spread (bp)
                <input
                  inputMode="decimal"
                  value={spread}
                  aria-invalid={!spreadOk}
                  onChange={(e) => setSpread(e.target.value)}
                />
              </label>
              <label title="A matched fill this many basis points worse live counts as a difference">
                Tolerance (bp)
                <input
                  inputMode="decimal"
                  value={tolerance}
                  aria-invalid={!toleranceOk}
                  onChange={(e) => setTolerance(e.target.value)}
                />
              </label>
              <button className="btn-primary" type="submit" disabled={!valid || create.isPending}>
                Run check
              </button>
            </div>
          </form>
        )}
      </div>
      {checks.data && checks.data.length > 0 && (
        <table className="grid compact">
          <thead>
            <tr>
              <th>Checked</th>
              <th>Period</th>
              <th>Result</th>
              <th className="num">Orders live / backtest</th>
            </tr>
          </thead>
          <tbody>
            {checks.data.map((r) => (
              <tr key={r.id}>
                <td className="small">
                  <Link to={`/live/${bot.id}/checks/${r.id}`}>{when(r.created_at)}</Link>
                </td>
                <td className="small">
                  {when(r.settings.start)} – {when(r.settings.end)}
                </td>
                <td>
                  <CheckResultTag run={r} />
                </td>
                <td className="num small">
                  {r.summary?.live_orders != null
                    ? `${r.summary.live_orders} / ${r.summary.backtest_orders}`
                    : "—"}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </section>
  );
}
