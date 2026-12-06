// One live bot's dashboard: status, P&L, equity, custom plots, positions, orders and log.

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";
import { Link, useNavigate, useParams } from "react-router";
import { broker } from "../api";
import { accountKeys, describeOrder } from "../account";
import { PlotsChart } from "../components/BacktestCharts";
import { ConsistencyPanel } from "../components/ConsistencyPanel";
import { EquityChart } from "../components/EquityChart";
import { money } from "../components/AccountPanel";
import { paramText, tone } from "../backtest";
import { formatDecimal } from "../format";
import {
  describeGuardrail,
  GUARDRAILS,
  guardrailText,
  isLive,
  live,
  liveKeys,
  parseGuardrails,
  since,
  subscriptionText,
  type BotLogLine,
  type LiveBotDetail,
} from "../livebots";
import { useToast } from "../toast";
import { StatusTag } from "./LiveBotsPage";

const MAX_LINES = 1000;
/** Log lines: the time of day, with the date only for earlier days. */
const logTime = (iso: string) => {
  const d = new Date(iso);
  const today = d.toDateString() === new Date().toDateString();
  return d.toLocaleString(
    undefined,
    today ? { timeStyle: "medium" } : { dateStyle: "short", timeStyle: "short" },
  );
};
const time = (iso: string | null) =>
  iso ? new Date(iso).toLocaleString(undefined, { dateStyle: "short", timeStyle: "medium" }) : "—";

/** The bot's log, polled for new lines every few seconds. */
function BotLog({ botId, active }: { botId: string; active: boolean }) {
  const [follow, setFollow] = useState(true);
  const box = useRef<HTMLDivElement>(null);
  const seen = useRef<BotLogLine[]>([]);
  const poll = useQuery({
    queryKey: ["live-bot-log", botId],
    // Each poll asks only for lines after the last one it has, and keeps the newest.
    queryFn: async ({ signal }) => {
      const last = seen.current.at(-1)?.id;
      const fresh = (await live.logs(botId, last, signal)).filter((l) => l.id > (last ?? 0));
      if (fresh.length) seen.current = [...seen.current, ...fresh].slice(-MAX_LINES);
      return seen.current;
    },
    refetchInterval: active ? 3_000 : 15_000,
  });
  const lines = poll.data;
  useEffect(() => {
    if (follow && box.current) box.current.scrollTop = box.current.scrollHeight;
  }, [lines, follow]);

  return (
    <section className="panel bot-log-panel">
      <header className="panel-head">
        <h2>Log</h2>
        <label className="check small">
          <input type="checkbox" checked={follow} onChange={(e) => setFollow(e.target.checked)} />
          Follow
        </label>
      </header>
      <div className="bot-log" ref={box} role="log" aria-label="Bot log">
        {!lines?.length ? (
          <p className="muted small pad">Nothing logged yet.</p>
        ) : (
          lines.map((l) => (
            <div key={l.id} className={`log-line log-${l.level.toLowerCase()} log-${l.source}`}>
              <span className="log-ts" title={time(l.ts)}>
                {logTime(l.ts)}
              </span>
              <span className="log-level">
                {l.source === "system" ? "platform" : l.level.toLowerCase()}
              </span>
              <span className="log-msg">{l.message}</span>
            </div>
          ))
        )}
      </div>
    </section>
  );
}

function Positions({ accountId }: { accountId: string }) {
  const navigate = useNavigate();
  const q = useQuery({
    queryKey: accountKeys.positions(accountId),
    queryFn: ({ signal }) => broker.positions(accountId, signal),
    refetchInterval: 5_000,
  });
  if (!q.data?.length) return <p className="empty-tab muted">No open positions.</p>;
  return (
    <table className="grid compact">
      <thead>
        <tr>
          <th>Symbol</th>
          <th className="num">Qty</th>
          <th className="num">Avg cost</th>
          <th className="num">Value</th>
          <th className="num">Unrealized P&amp;L</th>
        </tr>
      </thead>
      <tbody>
        {q.data.map((p) => {
          const pnl = p.unrealized_pnl == null ? null : Number(p.unrealized_pnl);
          return (
            <tr key={p.instrument.id} onClick={() => void navigate(`/trade/${p.instrument.id}`)}>
              <td className="sym">{p.instrument.symbol}</td>
              <td className="num">{formatDecimal(p.qty)}</td>
              <td className="num">{formatDecimal(p.avg_price)}</td>
              <td className="num">
                {money(p.market_value == null ? null : Number(p.market_value))}
              </td>
              <td className={`num ${tone(pnl)}`}>{money(pnl, true)}</td>
            </tr>
          );
        })}
      </tbody>
    </table>
  );
}

