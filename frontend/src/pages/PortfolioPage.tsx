import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useState, type FormEvent } from "react";
import { ApiError, broker, type Account, type AccountType } from "../api";
import { accountKeys, useAccount } from "../account";
import { MarginCallBanner, liveSummary, money, useLivePositions } from "../components/AccountPanel";
import { EquityChart } from "../components/EquityChart";
import { ASSET_CLASS_LABEL } from "../format";
import { useToast } from "../toast";

function useAccountMutation<T>(fn: (arg: T) => Promise<unknown>, success: (arg: T) => string) {
  const qc = useQueryClient();
  const notify = useToast();
  return useMutation({
    mutationFn: fn,
    onSuccess: (_r, arg) => {
      notify("success", success(arg));
      void qc.invalidateQueries({ queryKey: accountKeys.all });
      void qc.invalidateQueries({ queryKey: ["account"] });
      void qc.invalidateQueries({ queryKey: ["positions"] });
      void qc.invalidateQueries({ queryKey: ["orders"] });
    },
    onError: (e) =>
      notify("error", "Something went wrong", e instanceof ApiError ? e.message : String(e)),
  });
}

function AccountRow({ a, active, only }: { a: Account; active: boolean; only: boolean }) {
  const { select } = useAccount();
  const [mode, setMode] = useState<"" | "rename" | "cash" | "reset" | "delete">("");
  const [text, setText] = useState("");
  const rename = useAccountMutation(
    (name: string) => broker.renameAccount(a.id, name),
    () => "Account renamed",
  );
  const cash = useAccountMutation(
    (amount: string) => broker.deposit(a.id, amount),
    (amount) => (amount.startsWith("-") ? `Withdrew ${amount.slice(1)}` : `Deposited ${amount}`),
  );
  const reset = useAccountMutation(
    () => broker.reset(a.id),
    () => `${a.name} reset`,
  );
  const switchType = useAccountMutation(
    (type: AccountType) => broker.setAccountType(a.id, type),
    (type) => `${a.name} is now a ${type} account`,
  );
  const remove = useAccountMutation(
    () => broker.deleteAccount(a.id),
    () => `${a.name} deleted`,
  );
  const done = () => {
    setMode("");
    setText("");
  };
  const submit = (e: FormEvent) => {
    e.preventDefault();
    if (mode === "rename" && text.trim()) rename.mutate(text.trim(), { onSuccess: done });
    if (mode === "cash" && text.trim()) cash.mutate(text.trim(), { onSuccess: done });
  };
  const total = Number(a.total_pnl);

  return (
    <tr className={active ? "active" : ""}>
      <td>
        {a.name} {active && <span className="badge">ACTIVE</span>}
      </td>
      <td>
        <span
          className={`tag ${a.type === "margin" ? "margin-tag" : ""}`}
          title={
            a.type === "margin"
              ? "Margin: can borrow against positions and sell short"
              : "Cash: spend only the cash you have, no shorting"
          }
        >
          {a.type}
        </span>
      </td>
      <td className="num">{money(Number(a.equity))}</td>
      <td className={`num ${total > 0 ? "up" : total < 0 ? "down" : ""}`}>{money(total, true)}</td>
      <td className="num">{money(Number(a.cash))}</td>
      <td className="acct-actions">
        {mode === "rename" || mode === "cash" ? (
          <form className="inline-form" onSubmit={submit}>
            <input
              autoFocus
              value={text}
              onChange={(e) => setText(e.target.value)}
              placeholder={mode === "rename" ? "New name" : "Amount (negative to withdraw)"}
              aria-label={mode === "rename" ? "New name" : "Amount"}
            />
            <button className="btn-primary small-btn" type="submit">
              Save
            </button>
            <button className="btn-ghost small-btn" type="button" onClick={done}>
              Cancel
            </button>
          </form>
        ) : mode === "reset" || mode === "delete" ? (
          <span className="confirm">
            <span className="muted small">
              {mode === "reset"
                ? "Cancel orders, drop positions, restore starting balance?"
                : "Delete this account and all its history? This can't be undone."}
            </span>
            <button
              className="btn-danger small-btn"
              onClick={() =>
                (mode === "reset" ? reset : remove).mutate(undefined, { onSuccess: done })
              }
            >
              {mode === "reset" ? "Reset" : "Delete"}
            </button>
            <button className="btn-ghost small-btn" onClick={done}>
              Keep
            </button>
          </span>
        ) : (
          <>
            {!active && (
              <button className="btn-ghost small-btn" onClick={() => select(a.id)}>
                Use
              </button>
            )}
            <button
              className="btn-ghost small-btn"
              onClick={() => {
                setMode("rename");
                setText(a.name);
              }}
            >
              Rename
            </button>
            <button className="btn-ghost small-btn" onClick={() => setMode("cash")}>
              Deposit / withdraw
            </button>
            <button
              className="btn-ghost small-btn"
              disabled={switchType.isPending}
              title={
                a.type === "cash"
                  ? "Borrow against your positions (up to 4x intraday, 2x overnight) and sell short"
                  : "Possible once nothing is borrowed or short"
              }
              onClick={() => switchType.mutate(a.type === "cash" ? "margin" : "cash")}
            >
              {a.type === "cash" ? "Switch to margin" : "Switch to cash"}
            </button>
            <button className="btn-ghost small-btn" onClick={() => setMode("reset")}>
              Reset
            </button>
            <button
              className="btn-ghost small-btn"
              disabled={only}
              title={only ? "You need at least one account" : undefined}
              onClick={() => setMode("delete")}
            >
              Delete
            </button>
          </>
        )}
      </td>
    </tr>
  );
}

