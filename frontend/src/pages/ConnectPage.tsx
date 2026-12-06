// Connect: API keys for bots that run elsewhere (Alpaca-compatible API) and webhooks that
// turn alerts (TradingView …) into orders.

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useId, useState, type ReactNode } from "react";
import { broker, type AccountType } from "../api";
import { accountKeys } from "../account";
import {
  botApiBase,
  connect,
  connectKeys,
  curlSnippet,
  DEFAULT_EXTERNAL,
  EXTERNAL_GUARDRAILS,
  parseExternal,
  parseSymbols,
  pythonSnippet,
  TV_TEMPLATES,
  wsOrigin,
  type AccountTarget,
  type ApiKeyInfo,
  type ExternalGuardrails,
  type NewApiKey,
  type NewWebhook,
  type WebhookEvent,
  type WebhookInfo,
} from "../connect";
import { describeGuardrail, since } from "../livebots";
import { useToast } from "../toast";

// ------------------------------------------------------------------ small pieces

function Copy({ text, label = "Copy" }: { text: string; label?: string }) {
  const [done, setDone] = useState(false);
  return (
    <button
      type="button"
      className="btn-ghost small"
      onClick={() => {
        void navigator.clipboard?.writeText(text).then(() => {
          setDone(true);
          setTimeout(() => setDone(false), 1500);
        });
      }}
    >
      {done ? "Copied" : label}
    </button>
  );
}

function Secret({ label, value }: { label: string; value: string }) {
  return (
    <div className="secret">
      <span className="muted small">{label}</span>
      <code>{value}</code>
      <Copy text={value} />
    </div>
  );
}

function Snippet({ title, code }: { title: string; code: string }) {
  return (
    <div className="snippet">
      <div className="snippet-head">
        <span className="small">{title}</span>
        <Copy text={code} />
      </div>
      <pre>{code}</pre>
    </div>
  );
}

function Modal({
  title,
  onClose,
  children,
}: {
  title: string;
  onClose: () => void;
  children: ReactNode;
}) {
  const titleId = useId();
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && onClose();
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);
  return (
    <div className="modal-backdrop" onMouseDown={(e) => e.target === e.currentTarget && onClose()}>
      <div className="modal panel" role="dialog" aria-modal="true" aria-labelledby={titleId}>
        <header className="panel-head">
          <h2 id={titleId}>{title}</h2>
          <button className="btn-ghost" onClick={onClose} aria-label="Close">
            ✕
          </button>
        </header>
        {children}
      </div>
    </div>
  );
}

interface AccountForm {
  mode: "new" | "existing";
  cash: string;
  type: AccountType;
  accountId: string;
}

const NEW_ACCOUNT: AccountForm = { mode: "new", cash: "100000", type: "cash", accountId: "" };

function accountProblem(f: AccountForm): string | null {
  if (f.mode === "new" && !(Number(f.cash) > 0)) return "Starting cash must be positive";
  if (f.mode === "existing" && !f.accountId) return "Choose an account";
  return null;
}

function accountTarget(f: AccountForm): AccountTarget {
  return f.mode === "new"
    ? { new_account: { cash: Number(f.cash), type: f.type } }
    : { account_id: f.accountId };
}

