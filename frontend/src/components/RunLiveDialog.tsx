// "Run live on paper": turns a strategy (or the exact code and parameters of a backtest)
// into a live bot on its own paper account, with guardrails.

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useId, useState } from "react";
import { useNavigate } from "react-router";
import { broker, type AccountType } from "../api";
import { accountKeys } from "../account";
import { parseParam, paramText, type ClassInfo, type ParamValue } from "../backtest";
import {
  DEFAULT_GUARDRAILS,
  GUARDRAILS,
  guardrailText,
  live,
  liveKeys,
  parseGuardrails,
  type CreateBotRequest,
} from "../livebots";

export type LiveSource = (
  | {
      kind: "strategy";
      strategyId: string;
      cls: ClassInfo | undefined;
      params: Record<string, ParamValue>;
    }
  | { kind: "run"; runId: string; className: string | null; params: Record<string, ParamValue> }
) & {
  /** The backtest's warm-up, so the bot starts with the same history behind it. */
  warmup?: number;
};

export function RunLiveDialog({
  source,
  defaultName,
  onClose,
}: {
  source: LiveSource;
  defaultName: string;
  onClose: () => void;
}) {
  const titleId = useId();
  const navigate = useNavigate();
  const qc = useQueryClient();
  const accounts = useQuery({
    queryKey: accountKeys.all,
    queryFn: ({ signal }) => broker.accounts(signal),
  });
  const [name, setName] = useState(defaultName);
  const [mode, setMode] = useState<"new" | "existing">("new");
  const [cash, setCash] = useState("100000");
  const [type, setType] = useState<AccountType>("cash");
  const [accountId, setAccountId] = useState("");
  const [warmup, setWarmup] = useState(String(source.warmup || 200));
  const [extended, setExtended] = useState(false);
  const [guards, setGuards] = useState(guardrailText(DEFAULT_GUARDRAILS));
  const [startNow, setStartNow] = useState(true);
  const [raw, setRaw] = useState<Record<string, string | boolean>>(() =>
    Object.fromEntries(
      Object.entries(source.params).map(([k, v]) => [k, typeof v === "boolean" ? v : String(v)]),
    ),
  );

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && onClose();
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  const create = useMutation({
    mutationFn: (req: CreateBotRequest) => live.create(req),
    onSuccess: (bot) => {
      void qc.invalidateQueries({ queryKey: liveKeys.all });
      void qc.invalidateQueries({ queryKey: accountKeys.all });
      void navigate(`/live/${bot.id}`);
    },
  });

  // Validate the form.
  const problems: string[] = [];
  const params: Record<string, ParamValue> = {};
  if (source.kind === "strategy") {
    for (const p of source.cls?.params ?? []) {
      const v = parseParam(
        p,
        raw[p.name] ?? (typeof p.default === "boolean" ? p.default : String(p.default)),
      );
      if (v === null)
        problems.push(`${p.name} must be a${p.type === "int" ? " whole" : ""} number`);
      else params[p.name] = v;
    }
  }
  const g = parseGuardrails(guards);
  if (g.bad.length)
    problems.push(
      `Check ${g.bad.map((k) => GUARDRAILS.find((x) => x.key === k)!.label.toLowerCase()).join(", ")}`,
    );
  const cashN = Number(cash);
  if (mode === "new" && !(cashN > 0)) problems.push("Starting cash must be positive");
  if (mode === "existing" && !accountId) problems.push("Choose an account");
  const warmN = Number(warmup);
  if (!(Number.isInteger(warmN) && warmN >= 0 && warmN <= 5000))
    problems.push("Warm-up is 0 to 5000 bars");
  if (!name.trim()) problems.push("Give the bot a name");

  const submit = () => {
    if (problems.length || create.isPending) return;
    const req: CreateBotRequest = {
      name: name.trim(),
      guardrails: g.value,
      warmup_bars: warmN,
      extended_hours: extended,
      start: startNow,
    };
    if (source.kind === "strategy") {
      req.strategy_id = source.strategyId;
      req.class_name = source.cls?.name ?? null;
      req.params = params;
    } else {
      req.run_id = source.runId;
    }
    if (mode === "new") req.new_account = { cash: cashN, type };
    else req.account_id = accountId;
    create.mutate(req);
  };

  return (
    <div className="modal-backdrop" onMouseDown={(e) => e.target === e.currentTarget && onClose()}>
      <div className="modal panel" role="dialog" aria-modal="true" aria-labelledby={titleId}>
        <header className="panel-head">
          <h2 id={titleId}>Run live on paper</h2>
          <button className="btn-ghost" onClick={onClose} aria-label="Close">
            ✕
          </button>
        </header>
        <form
          className="modal-body"
          onSubmit={(e) => {
            e.preventDefault();
            submit();
          }}
        >
          <p className="muted small">
            The bot trades on its own paper account, around the clock, until you stop it. It gets
            live prices and finished bars the same way the backtester replays them, and the platform
            enforces the limits below whatever the code does.
          </p>
          <label className="field">
            <span>Name</span>
            <input value={name} maxLength={80} onChange={(e) => setName(e.target.value)} />
          </label>

          {source.kind === "strategy" ? (
            (source.cls?.params.length ?? 0) > 0 && (
              <fieldset className="params">
                <legend>Parameters ({source.cls!.name})</legend>
                {source.cls!.params.map((p) => (
                  <label key={p.name} className={p.type === "bool" ? "check" : "field"}>
                    {p.type === "bool" ? (
                      <>
                        <input
                          type="checkbox"
                          checked={Boolean(raw[p.name])}
                          onChange={(e) => setRaw({ ...raw, [p.name]: e.target.checked })}
                        />
                        {p.name}
                      </>
                    ) : (
                      <>
                        <span>{p.name}</span>
                        <input
                          value={String(raw[p.name] ?? "")}
                          onChange={(e) => setRaw({ ...raw, [p.name]: e.target.value })}
                        />
                      </>
                    )}
                  </label>
                ))}
              </fieldset>
            )
          ) : (
            <p className="small">
              Runs <b>{source.className ?? "the strategy"}</b> exactly as backtested
              {Object.keys(source.params).length ? `: ${paramText(source.params)}` : ""}.
            </p>
          )}

          <fieldset className="params">
            <legend>Account</legend>
            <div className="seg" role="group" aria-label="Account">
              <button
                type="button"
                className={mode === "new" ? "on" : ""}
                aria-pressed={mode === "new"}
                onClick={() => setMode("new")}
              >
                New account
              </button>
              <button
                type="button"
                className={mode === "existing" ? "on" : ""}
                aria-pressed={mode === "existing"}
                onClick={() => setMode("existing")}
              >
                Existing account
              </button>
            </div>
            {mode === "new" ? (
              <div className="run-row">
                <label className="field">
                  <span>Starting cash</span>
                  <input
                    value={cash}
                    inputMode="decimal"
                    onChange={(e) => setCash(e.target.value)}
                  />
                </label>
                <label className="field">
                  <span>Type</span>
                  <select value={type} onChange={(e) => setType(e.target.value as AccountType)}>
                    <option value="cash">Cash</option>
                    <option value="margin">Margin (shorting, leverage)</option>
                  </select>
                </label>
              </div>
            ) : (
              <label className="field">
                <span>Account</span>
                <select value={accountId} onChange={(e) => setAccountId(e.target.value)}>
                  <option value="">Choose…</option>
                  {accounts.data?.map((a) => (
                    <option key={a.id} value={a.id}>
                      {a.name}
                    </option>
                  ))}
                </select>
                <small className="muted">
                  Its positions and orders become the bot&apos;s; trade it by hand only if you mean
                  to.
                </small>
              </label>
            )}
          </fieldset>

          <fieldset className="params">
            <legend>Guardrails</legend>
            <div className="guard-grid">
              {GUARDRAILS.map((def) => (
                <label key={def.key} className="field" title={def.help}>
                  <span>
                    {def.label}
                    {def.unit && <span className="muted"> ({def.unit})</span>}
                  </span>
                  <input
                    value={guards[def.key]}
                    inputMode="decimal"
                    placeholder="off"
                    className={g.bad.includes(def.key) ? "invalid" : ""}
                    onChange={(e) => setGuards({ ...guards, [def.key]: e.target.value })}
                  />
                </label>
              ))}
            </div>
            <p className="muted small">Leave a box empty to switch that limit off.</p>
          </fieldset>

          <label className="field warmup-field">
            <span>Warm-up bars</span>
            <input value={warmup} inputMode="numeric" onChange={(e) => setWarmup(e.target.value)} />
            <small className="muted">History replayed first, so indicators are ready</small>
          </label>
          <label className="check">
            <input
              type="checkbox"
              checked={extended}
              onChange={(e) => setExtended(e.target.checked)}
            />
            Stocks: pre- and post-market bars too
          </label>

          <label className="check">
            <input
              type="checkbox"
              checked={startNow}
              onChange={(e) => setStartNow(e.target.checked)}
            />
            Start it now
          </label>
          {problems.length > 0 && <p className="error small">{problems[0]}</p>}
          {create.isError && <p className="error small">{String(create.error.message)}</p>}
          <div className="modal-actions">
            <button type="button" className="btn-ghost" onClick={onClose}>
              Cancel
            </button>
            <button
              type="submit"
              className="btn-primary"
              disabled={problems.length > 0 || create.isPending}
            >
              {create.isPending ? "Creating…" : startNow ? "Create and start" : "Create bot"}
            </button>
          </div>
        </form>
      </div>
    </div>
  );
}
