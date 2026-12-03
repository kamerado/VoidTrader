import { useMutation } from "@tanstack/react-query";
import { useState, type KeyboardEvent } from "react";
import { useNavigate } from "react-router";
import { ApiError, broker, type Account, type Order, type Position, type Snapshot } from "../api";
import { describeOrder, useAccount, useFills, useOrders, usePositions } from "../account";
import { formatDecimal } from "../format";
import { useLiveQuotes } from "../hooks";
import { useToast } from "../toast";
import { usePersistentString } from "../usePersistentState";

// Live values are recomputed in the browser from streaming quotes (display only);
// the server's numbers are the source of truth and refresh on every fill.

export const money = (n: number | null | undefined, sign = false) =>
  n == null || !Number.isFinite(n)
    ? "—"
    : `${sign && n > 0 ? "+" : ""}${n.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;

const CLASS_HELP: Record<string, string> = {
  bracket: "Entry with take-profit and stop-loss; the exits cancel each other",
  oco: "One cancels the other: when one fills or is canceled, so is the other",
  oto: "One triggers other: the exit activates when the entry fills",
};

const pnlClass = (n: number | null | undefined) =>
  n == null ? "" : n > 0 ? "up" : n < 0 ? "down" : "";

const time = (iso: string | null) =>
  iso ? new Date(iso).toLocaleString(undefined, { dateStyle: "short", timeStyle: "medium" }) : "—";

export interface LivePosition {
  position: Position;
  mark: number | null;
  value: number;
  pnl: number | null;
  pnlPct: number | null;
}

/** Marks longs at the live bid (what you could sell for), like the server does. */
export function livePosition(p: Position, q: Snapshot | undefined): LivePosition {
  const raw = q?.bid ?? q?.last ?? p.mark_price;
  const mark = raw ? Number(raw) : null;
  const qty = Number(p.qty) * Number(p.instrument.multiplier);
  const cost = Number(p.cost_basis);
  if (mark === null)
    return { position: p, mark, value: Number(p.market_value ?? cost), pnl: null, pnlPct: null };
  const value = Math.round(qty * mark * 100) / 100;
  const pnl = value - cost;
  return { position: p, mark, value, pnl, pnlPct: cost ? (pnl / cost) * 100 : null };
}

export function liveSummary(account: Account, live: LivePosition[]) {
  const cash = Number(account.cash);
  const value = live.reduce((s, p) => s + p.value, 0);
  const equity = cash + value;
  const unrealized = live.reduce((s, p) => s + (p.pnl ?? 0), 0);
  const total = equity - Number(account.capital);
  const day =
    account.day_pnl === null ? null : Number(account.day_pnl) + (equity - Number(account.equity));
  return { cash, value, equity, unrealized, total, day };
}

export function useLivePositions(accountId: string | undefined): LivePosition[] | undefined {
  const { data } = usePositions(accountId);
  const quotes = useLiveQuotes(data?.map((p) => p.instrument.id) ?? []);
  return data?.map((p) => livePosition(p, quotes.get(p.instrument.id)));
}

function Summary({ account, live }: { account: Account; live: LivePosition[] }) {
  const s = liveSummary(account, live);
  const items: [string, string, string?][] = [
    ["Equity", money(s.equity)],
    ["Cash", money(s.cash)],
    ["Buying power", money(Number(account.buying_power))],
    ["Unrealized P&L", money(s.unrealized, true), pnlClass(s.unrealized)],
    [
      "Realized P&L",
      money(Number(account.realized_pnl), true),
      pnlClass(Number(account.realized_pnl)),
    ],
    ["Today", money(s.day, true), pnlClass(s.day)],
    ["Total P&L", money(s.total, true), pnlClass(s.total)],
  ];
  return (
    <div className="summary">
      {items.map(([label, value, cls]) => (
        <div key={label} className="stat">
          <span className="muted">{label}</span>
          <b className={cls}>{value}</b>
        </div>
      ))}
    </div>
  );
}

function PositionsTab({ live }: { live: LivePosition[] }) {
  const navigate = useNavigate();
  const notify = useToast();
  const { account } = useAccount();
  const { data: open } = useOrders(account?.id, "open");
  const [confirming, setConfirming] = useState<string | null>(null);
  const close = useMutation({
    mutationFn: ({ p, qty }: { p: Position; qty: string }) =>
      broker.placeOrder({
        account_id: account!.id,
        instrument_id: p.instrument.id,
        side: "sell",
        type: "market",
        qty,
        tif: "day",
        client_order_id: crypto.randomUUID(),
        source: "ui",
      }),
    onError: (e) => notify("error", "Close failed", e instanceof ApiError ? e.message : String(e)),
    onSettled: () => setConfirming(null),
  });

  if (!live.length)
    return <p className="empty-tab muted">No positions. Use the order ticket to buy something.</p>;
  return (
    <table className="grid compact">
      <thead>
        <tr>
          <th>Symbol</th>
          <th className="num">Qty</th>
          <th className="num">Avg cost</th>
          <th className="num">Mark (bid)</th>
          <th className="num">Value</th>
          <th className="num">Unrealized P&L</th>
          <th className="num">%</th>
          <th />
        </tr>
      </thead>
      <tbody>
        {live.map(({ position: p, mark, value, pnl, pnlPct }) => {
          const committed = (open ?? [])
            .filter((o) => o.instrument_id === p.instrument.id && o.side === "sell")
            .reduce((s, o) => s + Number(o.qty) - Number(o.filled_qty), 0);
          const sellable = String(Math.max(0, Number(p.qty) - committed));
          return (
            <tr key={p.instrument.id} onClick={() => navigate(`/trade/${p.instrument.id}`)}>
              <td className="sym">{p.instrument.symbol}</td>
              <td className="num">{formatDecimal(p.qty)}</td>
              <td className="num">{formatDecimal(p.avg_price)}</td>
              <td className="num">{mark === null ? "—" : formatDecimal(String(mark))}</td>
              <td className="num">{money(value)}</td>
              <td className={`num ${pnlClass(pnl)}`}>{money(pnl, true)}</td>
              <td className={`num ${pnlClass(pnl)}`}>
                {pnlPct === null ? "—" : `${pnlPct.toFixed(2)}%`}
              </td>
              <td className="row-action always" onClick={(e) => e.stopPropagation()}>
                {confirming === p.instrument.id ? (
                  <span className="confirm">
                    <button
                      className="btn-danger small-btn"
                      disabled={close.isPending}
                      onClick={() => close.mutate({ p, qty: sellable })}
                    >
                      Sell {formatDecimal(sellable)} at market
                    </button>
                    <button className="btn-ghost small-btn" onClick={() => setConfirming(null)}>
                      Keep
                    </button>
                  </span>
                ) : (
                  <button
                    className="btn-ghost small-btn"
                    disabled={Number(sellable) <= 0}
                    title={
                      committed
                        ? "Part of this position is already in working sell orders"
                        : undefined
                    }
                    onClick={() => setConfirming(p.instrument.id)}
                  >
                    Close
                  </button>
                )}
              </td>
            </tr>
          );
        })}
      </tbody>
    </table>
  );
}

function EditablePrice({ order, field }: { order: Order; field: "limit_price" | "stop_price" }) {
  const notify = useToast();
  const value = order[field];
  const [draft, setDraft] = useState<string | null>(null);
  const save = useMutation({
    mutationFn: (price: string) => broker.replaceOrder(order.id, { [field]: price }),
    onSuccess: (o) => notify("info", "Order modified", describeOrder(o)),
    onError: (e) => notify("error", "Modify failed", e instanceof ApiError ? e.message : String(e)),
    onSettled: () => setDraft(null),
  });
  if (!value) return null;
  if (draft === null)
    return (
      <button
        className="link-btn price-edit"
        title="Click to change"
        onClick={() => setDraft(value)}
      >
        {field === "stop_price" ? "stop " : ""}
        {formatDecimal(value)}
      </button>
    );
  const onKey = (e: KeyboardEvent<HTMLInputElement>) => {
    if (e.key === "Enter" && draft && draft !== value) save.mutate(draft);
    if (e.key === "Escape" || (e.key === "Enter" && draft === value)) setDraft(null);
  };
  return (
    <input
      className="price-input"
      autoFocus
      value={draft}
      aria-label={`New ${field.replace("_", " ")}`}
      onChange={(e) => setDraft(e.target.value)}
      onKeyDown={onKey}
      onBlur={() => !save.isPending && setDraft(null)}
    />
  );
}

function OpenOrdersTab({ orders }: { orders: Order[] }) {
  const notify = useToast();
  const cancel = useMutation({
    mutationFn: (id: string) => broker.cancelOrder(id),
    onError: (e) => notify("error", "Cancel failed", e instanceof ApiError ? e.message : String(e)),
  });
  if (!orders.length) return <p className="empty-tab muted">No working orders.</p>;
  return (
    <table className="grid compact">
      <thead>
        <tr>
          <th>Placed</th>
          <th>Symbol</th>
          <th>Side</th>
          <th>Type</th>
          <th className="num">Filled / Qty</th>
          <th className="num">Price</th>
          <th>TIF</th>
          <th>Status</th>
          <th />
        </tr>
      </thead>
      <tbody>
        {orders.map((o) => (
          <tr key={o.id}>
            <td>{time(o.created_at)}</td>
            <td className="sym">
              {o.parent_id && (
                <span className="leg-mark" title="Exit leg">
                  ↳{" "}
                </span>
              )}
              {o.symbol}
              {o.order_class !== "simple" && (
                <span className="tag class-tag" title={CLASS_HELP[o.order_class]}>
                  {o.order_class.toUpperCase()}
                </span>
              )}
            </td>
            <td className={o.side === "buy" ? "up" : "down"}>{o.side.toUpperCase()}</td>
            <td>
              {o.type.replace("_", " ")}
              {o.triggered ? " (triggered)" : ""}
              {o.extended_hours && (
                <span className="tag ext-tag" title="Extended hours">
                  EXT
                </span>
              )}
            </td>
            <td className="num">
              {formatDecimal(o.filled_qty)} / {formatDecimal(o.qty)}
            </td>
            <td className="num">
              {o.type === "trailing_stop" ? (
                <span title="Moves with the market; it never moves back">
                  stop {formatDecimal(o.stop_price)} · trail{" "}
                  {o.trail_percent ? `${o.trail_percent}%` : formatDecimal(o.trail_amount)}
                </span>
              ) : (
                <>
                  <EditablePrice order={o} field="stop_price" />{" "}
                  <EditablePrice order={o} field="limit_price" />
                </>
              )}
              {o.type === "market" && "market"}
            </td>
            <td>{o.tif.toUpperCase()}</td>
            <td>
              <span className={`tag status-${o.status}`}>{o.status.replace("_", " ")}</span>
            </td>
            <td className="row-action always">
              <button
                className="btn-ghost small-btn"
                disabled={cancel.isPending}
                onClick={() => cancel.mutate(o.id)}
              >
                Cancel
              </button>
            </td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

function HistoryTab({ orders }: { orders: Order[] }) {
  if (!orders.length) return <p className="empty-tab muted">No completed orders yet.</p>;
  return (
    <table className="grid compact">
      <thead>
        <tr>
          <th>Closed</th>
          <th>Symbol</th>
          <th>Side</th>
          <th>Type</th>
          <th className="num">Filled / Qty</th>
          <th className="num">Avg price</th>
          <th>Status</th>
          <th>Reason</th>
        </tr>
      </thead>
      <tbody>
        {orders.map((o) => (
          <tr key={o.id}>
            <td>{time(o.closed_at ?? o.updated_at)}</td>
            <td className="sym">{o.symbol}</td>
            <td className={o.side === "buy" ? "up" : "down"}>{o.side.toUpperCase()}</td>
            <td>{o.type.replace("_", " ")}</td>
            <td className="num">
              {formatDecimal(o.filled_qty)} / {formatDecimal(o.qty)}
            </td>
            <td className="num">{formatDecimal(o.avg_fill_price)}</td>
            <td>
              <span className={`tag status-${o.status}`}>{o.status.replace("_", " ")}</span>
            </td>
            <td className="reason" title={o.reject_reason ?? undefined}>
              {o.reject_reason ?? ""}
            </td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

function FillsTab() {
  const { accountId } = useAccount();
  const { data } = useFills(accountId);
  if (!data?.length) return <p className="empty-tab muted">No fills yet.</p>;
  return (
    <table className="grid compact">
      <thead>
        <tr>
          <th>Time</th>
          <th>Symbol</th>
          <th>Side</th>
          <th className="num">Qty</th>
          <th className="num">Price</th>
          <th className="num">Notional</th>
          <th className="num">Fee</th>
          <th>Liquidity</th>
          <th className="num">Realized P&L</th>
        </tr>
      </thead>
      <tbody>
        {data.map((f) => (
          <tr key={f.id}>
            <td>{time(f.ts)}</td>
            <td className="sym">{f.symbol}</td>
            <td className={f.side === "buy" ? "up" : "down"}>{f.side.toUpperCase()}</td>
            <td className="num">{formatDecimal(f.qty)}</td>
            <td className="num">{formatDecimal(f.price)}</td>
            <td className="num">{money(Number(f.notional))}</td>
            <td className="num">{money(Number(f.commission))}</td>
            <td>{f.liquidity}</td>
            <td className={`num ${pnlClass(f.realized_pnl ? Number(f.realized_pnl) : null)}`}>
              {f.realized_pnl ? money(Number(f.realized_pnl), true) : ""}
            </td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

const TABS = ["positions", "orders", "history", "fills"] as const;
type Tab = (typeof TABS)[number];

export function AccountPanel() {
  const { account, accountId } = useAccount();
  const live = useLivePositions(accountId) ?? [];
  const { data: open } = useOrders(accountId, "open");
  const { data: closed } = useOrders(accountId, "closed");
  const [tab, setTab] = usePersistentString<Tab>("vt.panel.tab", "positions", TABS);

  const labels: Record<Tab, string> = {
    positions: `Positions (${live.length})`,
    orders: `Orders (${open?.length ?? 0})`,
    history: "History",
    fills: "Fills",
  };

  return (
    <section className="panel account-panel">
      <header className="account-panel-head">
        <div className="tabs" role="tablist">
          {TABS.map((t) => (
            <button
              key={t}
              role="tab"
              aria-selected={tab === t}
              className={tab === t ? "on" : ""}
              onClick={() => setTab(t)}
            >
              {labels[t]}
            </button>
          ))}
        </div>
        {account && <Summary account={account} live={live} />}
      </header>
      <div className="account-panel-body">
        {tab === "positions" && <PositionsTab live={live} />}
        {tab === "orders" && <OpenOrdersTab orders={open ?? []} />}
        {tab === "history" && <HistoryTab orders={closed ?? []} />}
        {tab === "fills" && <FillsTab />}
      </div>
    </section>
  );
}