function AccountFields({
  value,
  onChange,
  note,
}: {
  value: AccountForm;
  onChange: (f: AccountForm) => void;
  note: string;
}) {
  const accounts = useQuery({
    queryKey: accountKeys.all,
    queryFn: ({ signal }) => broker.accounts(signal),
  });
  return (
    <fieldset className="params">
      <legend>Account</legend>
      <div className="seg" role="group" aria-label="Account">
        {(["new", "existing"] as const).map((m) => (
          <button
            key={m}
            type="button"
            className={value.mode === m ? "on" : ""}
            aria-pressed={value.mode === m}
            onClick={() => onChange({ ...value, mode: m })}
          >
            {m === "new" ? "New account" : "Existing account"}
          </button>
        ))}
      </div>
      {value.mode === "new" ? (
        <div className="run-row">
          <label className="field">
            <span>Starting cash</span>
            <input
              value={value.cash}
              inputMode="decimal"
              onChange={(e) => onChange({ ...value, cash: e.target.value })}
            />
          </label>
          <label className="field">
            <span>Type</span>
            <select
              value={value.type}
              onChange={(e) => onChange({ ...value, type: e.target.value as AccountType })}
            >
              <option value="cash">Cash</option>
              <option value="margin">Margin (shorting, leverage)</option>
            </select>
          </label>
        </div>
      ) : (
        <label className="field">
          <span>Account</span>
          <select
            value={value.accountId}
            onChange={(e) => onChange({ ...value, accountId: e.target.value })}
          >
            <option value="">Choose…</option>
            {accounts.data?.map((a) => (
              <option key={a.id} value={a.id}>
                {a.name}
              </option>
            ))}
          </select>
        </label>
      )}
      <small className="muted">{note}</small>
    </fieldset>
  );
}

function GuardFields({
  value,
  onChange,
  bad,
}: {
  value: Record<keyof ExternalGuardrails, string>;
  onChange: (v: Record<keyof ExternalGuardrails, string>) => void;
  bad: (keyof ExternalGuardrails)[];
}) {
  return (
    <fieldset className="params">
      <legend>Guardrails</legend>
      <div className="guard-grid">
        {EXTERNAL_GUARDRAILS.map((def) => {
          const key = def.key as keyof ExternalGuardrails;
          return (
            <label key={key} className="field" title={def.help}>
              <span>
                {def.label}
                {def.unit && <span className="muted"> ({def.unit})</span>}
              </span>
              <input
                value={value[key]}
                inputMode="decimal"
                placeholder="off"
                className={bad.includes(key) ? "invalid" : ""}
                onChange={(e) => onChange({ ...value, [key]: e.target.value })}
              />
            </label>
          );
        })}
      </div>
      <p className="muted small">
        Checked on every order, whatever the sender does. Leave a box empty to switch that limit
        off.
      </p>
    </fieldset>
  );
}

function limitsText(g: ApiKeyInfo["guardrails"]): string {
  const on = EXTERNAL_GUARDRAILS.filter((d) => g[d.key] != null).map(
    (d) => `${d.label.toLowerCase()} ${describeGuardrail(d.key, g[d.key])}`,
  );
  return on.join(", ") || "none";
}

// ------------------------------------------------------------------ API keys

function KeyDialog({
  onClose,
  onCreated,
}: {
  onClose: () => void;
  onCreated: (k: NewApiKey) => void;
}) {
  const qc = useQueryClient();
  const [name, setName] = useState("My bot");
  const [account, setAccount] = useState<AccountForm>(NEW_ACCOUNT);
  const [permission, setPermission] = useState<"trade" | "read">("trade");
  const [guards, setGuards] = useState(DEFAULT_EXTERNAL);
  const g = parseExternal(guards);
  const problem =
    (!name.trim() && "Give the key a name") ||
    accountProblem(account) ||
    (g.bad.length ? "Check the guardrails" : null);
  const create = useMutation({
    mutationFn: () =>
      connect.createKey({
        name: name.trim(),
        permission,
        guardrails: g.value,
        ...accountTarget(account),
      }),
    onSuccess: (k) => {
      void qc.invalidateQueries({ queryKey: connectKeys.keys });
      void qc.invalidateQueries({ queryKey: accountKeys.all });
      onCreated(k);
    },
  });
  return (
    <Modal title="New API key" onClose={onClose}>
      <form
        className="modal-body"
        onSubmit={(e) => {
          e.preventDefault();
          if (!problem) create.mutate();
        }}
      >
        <p className="muted small">
          A key lets a program running anywhere trade one paper account. VoidTrader speaks
          Alpaca&apos;s API, so code written for Alpaca works by changing its base URL.
        </p>
        <label className="field">
          <span>Name</span>
          <input value={name} maxLength={80} onChange={(e) => setName(e.target.value)} />
        </label>
        <AccountFields
          value={account}
          onChange={setAccount}
          note="The key can only see and trade this account."
        />
        <fieldset className="params">
          <legend>Access</legend>
          <label className="check">
            <input
              type="radio"
              name="perm"
              checked={permission === "trade"}
              onChange={() => setPermission("trade")}
            />
            Trade (read and place orders)
          </label>
          <label className="check">
            <input
              type="radio"
              name="perm"
              checked={permission === "read"}
              onChange={() => setPermission("read")}
            />
            Read only (account, orders, positions, market data)
          </label>
        </fieldset>
        <GuardFields value={guards} onChange={setGuards} bad={g.bad} />
        {problem && <p className="error small">{problem}</p>}
        {create.isError && <p className="error small">{create.error.message}</p>}
        <div className="modal-actions">
          <button type="button" className="btn-ghost" onClick={onClose}>
            Cancel
          </button>
          <button type="submit" className="btn-primary" disabled={!!problem || create.isPending}>
            {create.isPending ? "Creating…" : "Create key"}
          </button>
        </div>
      </form>
    </Modal>
  );
}

