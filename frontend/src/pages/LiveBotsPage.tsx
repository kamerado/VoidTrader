// Every live bot at a glance, and the kill switch.

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { Link, useNavigate } from "react-router";
import { money } from "../components/AccountPanel";
import { tone } from "../backtest";
import {
  isLive,
  live,
  liveKeys,
  since,
  statusOf,
  subscriptionText,
  type LiveBot,
} from "../livebots";
import { useToast } from "../toast";

export function StatusTag({ bot }: { bot: LiveBot }) {
  const s = statusOf(bot);
  return (
    <span className={`tag bot-${s.tone}`} title={bot.stop_reason ?? undefined}>
      <span className={`dot dot-${s.tone}`} /> {s.label}
    </span>
  );
}

function KillSwitch({ bots }: { bots: LiveBot[] }) {
  const qc = useQueryClient();
  const notify = useToast();
  const [open, setOpen] = useState(false);
  const [flatten, setFlatten] = useState(true);
  const running = bots.filter(isLive).length;
  const stopAll = useMutation({
    mutationFn: () => live.stopAll(flatten),
    onSuccess: (r) => {
      notify(
        "info",
        `Stopped ${r.stopped} bot${r.stopped === 1 ? "" : "s"}`,
        r.closed.length ? r.closed.join("; ") : undefined,
      );
      setOpen(false);
    },
    onError: (e) => notify("error", "Kill switch failed", String(e)),
    onSettled: () => void qc.invalidateQueries({ queryKey: liveKeys.all }),
  });
  if (!open)
    return (
      <button className="btn-danger kill-btn" onClick={() => setOpen(true)} disabled={!bots.length}>
        Stop all bots
      </button>
    );
  return (
    <div className="kill-confirm panel pad" role="alertdialog" aria-label="Stop all bots">
      <p>
        Stop {running ? `all ${running} running bot${running === 1 ? "" : "s"}` : "every bot"}?
        Their working orders are canceled.
      </p>
      <label className="check">
        <input type="checkbox" checked={flatten} onChange={(e) => setFlatten(e.target.checked)} />
        Also close all their positions at market
      </label>
      <div className="modal-actions">
        <button className="btn-ghost" onClick={() => setOpen(false)}>
          Cancel
        </button>
        <button
          className="btn-danger"
          onClick={() => stopAll.mutate()}
          disabled={stopAll.isPending}
        >
          {stopAll.isPending ? "Stopping…" : flatten ? "Stop and close out" : "Stop all"}
        </button>
      </div>
    </div>
  );
}

export function LiveBotsPage() {
  const navigate = useNavigate();
  const bots = useQuery({
    queryKey: liveKeys.all,
    queryFn: ({ signal }) => live.list(signal),
    refetchInterval: 5_000,
  });
  const list = bots.data ?? [];

  return (
    <section className="page live">
      <div className="page-head live-head">
        <div>
          <h1>Live bots</h1>
          <p className="muted">
            Strategies trading on their own paper accounts, unattended. Start one from a backtest
            report (&ldquo;Run live on paper&rdquo;) or from the strategy editor.
          </p>
        </div>
        <KillSwitch bots={list} />
      </div>
      <section className="panel">
        {bots.isPending ? (
          <p className="pad muted">Loading…</p>
        ) : bots.isError ? (
          <p className="pad error">Could not load bots: {String(bots.error)}</p>
        ) : list.length === 0 ? (
          <div className="pad empty-live">
            <p>No live bots yet.</p>
            <p className="muted small">
              Backtest a strategy on the <Link to="/bots">Bots</Link> page first. When you like the
              report, press &ldquo;Run live on paper&rdquo; to run exactly that code and those
              parameters on live prices.
            </p>
          </div>
        ) : (
          <div className="table-wrap">
            <table className="grid">
              <thead>
                <tr>
                  <th>Bot</th>
                  <th>Status</th>
                  <th>Trades</th>
                  <th>Account</th>
                  <th className="num">Equity</th>
                  <th className="num">P&amp;L</th>
                  <th className="num">Running for</th>
                </tr>
              </thead>
              <tbody>
                {list.map((b) => {
                  const pnl = b.pnl == null ? null : Number(b.pnl);
                  const pct = pnl != null && b.capital ? (pnl / Number(b.capital)) * 100 : null;
                  return (
                    <tr key={b.id} onClick={() => void navigate(`/live/${b.id}`)}>
                      <td>
                        <Link to={`/live/${b.id}`} onClick={(e) => e.stopPropagation()}>
                          {b.name}
                        </Link>
                        <div className="muted small">{b.class_name}</div>
                      </td>
                      <td>
                        <StatusTag bot={b} />
                        {b.status === "error" && b.stop_reason && (
                          <div className="small error clip" title={b.stop_reason}>
                            {b.stop_reason.split("\n")[0]}
                          </div>
                        )}
                      </td>
                      <td className="small">{subscriptionText(b) || "—"}</td>
                      <td className="small">{b.account_name ?? "—"}</td>
                      <td className="num">{money(b.equity == null ? null : Number(b.equity))}</td>
                      <td className={`num ${tone(pnl)}`}>
                        {money(pnl, true)}
                        {pct != null && <div className="small">{pct.toFixed(2)}%</div>}
                      </td>
                      <td className="num small">
                        {b.status === "running" ? since(b.started_at) : "—"}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </section>
    </section>
  );
}