function NewAccount() {
  const { select } = useAccount();
  const [name, setName] = useState("");
  const [balance, setBalance] = useState("100000");
  const [type, setType] = useState<AccountType>("cash");
  const create = useAccountMutation(
    () => broker.createAccount(name.trim() || "Paper", balance, type).then((a) => select(a.id)),
    () => "Account created",
  );
  return (
    <form
      className="inline-form new-account"
      onSubmit={(e) => {
        e.preventDefault();
        create.mutate(undefined, { onSuccess: () => setName("") });
      }}
    >
      <input
        value={name}
        onChange={(e) => setName(e.target.value)}
        placeholder="New account name"
        aria-label="New account name"
      />
      <input
        value={balance}
        onChange={(e) => setBalance(e.target.value)}
        inputMode="decimal"
        aria-label="Starting balance"
      />
      <select
        value={type}
        onChange={(e) => setType(e.target.value as AccountType)}
        aria-label="Account type"
        title="Cash: spend only your cash. Margin: borrow against positions and sell short."
      >
        <option value="cash">Cash account</option>
        <option value="margin">Margin account</option>
      </select>
      <button className="btn-primary small-btn" type="submit" disabled={create.isPending}>
        Create account
      </button>
    </form>
  );
}

export function PortfolioPage() {
  const { accounts, account } = useAccount();
  const live = useLivePositions(account?.id) ?? [];
  if (!account || !accounts)
    return (
      <section className="page">
        <p className="muted">Loading…</p>
      </section>
    );
  const s = liveSummary(account, live);
  const cards: [string, string, number | null][] = [
    ["Equity", money(s.equity), null],
    ["Total P&L", money(s.total, true), s.total],
    ["Today", money(s.day, true), s.day],
    ["Unrealized", money(s.unrealized, true), s.unrealized],
    ["Realized", money(Number(account.realized_pnl), true), Number(account.realized_pnl)],
    [s.cash < 0 ? "Margin loan" : "Cash", money(Math.abs(s.cash)), null],
    ["Buying power", money(Number(account.buying_power)), null],
  ];
  if (account.type === "margin")
    cards.push(
      ["Maintenance margin", money(Number(account.maintenance_margin)), null],
      [
        "Excess liquidity",
        money(s.equity - Number(account.maintenance_margin)),
        s.equity - Number(account.maintenance_margin) < 0 ? -1 : null,
      ],
    );
  const slices = [
    ...live.map((p) => ({
      label: p.position.instrument.symbol,
      kind: ASSET_CLASS_LABEL[p.position.instrument.asset_class] + (p.value < 0 ? " · short" : ""),
      value: p.value,
    })),
    { label: s.cash < 0 ? "Margin loan" : "Cash", kind: "Cash", value: s.cash },
  ].sort((a, b) => Math.abs(b.value) - Math.abs(a.value));

  return (
    <section className="page portfolio">
      <div className="page-head">
        <h1>Portfolio · {account.name}</h1>
        <p className="muted">
          Started with {money(Number(account.starting_balance))} {account.base_currency}. Live
          values use the current bid (ask for shorts).
        </p>
      </div>
      <MarginCallBanner account={account} />
      <div className="cards">
        {cards.map(([label, value, n]) => (
          <div key={label} className="panel card">
            <span className="muted small">{label}</span>
            <b className={n === null ? "" : n > 0 ? "up" : n < 0 ? "down" : ""}>{value}</b>
          </div>
        ))}
      </div>
      <div className="portfolio-grid">
        <EquityChart accountId={account.id} />
        <section className="panel allocation">
          <header className="panel-head">
            <h2>Allocation</h2>
          </header>
          <ul>
            {slices.map((sl) => {
              // Shorts and a margin loan are liabilities: shown as a share of equity, in red.
              const pct = s.equity > 0 ? (Math.abs(sl.value) / s.equity) * 100 : 0;
              return (
                <li key={sl.label}>
                  <div className="alloc-label">
                    <span>
                      <b>{sl.label}</b> <span className="muted small">{sl.kind}</span>
                    </span>
                    <span className="muted">
                      {money(sl.value)} · {pct.toFixed(1)}%
                    </span>
                  </div>
                  <div className={`alloc-bar ${sl.value < 0 ? "negative" : ""}`}>
                    <span style={{ width: `${Math.min(100, Math.max(0.5, pct))}%` }} />
                  </div>
                </li>
              );
            })}
          </ul>
        </section>
      </div>
      <section className="panel">
        <header className="panel-head">
          <h2>Paper accounts</h2>
        </header>
        <div className="table-wrap">
          <table className="grid">
            <thead>
              <tr>
                <th>Name</th>
                <th>Type</th>
                <th className="num">Equity</th>
                <th className="num">Total P&L</th>
                <th className="num">Cash</th>
                <th />
              </tr>
            </thead>
            <tbody>
              {accounts.map((a) => (
                <AccountRow
                  key={a.id}
                  a={a}
                  active={a.id === account.id}
                  only={accounts.length === 1}
                />
              ))}
            </tbody>
          </table>
        </div>
        <NewAccount />
      </section>
    </section>
  );
}