function KeyCreated({ k, onClose }: { k: NewApiKey; onClose: () => void }) {
  return (
    <Modal title="Your new API key" onClose={onClose}>
      <div className="modal-body">
        <div className="warn-box">
          Copy the secret now: it is shown only this once. If you lose it, revoke the key and make a
          new one.
        </div>
        <Secret label="Key ID" value={k.key_id} />
        <Secret label="Secret" value={k.secret} />
        <Secret label="Base URL" value={botApiBase()} />
        <Snippet title="Python (alpaca-py)" code={pythonSnippet(k)} />
        <Snippet title="Any language (HTTP)" code={curlSnippet(k)} />
        <p className="muted small">
          Streams: trade updates at <code>{wsOrigin()}/api/bot/stream</code>, live prices at{" "}
          <code>{wsOrigin()}/api/bot/v2/iex</code> (stocks) and{" "}
          <code>{wsOrigin()}/api/bot/v1beta3/crypto/us</code> (crypto).
        </p>
        <div className="modal-actions">
          <button className="btn-primary" onClick={onClose}>
            Done
          </button>
        </div>
      </div>
    </Modal>
  );
}

function KeysPanel() {
  const qc = useQueryClient();
  const notify = useToast();
  const [dialog, setDialog] = useState(false);
  const [created, setCreated] = useState<NewApiKey | null>(null);
  const keys = useQuery({
    queryKey: connectKeys.keys,
    queryFn: ({ signal }) => connect.keys(signal),
  });
  const revoke = useMutation({
    mutationFn: (id: string) => connect.revokeKey(id),
    onSuccess: () => notify("info", "Key revoked"),
    onError: (e) => notify("error", "Could not revoke the key", String(e)),
    onSettled: () => void qc.invalidateQueries({ queryKey: connectKeys.keys }),
  });
  const list = keys.data ?? [];
  return (
    <section className="panel">
      <header className="panel-head">
        <h2>API keys</h2>
        <button className="btn-primary" onClick={() => setDialog(true)}>
          New API key
        </button>
      </header>
      <p className="pad muted small">
        For bots that run outside VoidTrader, in any language. The API is Alpaca&apos;s (orders,
        positions, account, bars, quotes and streams), served for one paper account per key, so a
        bot you build here can later move to a real Alpaca account by changing two settings.
      </p>
      {keys.isPending ? (
        <p className="pad muted">Loading…</p>
      ) : keys.isError ? (
        <p className="pad error">Could not load keys: {String(keys.error)}</p>
      ) : list.length === 0 ? (
        <p className="pad muted">No API keys yet.</p>
      ) : (
        <div className="table-wrap">
          <table className="grid">
            <thead>
              <tr>
                <th>Name</th>
                <th>Key ID</th>
                <th>Account</th>
                <th>Access</th>
                <th>Guardrails</th>
                <th>Last used</th>
                <th />
              </tr>
            </thead>
            <tbody>
              {list.map((k) => (
                <tr key={k.id}>
                  <td>{k.name}</td>
                  <td>
                    <code>{k.key_id}</code>
                  </td>
                  <td className="small">{k.account_name ?? "—"}</td>
                  <td className="small">{k.permission === "trade" ? "trade" : "read only"}</td>
                  <td className="small">{limitsText(k.guardrails)}</td>
                  <td className="small">
                    {k.last_used_at ? `${since(k.last_used_at)} ago` : "never"}
                  </td>
                  <td className="num">
                    <button
                      className="btn-ghost small"
                      onClick={() => {
                        if (window.confirm(`Revoke "${k.name}"? Programs using it stop at once.`))
                          revoke.mutate(k.id);
                      }}
                    >
                      Revoke
                    </button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {dialog && (
        <KeyDialog
          onClose={() => setDialog(false)}
          onCreated={(k) => {
            setDialog(false);
            setCreated(k);
          }}
        />
      )}
      {created && <KeyCreated k={created} onClose={() => setCreated(null)} />}
    </section>
  );
}

// ------------------------------------------------------------------ webhooks

function HookDialog({
  onClose,
  onCreated,
}: {
  onClose: () => void;
  onCreated: (h: NewWebhook) => void;
}) {
  const qc = useQueryClient();
  const [name, setName] = useState("TradingView alerts");
  const [account, setAccount] = useState<AccountForm>(NEW_ACCOUNT);
  const [qty, setQty] = useState("");
  const [symbols, setSymbols] = useState("");
  const [guards, setGuards] = useState(DEFAULT_EXTERNAL);
  const g = parseExternal(guards);
  const qtyBad = qty.trim() !== "" && !(Number(qty) > 0);
  const problem =
    (!name.trim() && "Give the webhook a name") ||
    accountProblem(account) ||
    (qtyBad ? "Default quantity must be a positive number" : null) ||
    (g.bad.length ? "Check the guardrails" : null);
  const create = useMutation({
    mutationFn: () =>
      connect.createHook({
        name: name.trim(),
        default_qty: qty.trim() || null,
        symbols: parseSymbols(symbols),
        guardrails: g.value,
        ...accountTarget(account),
      }),
    onSuccess: (h) => {
      void qc.invalidateQueries({ queryKey: connectKeys.hooks });
      void qc.invalidateQueries({ queryKey: accountKeys.all });
      onCreated(h);
    },
  });
  return (
    <Modal title="New webhook" onClose={onClose}>
      <form
        className="modal-body"
        onSubmit={(e) => {
          e.preventDefault();
          if (!problem) create.mutate();
        }}
      >
        <p className="muted small">
          A secret URL that turns alert messages into orders, for example a TradingView alert with a
          message like <code>{'{"symbol": "AAPL", "action": "buy", "qty": 10}'}</code>.
        </p>
        <label className="field">
          <span>Name</span>
          <input value={name} maxLength={80} onChange={(e) => setName(e.target.value)} />
        </label>
        <AccountFields
          value={account}
          onChange={setAccount}
          note="Signals trade this account only."
        />
        <div className="run-row">
          <label className="field">
            <span>Default quantity</span>
            <input
              value={qty}
              inputMode="decimal"
              placeholder="signals must say"
              className={qtyBad ? "invalid" : ""}
              onChange={(e) => setQty(e.target.value)}
            />
          </label>
          <label className="field">
            <span>Allowed symbols</span>
            <input value={symbols} placeholder="any" onChange={(e) => setSymbols(e.target.value)} />
          </label>
        </div>
        <GuardFields value={guards} onChange={setGuards} bad={g.bad} />
        {problem && <p className="error small">{problem}</p>}
        {create.isError && <p className="error small">{create.error.message}</p>}
        <div className="modal-actions">
          <button type="button" className="btn-ghost" onClick={onClose}>
            Cancel
          </button>
          <button type="submit" className="btn-primary" disabled={!!problem || create.isPending}>
            {create.isPending ? "Creating…" : "Create webhook"}
          </button>
        </div>
      </form>
    </Modal>
  );
}

function HookCreated({ h, onClose }: { h: NewWebhook; onClose: () => void }) {
  const url = window.location.origin + h.path;
  return (
    <Modal title="Your webhook URL" onClose={onClose}>
      <div className="modal-body">
        <div className="warn-box">
          The URL is the password: anyone who has it can trade this account. It is shown only this
          once (you can make a new one later with &ldquo;New URL&rdquo;).
        </div>
        <Secret label="Webhook URL" value={url} />
        <p className="small">
          In TradingView: create an alert, tick <b>Webhook URL</b> under Notifications, paste the
          URL, and put one of these in the alert&apos;s <b>Message</b>:
        </p>
        {TV_TEMPLATES.map((t) => (
          <Snippet key={t.label} title={t.label} code={t.message} />
        ))}
        <p className="muted small">
          TradingView can only reach a public address (ports 80/443). If VoidTrader runs at home,
          put it behind a tunnel or reverse proxy with HTTPS and expose only{" "}
          <code>/api/hooks/</code>.
        </p>
        <div className="modal-actions">
          <button className="btn-primary" onClick={onClose}>
            Done
          </button>
        </div>
      </div>
    </Modal>
  );
}

const EVENT_TONE: Record<WebhookEvent["status"], string> = {
  ok: "ok",
  ignored: "off",
  rejected: "warn",
  error: "bad",
};

function HookDetail({
  hook,
  onRotated,
}: {
  hook: WebhookInfo;
  onRotated: (h: NewWebhook) => void;
}) {
  const qc = useQueryClient();
  const notify = useToast();
  const [message, setMessage] = useState(`{"symbol": "BTCUSD", "action": "buy", "qty": 0.01}`);
  const events = useQuery({
    queryKey: connectKeys.events(hook.id),
    queryFn: ({ signal }) => connect.events(hook.id, signal),
    refetchInterval: 5_000,
  });
  const refresh = () => {
    void qc.invalidateQueries({ queryKey: connectKeys.hooks });
    void qc.invalidateQueries({ queryKey: connectKeys.events(hook.id) });
  };
  const test = useMutation({
    mutationFn: () => connect.test(hook.id, message),
    onSuccess: (r) =>
      notify(r.ok ? "info" : "error", r.ok ? "Signal ran" : "Signal refused", r.message),
    onError: (e) => notify("error", "Test failed", String(e)),
    onSettled: refresh,
  });
  const toggle = useMutation({
    mutationFn: () => connect.updateHook(hook.id, { enabled: !hook.enabled }),
    onSettled: refresh,
  });
  const rotate = useMutation({
    mutationFn: () => connect.rotateHook(hook.id),
    onSuccess: onRotated,
    onSettled: refresh,
  });
  const remove = useMutation({
    mutationFn: () => connect.deleteHook(hook.id),
    onSuccess: () => notify("info", "Webhook deleted"),
    onSettled: refresh,
  });
  return (
    <div className="hook-detail">
      <div className="hook-actions">
        <button className="btn-ghost small" onClick={() => toggle.mutate()}>
          {hook.enabled ? "Pause" : "Resume"}
        </button>
        <button
          className="btn-ghost small"
          onClick={() => {
            if (window.confirm("Make a new URL? The current one stops working at once."))
              rotate.mutate();
          }}
        >
          New URL
        </button>
        <button
          className="btn-ghost small"
          onClick={() => {
            if (window.confirm(`Delete "${hook.name}" and its signal log?`)) remove.mutate();
          }}
        >
          Delete
        </button>
      </div>
      <form
        className="hook-test"
        onSubmit={(e) => {
          e.preventDefault();
          test.mutate();
        }}
      >
        <label className="field">
          <span>Send a test signal (places a real paper order)</span>
          <textarea rows={2} value={message} onChange={(e) => setMessage(e.target.value)} />
        </label>
        <button
          type="submit"
          className="btn-primary small"
          disabled={test.isPending || !message.trim()}
        >
          {test.isPending ? "Sending…" : "Send"}
        </button>
      </form>
      <h3 className="small">Signals received</h3>
      {events.data?.length ? (
        <ul className="hook-events">
          {events.data.map((e) => (
            <li key={e.id}>
              <span className={`tag bot-${EVENT_TONE[e.status]}`}>{e.status}</span>
              <span className="muted small">{new Date(e.ts).toLocaleString()}</span>
              <span>{e.message}</span>
              <code className="small payload" title={e.payload}>
                {e.payload}
              </code>
            </li>
          ))}
        </ul>
      ) : (
        <p className="muted small">Nothing yet.</p>
      )}
    </div>
  );
}

function WebhooksPanel() {
  const [dialog, setDialog] = useState(false);
  const [created, setCreated] = useState<NewWebhook | null>(null);
  const [open, setOpen] = useState<string | null>(null);
  const hooks = useQuery({
    queryKey: connectKeys.hooks,
    queryFn: ({ signal }) => connect.hooks(signal),
    refetchInterval: 10_000,
  });
  const list = hooks.data ?? [];
  return (
    <section className="panel">
      <header className="panel-head">
        <h2>Webhooks</h2>
        <button className="btn-primary" onClick={() => setDialog(true)}>
          New webhook
        </button>
      </header>
      <p className="pad muted small">
        For alerts from charting tools such as TradingView: each alert message becomes an order on
        the webhook&apos;s paper account. Every signal is logged here, accepted or not.
      </p>
      {hooks.isPending ? (
        <p className="pad muted">Loading…</p>
      ) : hooks.isError ? (
        <p className="pad error">Could not load webhooks: {String(hooks.error)}</p>
      ) : list.length === 0 ? (
        <p className="pad muted">No webhooks yet.</p>
      ) : (
        <div className="table-wrap">
          <table className="grid">
            <thead>
              <tr>
                <th>Name</th>
                <th>Status</th>
                <th>Account</th>
                <th>Default qty</th>
                <th>Symbols</th>
                <th>Last signal</th>
              </tr>
            </thead>
            <tbody>
              {list.map((h) => (
                <HookRow
                  key={h.id}
                  hook={h}
                  open={open === h.id}
                  onToggle={() => setOpen(open === h.id ? null : h.id)}
                  onRotated={setCreated}
                />
              ))}
            </tbody>
          </table>
        </div>
      )}
      {dialog && (
        <HookDialog
          onClose={() => setDialog(false)}
          onCreated={(h) => {
            setDialog(false);
            setCreated(h);
          }}
        />
      )}
      {created && <HookCreated h={created} onClose={() => setCreated(null)} />}
    </section>
  );
}

function HookRow({
  hook,
  open,
  onToggle,
  onRotated,
}: {
  hook: WebhookInfo;
  open: boolean;
  onToggle: () => void;
  onRotated: (h: NewWebhook) => void;
}) {
  return (
    <>
      <tr onClick={onToggle} aria-expanded={open}>
        <td>
          <button className="link-btn" onClick={(e) => (e.stopPropagation(), onToggle())}>
            {open ? "▾" : "▸"} {hook.name}
          </button>
          <div className="muted small">URL ends …{hook.token_hint}</div>
        </td>
        <td>
          <span className={`tag bot-${hook.enabled ? "ok" : "off"}`}>
            {hook.enabled ? "on" : "paused"}
          </span>
        </td>
        <td className="small">{hook.account_name ?? "—"}</td>
        <td className="small">{hook.default_qty ?? "—"}</td>
        <td className="small">{hook.symbols?.join(", ") ?? "any"}</td>
        <td className="small">
          {hook.last_signal_at ? `${since(hook.last_signal_at)} ago` : "never"}
        </td>
      </tr>
      {open && (
        <tr className="detail-row">
          <td colSpan={6}>
            <HookDetail hook={hook} onRotated={onRotated} />
          </td>
        </tr>
      )}
    </>
  );
}

// ------------------------------------------------------------------ page

export function ConnectPage() {
  return (
    <section className="page connect">
      <div className="page-head">
        <h1>Connect</h1>
        <p className="muted">
          Let programs and alerts outside VoidTrader trade your paper accounts, with the same
          guardrails as live bots.
        </p>
      </div>
      <KeysPanel />
      <WebhooksPanel />
    </section>
  );
}