function Orders({ botId }: { botId: string }) {
  const q = useQuery({
    queryKey: liveKeys.orders(botId),
    queryFn: ({ signal }) => live.orders(botId, signal),
    refetchInterval: 5_000,
  });
  if (!q.data?.length) return <p className="empty-tab muted">No orders yet.</p>;
  return (
    <table className="grid compact">
      <thead>
        <tr>
          <th>Time</th>
          <th>Order</th>
          <th>Tag</th>
          <th>Status</th>
          <th className="num">Filled at</th>
        </tr>
      </thead>
      <tbody>
        {q.data.map((o) => (
          <tr key={o.id} title={o.reject_reason ?? undefined}>
            <td className="small">{time(o.created_at)}</td>
            <td>{describeOrder(o)}</td>
            <td className="small muted">{o.tag ?? ""}</td>
            <td>
              <span className={`tag status-${o.status}`}>{o.status.replace("_", " ")}</span>
            </td>
            <td className="num">{o.avg_fill_price ? formatDecimal(o.avg_fill_price) : "—"}</td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

function Settings({ bot }: { bot: LiveBotDetail }) {
  const qc = useQueryClient();
  const notify = useToast();
  const [editing, setEditing] = useState(false);
  const [text, setText] = useState(() => guardrailText(bot.guardrails));
  const parsed = parseGuardrails(text);
  const locked = isLive(bot) || bot.status === "stopping";
  const save = useMutation({
    mutationFn: (body: Parameters<typeof live.update>[1]) => live.update(bot.id, body),
    onSuccess: (b) => {
      qc.setQueryData(liveKeys.one(bot.id), b);
      setEditing(false);
    },
    onError: (e) => notify("error", "Could not save", String(e)),
  });
  return (
    <section className="panel bot-settings">
      <header className="panel-head">
        <h2>Settings</h2>
        {!editing && (
          <button
            className="btn-ghost small-btn"
            disabled={locked}
            title={locked ? "Stop the bot to change its settings" : undefined}
            onClick={() => {
              setText(guardrailText(bot.guardrails));
              setEditing(true);
            }}
          >
            Edit limits
          </button>
        )}
      </header>
      <dl className="kv pad">
        <dt>Parameters</dt>
        <dd>{paramText(bot.params) || "defaults"}</dd>
        <dt>Warm-up</dt>
        <dd>
          {bot.warmup_bars} bars{bot.extended_hours ? " · extended hours" : ""}
        </dd>
        {GUARDRAILS.map((g) => (
          <div key={g.key} className="kv-row" title={g.help}>
            <dt>{g.label}</dt>
            <dd>
              {editing ? (
                <input
                  aria-label={g.label}
                  value={text[g.key]}
                  placeholder="off"
                  className={parsed.bad.includes(g.key) ? "invalid" : ""}
                  onChange={(e) => setText({ ...text, [g.key]: e.target.value })}
                />
              ) : (
                describeGuardrail(g.key, bot.guardrails[g.key])
              )}
            </dd>
          </div>
        ))}
      </dl>
      {editing && (
        <div className="modal-actions pad">
          <button className="btn-ghost small-btn" onClick={() => setEditing(false)}>
            Cancel
          </button>
          <button
            className="btn-primary small-btn"
            disabled={parsed.bad.length > 0 || save.isPending}
            onClick={() => save.mutate({ guardrails: parsed.value })}
          >
            Save
          </button>
        </div>
      )}
      {!locked && bot.strategy_id && (
        <p className="pad small">
          <button className="link-btn" onClick={() => save.mutate({ refresh_code: true })}>
            Use the strategy&apos;s latest code
          </button>{" "}
          <span className="muted">(the bot keeps a copy of the code it was created with)</span>
        </p>
      )}
    </section>
  );
}

export function LiveBotPage() {
  const { botId = "" } = useParams();
  const navigate = useNavigate();
  const qc = useQueryClient();
  const notify = useToast();
  const bot = useQuery({
    queryKey: liveKeys.one(botId),
    queryFn: ({ signal }) => live.get(botId, signal),
    refetchInterval: 3_000,
  });
  const plots = useQuery({
    queryKey: liveKeys.plots(botId),
    queryFn: ({ signal }) => live.plots(botId, signal),
    refetchInterval: 30_000,
  });
  const refresh = () => {
    void qc.invalidateQueries({ queryKey: liveKeys.one(botId) });
    void qc.invalidateQueries({ queryKey: liveKeys.all });
  };
  const start = useMutation({
    mutationFn: () => live.start(botId),
    onSuccess: refresh,
    onError: (e) => notify("error", "Could not start", String(e)),
  });
  const stop = useMutation({
    mutationFn: (flatten: boolean) => live.stop(botId, flatten),
    onSuccess: refresh,
    onError: (e) => notify("error", "Could not stop", String(e)),
  });
  const remove = useMutation({
    mutationFn: () => live.remove(botId),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: liveKeys.all });
      void navigate("/live");
    },
    onError: (e) => notify("error", "Could not delete", String(e)),
  });

  if (bot.isPending) return <section className="page muted pad">Loading…</section>;
  if (bot.isError)
    return (
      <section className="page pad">
        <p className="error">Could not load the bot: {String(bot.error)}</p>
        <Link to="/live">Back to live bots</Link>
      </section>
    );
  const b = bot.data;
  const active = isLive(b);
  const pnl = b.pnl == null ? null : Number(b.pnl);
  const pct = pnl != null && b.capital ? (pnl / Number(b.capital)) * 100 : null;
  const editLink = b.strategy_id
    ? `/bots/${b.strategy_id}${b.error_line ? `?line=${b.error_line}` : ""}`
    : null;
  const plotData = plots.data ?? {};

  return (
    <section className="page live-bot">
      <div className="page-head report-head">
        <div>
          <p className="muted small crumbs">
            <Link to="/live">← Live bots</Link>
          </p>
          <h1>
            {b.name} <StatusTag bot={b} />
          </h1>
          <p className="muted small">
            {b.class_name} · {subscriptionText(b) || "not started yet"} · account{" "}
            <b>{b.account_name}</b>
            {b.status === "running" && ` · running for ${since(b.started_at)}`}
          </p>
        </div>
        <div className="editor-actions">
          {editLink && (
            <Link className="btn-ghost" to={editLink}>
              Edit strategy
            </Link>
          )}
          {active ? (
            <>
              <button
                className="btn-ghost"
                onClick={() => stop.mutate(false)}
                disabled={stop.isPending}
              >
                Stop
              </button>
              <button
                className="btn-danger"
                disabled={stop.isPending}
                onClick={() => {
                  if (window.confirm("Stop the bot and close all its positions at market?"))
                    stop.mutate(true);
                }}
              >
                Stop &amp; close positions
              </button>
            </>
          ) : (
            <>
              <button
                className="btn-primary"
                onClick={() => start.mutate()}
                disabled={start.isPending || b.status === "stopping"}
              >
                Start
              </button>
              <button
                className="btn-ghost"
                onClick={() => {
                  if (window.confirm(`Delete ${b.name} and its log? Its account and trades stay.`))
                    remove.mutate();
                }}
              >
                Delete
              </button>
            </>
          )}
        </div>
      </div>

      {b.stale && (
        <div className="panel pad warn-box">
          The bot service isn&apos;t reporting (last heard from {since(b.heartbeat_at)} ago). Is the{" "}
          <code>bots</code> container running? The bot restarts by itself when the service is back.
        </div>
      )}
      {b.status === "error" && b.stop_reason && (
        <div className="panel pad">
          <p className="error">
            The bot stopped{b.error_line ? ` on line ${b.error_line} of its code` : ""}:
          </p>
          <pre className="error-trace">{b.stop_reason}</pre>
          {b.error_line && editLink && <Link to={editLink}>Show it in the editor</Link>}
        </div>
      )}

      <div className="tiles">
        <div className="tile">
          <span className="muted small">Equity</span>
          <b>{money(b.equity == null ? null : Number(b.equity))}</b>
        </div>
        <div className="tile">
          <span className="muted small">Profit &amp; loss</span>
          <b className={tone(pnl)}>
            {money(pnl, true)}
            {pct != null && <span className="small"> ({pct.toFixed(2)}%)</span>}
          </b>
        </div>
        <div className="tile">
          <span className="muted small">Started</span>
          <b>{time(b.started_at)}</b>
        </div>
        <div className="tile">
          <span className="muted small">{active ? "Last heartbeat" : "Stopped"}</span>
          <b>{active ? `${since(b.heartbeat_at)} ago` : time(b.stopped_at)}</b>
        </div>
      </div>

      <div className="live-grid">
        <EquityChart accountId={b.account_id} />
        {Object.keys(plotData).length > 0 && (
          <section className="panel">
            <header className="panel-head">
              <h2>Custom plots</h2>
              <span className="muted small">self.plot(...)</span>
            </header>
            <PlotsChart plots={plotData} />
          </section>
        )}
        <section className="panel">
          <header className="panel-head">
            <h2>Positions</h2>
          </header>
          <Positions accountId={b.account_id} />
        </section>
        <section className="panel">
          <header className="panel-head">
            <h2>Orders</h2>
          </header>
          <Orders botId={b.id} />
        </section>
        <ConsistencyPanel bot={b} />
        <BotLog key={b.id} botId={b.id} active={active} />
        <Settings key={`${b.id}-${b.status}`} bot={b} />
      </div>
    </section>
  );
}
