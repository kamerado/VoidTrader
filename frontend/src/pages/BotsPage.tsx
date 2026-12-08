import { keepPreviousData, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  lazy,
  Suspense,
  useEffect,
  useMemo,
  useRef,
  useState,
  type FormEvent,
  type ReactNode,
  type RefObject,
} from "react";
import { Link, useNavigate, useParams, useSearchParams } from "react-router";
import { ApiError } from "../api";
import { useMaybeAuth } from "../auth";
import { RunLiveDialog } from "../components/RunLiveDialog";
import {
  botKeys,
  bots,
  changedParams,
  DEFAULT_WARMUP,
  initialParams,
  isActive,
  matchingPreset,
  num,
  parseParam,
  pct,
  PERIOD_PRESETS,
  presetPeriod,
  runLabel,
  tone,
  type BacktestRequest,
  type ClassInfo,
  type CodeInfo,
  type OptimizeRequest,
  type ParamValue,
  type Run,
  type StrategyDetail,
  type Template,
} from "../backtest";
import type { EditorMarker } from "../components/CodeEditor";
import {
  buildSpace,
  defaultVary,
  optFromSpec,
  OptimizeOptions,
  planOptimization,
  VaryFields,
  varyFromSpec,
  type OptState,
  type Vary,
} from "../components/OptimizeFields";
import { useToast } from "../toast";

const CodeEditor = lazy(() => import("../components/CodeEditor"));

function useDebounced<T>(value: T, ms: number): T {
  const [v, setV] = useState(value);
  useEffect(() => {
    const t = setTimeout(() => setV(value), ms);
    return () => clearTimeout(t);
  }, [value, ms]);
  return v;
}

function errorText(e: unknown): string {
  return e instanceof ApiError ? e.message : String(e);
}

function uniqueName(base: string, taken: string[]): string {
  if (!taken.includes(base)) return base;
  for (let i = 2; ; i++) if (!taken.includes(`${base} ${i}`)) return `${base} ${i}`;
}

function when(iso: string): string {
  return new Date(iso).toLocaleString(undefined, {
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  });
}

// ------------------------------------------------------------------ page

export function BotsPage() {
  const { strategyId } = useParams();
  const navigate = useNavigate();
  const qc = useQueryClient();
  const notify = useToast();
  const dirtyRef = useRef(false);
  const strategies = useQuery({
    queryKey: botKeys.strategies,
    queryFn: ({ signal }) => bots.strategies(signal),
  });
  const templates = useQuery({
    queryKey: botKeys.templates,
    queryFn: ({ signal }) => bots.templates(signal),
    staleTime: Infinity,
  });
  const create = useMutation({
    mutationFn: (t: Template) =>
      bots.createStrategy(
        uniqueName(
          t.name,
          (strategies.data ?? []).map((s) => s.name),
        ),
        t.code,
      ),
    onSuccess: (s) => {
      qc.setQueryData(botKeys.strategy(s.id), s);
      void qc.invalidateQueries({ queryKey: botKeys.strategies });
      dirtyRef.current = false;
      void navigate(`/bots/${s.id}`);
    },
    onError: (e) => notify("error", "Could not create the strategy", errorText(e)),
  });

  const open = (id: string) => {
    if (id === strategyId) return;
    if (dirtyRef.current && !window.confirm("Discard your unsaved changes?")) return;
    dirtyRef.current = false;
    void navigate(`/bots/${id}`);
  };
  const fromTemplate = (id: string) => {
    const t = templates.data?.find((x) => x.id === id);
    if (!t) return;
    if (dirtyRef.current && !window.confirm("Discard your unsaved changes?")) return;
    create.mutate(t);
  };

  return (
    <section className="page bots">
      <div className="page-head">
        <h1>Bots</h1>
        <p className="muted">
          Write a trading strategy in Python and backtest it: replay years of real prices through
          the same simulated broker your paper trades use, then study the report.
        </p>
      </div>
      <div className="bots-layout">
        <aside className="panel bots-side">
          <header className="panel-head">
            <h2>Strategies</h2>
          </header>
          <ul className="strategy-list">
            {strategies.data?.map((s) => (
              <li key={s.id}>
                <button className={s.id === strategyId ? "on" : ""} onClick={() => open(s.id)}>
                  <span>{s.name}</span>
                  <span className="muted small">{when(s.updated_at)}</span>
                </button>
              </li>
            ))}
            {strategies.data?.length === 0 && <li className="muted small pad">None yet.</li>}
          </ul>
          <label className="field new-strategy">
            <span>New strategy</span>
            <select
              value=""
              disabled={!templates.data || create.isPending}
              onChange={(e) => fromTemplate(e.target.value)}
              aria-label="New strategy from template"
            >
              <option value="">From a template…</option>
              {templates.data?.map((t) => (
                <option key={t.id} value={t.id}>
                  {t.id === "blank" ? "Blank strategy" : t.name}
                </option>
              ))}
            </select>
          </label>
        </aside>
        {strategyId ? (
          <StrategyLoader key={strategyId} id={strategyId} dirtyRef={dirtyRef} />
        ) : (
          <Welcome templates={templates.data ?? []} onPick={(t) => create.mutate(t)} />
        )}
      </div>
    </section>
  );
}

function Welcome({ templates, onPick }: { templates: Template[]; onPick: (t: Template) => void }) {
  return (
    <div className="bots-main">
      <section className="panel welcome">
        <h2>Start from a template</h2>
        <p className="muted">
          A strategy is a Python class: <code>initialize()</code> picks the symbols and bar size,{" "}
          <code>on_bar()</code> runs on every new bar and places orders. Class attributes with a
          type (<code>period: int = 20</code>) become parameters you can change per run.
        </p>
        <div className="template-cards">
          {templates.map((t) => (
            <button key={t.id} className="panel template-card" onClick={() => onPick(t)}>
              <b>{t.id === "blank" ? "Blank strategy" : t.name}</b>
              <span className="muted small">{t.description}</span>
            </button>
          ))}
        </div>
      </section>
    </div>
  );
}

function StrategyLoader({ id, dirtyRef }: { id: string; dirtyRef: RefObject<boolean> }) {
  const q = useQuery({
    queryKey: botKeys.strategy(id),
    queryFn: ({ signal }) => bots.strategy(id, signal),
  });
  if (q.isPending) return <div className="bots-main muted">Loading…</div>;
  if (q.error)
    return (
      <div className="bots-main">
        <div className="panel pad error">{errorText(q.error)}</div>
      </div>
    );
  return <Workspace strategy={q.data} dirtyRef={dirtyRef} />;
}

// ------------------------------------------------------------------ workspace

function Workspace({
  strategy,
  dirtyRef,
}: {
  strategy: StrategyDetail;
  dirtyRef: RefObject<boolean>;
}) {
  const qc = useQueryClient();
  const notify = useToast();
  const navigate = useNavigate();
  const [search] = useSearchParams();
  const [name, setName] = useState(strategy.name);
  const [code, setCode] = useState(strategy.code);
  const [shownError, setShownError] = useState<number | null>(Number(search.get("line")) || null);
  const [compare, setCompare] = useState<string[]>([]);
  const isDirty = name.trim() !== strategy.name || code !== strategy.code;

  useEffect(() => {
    dirtyRef.current = isDirty;
    if (!isDirty) return;
    const warn = (e: BeforeUnloadEvent) => e.preventDefault();
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [isDirty, dirtyRef]);

  // Parameters and syntax errors follow the code as it's typed (parsed on the server, never run).
  const debounced = useDebounced(code, 400);
  const inspect = useQuery({
    queryKey: ["strategy-inspect", debounced],
    queryFn: ({ signal }) => bots.inspect(debounced, signal),
    enabled: debounced !== strategy.code,
    placeholderData: keepPreviousData,
    staleTime: Infinity,
  });
  const info: CodeInfo =
    debounced === strategy.code ? strategy.info : (inspect.data ?? strategy.info);

  const runs = useQuery({
    queryKey: botKeys.runs(strategy.id),
    queryFn: ({ signal }) => bots.runs(strategy.id, signal),
    refetchInterval: (q) => (q.state.data?.some((r) => isActive(r.status)) ? 1000 : false),
  });
  useRunNotifications(runs.data);
  const lastFailed = runs.data?.[0]?.status === "failed" ? runs.data[0] : undefined;
  const [goLive, setGoLive] = useState(false);
  const liveClass =
    info.classes.find((c) => c.name === runs.data?.[0]?.class_name) ??
    (info.classes.length === 1 ? info.classes[0] : undefined);

  const markers = useMemo<EditorMarker[]>(() => {
    const out: EditorMarker[] = [];
    if (info.error?.line)
      out.push({ line: info.error.line, column: info.error.column, message: info.error.message });
    if (lastFailed?.error_line && shownError === lastFailed.error_line)
      out.push({ line: lastFailed.error_line, message: lastFailed.error ?? "the run failed here" });
    return out;
  }, [info.error, lastFailed, shownError]);

  // Only a hint: the server refuses custom code from users who may not write it.
  const auth = useMaybeAuth();
  const canCode = auth ? (auth.user?.can_run_code ?? false) : true;
  const save = useMutation({
    mutationFn: () =>
      bots.updateStrategy(strategy.id, canCode ? { name: name.trim(), code } : { name: name.trim() }),
    onSuccess: (s) => {
      qc.setQueryData(botKeys.strategy(s.id), s);
      void qc.invalidateQueries({ queryKey: botKeys.strategies });
    },
    onError: (e) => notify("error", "Could not save", errorText(e)),
  });
  const remove = useMutation({
    mutationFn: () => bots.deleteStrategy(strategy.id),
    onSuccess: () => {
      dirtyRef.current = false;
      qc.removeQueries({ queryKey: botKeys.strategy(strategy.id) });
      void qc.invalidateQueries({ queryKey: botKeys.strategies });
      notify("success", `Deleted ${strategy.name}`, "Its backtests are kept.");
      void navigate("/bots");
    },
    onError: (e) => notify("error", "Could not delete", errorText(e)),
  });
  const run = useMutation({
    mutationFn: async (req: Omit<BacktestRequest, "strategy_id">) => {
      if (isDirty) await save.mutateAsync();
      return bots.startRun({ ...req, strategy_id: strategy.id });
    },
    onSuccess: () => {
      setShownError(null);
      void qc.invalidateQueries({ queryKey: ["backtests"] });
    },
    onError: (e) => notify("error", "Could not start the backtest", errorText(e)),
  });
  const optimize = useMutation({
    mutationFn: async (req: Omit<OptimizeRequest, "strategy_id">) => {
      if (isDirty) await save.mutateAsync();
      return bots.startOptimization({ ...req, strategy_id: strategy.id });
    },
    onSuccess: () => {
      setShownError(null);
      void qc.invalidateQueries({ queryKey: ["backtests"] });
    },
    onError: (e) => notify("error", "Could not start the optimisation", errorText(e)),
  });
  const cancel = useMutation({
    mutationFn: (id: string) => bots.cancelRun(id),
    onSettled: () => qc.invalidateQueries({ queryKey: ["backtests"] }),
  });
  const deleteRun = useMutation({
    mutationFn: (id: string) => bots.deleteRun(id),
    onSuccess: (_r, id) => setCompare((c) => c.filter((x) => x !== id)),
    onSettled: () => qc.invalidateQueries({ queryKey: ["backtests"] }),
  });

  const doSave = () => {
    if (name.trim() && !save.isPending) save.mutate();
  };

  return (
    <div className="bots-main">
      <section className="panel editor-panel">
        <header className="editor-head">
          <input
            className="name-input"
            value={name}
            maxLength={80}
            onChange={(e) => setName(e.target.value)}
            aria-label="Strategy name"
          />
          <span className="muted small">
            {save.isPending ? "Saving…" : isDirty ? "Unsaved changes" : "Saved"}
          </span>
          <div className="editor-actions">
            <button
              className="btn-ghost"
              onClick={doSave}
              disabled={!isDirty || !name.trim() || save.isPending}
              title="Ctrl+S"
            >
              Save
            </button>
            <button
              className="btn-ghost"
              onClick={() => {
                if (window.confirm(`Delete ${strategy.name}? Its backtests are kept.`))
                  remove.mutate();
              }}
            >
              Delete
            </button>
            <button
              className="btn-ghost"
              onClick={() => setGoLive(true)}
              disabled={isDirty || !!info.error || !liveClass}
              title={
                isDirty
                  ? "Save first"
                  : !liveClass
                    ? "Pick a strategy class in a backtest first"
                    : "Run this strategy live on a paper account"
              }
            >
              Run live…
            </button>
          </div>
        </header>
        {goLive && (
          <RunLiveDialog
            source={{
              kind: "strategy",
              strategyId: strategy.id,
              cls: liveClass,
              params: initialParams(liveClass, runs.data?.[0]?.params),
              warmup: runs.data?.[0]?.settings.warmup_bars,
            }}
            defaultName={strategy.name}
            onClose={() => setGoLive(false)}
          />
        )}
        {info.error && (
          <p className="editor-problem">
            Line {info.error.line ?? "?"}: {info.error.message}
          </p>
        )}
        {lastFailed && (
          <div className="editor-problem">
            <span>
              The last run failed
              {lastFailed.error_line ? ` on line ${lastFailed.error_line}` : ""}:{" "}
              {(lastFailed.error ?? "").split("\n")[0]}
            </span>
            {lastFailed.error_line && shownError !== lastFailed.error_line && (
              <button className="link-btn" onClick={() => setShownError(lastFailed.error_line)}>
                Show
              </button>
            )}
          </div>
        )}
        {!canCode && (
          <p className="editor-problem code-locked">
            This server runs strategies from the built-in library only: the code is read-only, but
            you can change its parameters below. Ask the admin if you need to write your own.
          </p>
        )}
        <Suspense fallback={<div className="code-editor muted pad">Loading editor…</div>}>
          <CodeEditor
            value={code}
            onChange={setCode}
            onSave={doSave}
            markers={markers}
            revealLine={shownError}
            readOnly={!canCode}
          />
        </Suspense>
      </section>
      <div className="bots-lower">
        {runs.isPending ? (
          <div className="panel run-form pad muted">Loading…</div>
        ) : (
          // Starts from the latest run's settings (read once, when the form mounts).
          <RunForm
            info={info}
            last={runs.data?.[0]}
            busy={run.isPending || optimize.isPending}
            onRun={(req) => run.mutate(req)}
            onOptimize={(req) => optimize.mutate(req)}
          />
        )}
        <section className="panel runs-panel">
          <header className="panel-head">
            <h2>Backtests</h2>
            <button
              className="btn-ghost small-btn"
              disabled={compare.length < 2}
              onClick={() => void navigate(`/bots/compare?ids=${compare.join(",")}`)}
            >
              Compare{compare.length ? ` (${compare.length})` : ""}
            </button>
          </header>
          <RunsTable
            runs={runs.data ?? []}
            loading={runs.isPending}
            selected={compare}
            onSelect={(id, on) =>
              setCompare((c) => (on ? [...c, id].slice(-6) : c.filter((x) => x !== id)))
            }
            onCancel={(id) => cancel.mutate(id)}
            onDelete={(id) => {
              if (window.confirm("Delete this backtest and its report?")) deleteRun.mutate(id);
            }}
          />
        </section>
      </div>
    </div>
  );
}

/** A toast when a run this page watched finishes. */
function useRunNotifications(runs: Run[] | undefined) {
  const notify = useToast();
  const seen = useRef(new Map<string, Run["status"]>());
  useEffect(() => {
    for (const r of runs ?? []) {
      const before = seen.current.get(r.id);
      if (before && isActive(before) && !isActive(r.status)) {
        const what = r.kind === "optimize" ? "Optimisation" : "Backtest";
        if (r.status === "done")
          notify(
            "success",
            `${what} finished`,
            r.kind === "optimize"
              ? `${r.summary?.backtests ?? 0} backtests`
              : `Return ${pct(r.summary?.total_return)}`,
          );
        else if (r.status === "failed")
          notify("error", `${what} failed`, (r.error ?? "").split("\n")[0]);
      }
      seen.current.set(r.id, r.status);
    }
  }, [runs, notify]);
}

// ------------------------------------------------------------------ run form

type Bench = "auto" | "none" | "custom";

type Mode = "backtest" | "optimize";

function RunForm({
  info,
  last,
  busy,
  onRun,
  onOptimize,
}: {
  info: CodeInfo;
  last: Run | undefined;
  busy: boolean;
  onRun: (req: Omit<BacktestRequest, "strategy_id">) => void;
  onOptimize: (req: Omit<OptimizeRequest, "strategy_id">) => void;
}) {
  const s = last?.settings;
  const [mode, setMode] = useState<Mode>(last?.kind === "optimize" ? "optimize" : "backtest");
  const [vary, setVary] = useState<Record<string, Vary>>(() => varyFromSpec(last?.spec));
  const [opt, setOpt] = useState<OptState>(() => optFromSpec(last?.spec));
  const [initialStart, initialEnd] = presetPeriod("1y");
  const [className, setClassName] = useState(last?.class_name ?? "");
  const [values, setValues] = useState<Record<string, string | boolean>>(() =>
    Object.fromEntries(
      Object.entries(last?.params ?? {}).map(([k, v]) => [
        k,
        typeof v === "boolean" ? v : String(v),
      ]),
    ),
  );
  const [start, setStart] = useState(s?.start ?? initialStart);
  const [end, setEnd] = useState(s?.end ?? initialEnd);
  const [cash, setCash] = useState(s ? String(Number(s.cash)) : "100000");
  const [margin, setMargin] = useState(s?.margin ?? false);
  const [spread, setSpread] = useState(String(s?.spread_bps ?? 2));
  const [fill, setFill] = useState<"full" | "size_limited">(s?.fill_model ?? "full");
  const [ext, setExt] = useState(s?.extended_hours ?? false);
  const [warmup, setWarmup] = useState(String(s?.warmup_bars ?? DEFAULT_WARMUP));
  const bench0 = s?.benchmark ?? "auto";
  const [bench, setBench] = useState<Bench>(
    bench0 === "auto" || bench0 === "none" ? bench0 : "custom",
  );
  const [benchSymbol, setBenchSymbol] = useState(
    bench0 === "auto" || bench0 === "none" ? "SPY" : bench0,
  );

  const classes = info.classes;
  const cls: ClassInfo | undefined =
    classes.find((c) => c.name === className) ?? (classes.length === 1 ? classes[0] : undefined);

  const optimizing = mode === "optimize";
  const varied = (name: string) => optimizing && Boolean(vary[name]?.on);
  const parsed: Record<string, ParamValue> = {};
  const bad: string[] = [];
  for (const p of cls?.params ?? []) {
    if (varied(p.name)) continue;
    const raw = values[p.name] ?? (p.type === "bool" ? Boolean(p.default) : String(p.default));
    const v = parseParam(p, raw);
    if (v === null) bad.push(p.name);
    else parsed[p.name] = v;
  }
  const { space, bad: badRanges } = buildSpace(optimizing ? (cls?.params ?? []) : [], vary);
  const days = (Date.parse(end) - Date.parse(start)) / 86_400_000;
  const plan = planOptimization(space, badRanges, opt, days);
  const cashNum = Number(cash);
  const spreadNum = Number(spread);
  const warmupNum = Number(warmup);
  const warmupOk =
    warmup.trim() !== "" && Number.isInteger(warmupNum) && warmupNum >= 0 && warmupNum <= 5000;
  const preset = matchingPreset(cls, parsed);
  const problem = info.error
    ? "Fix the error in the code first."
    : !classes.length
      ? "The code has no Strategy class."
      : !cls
        ? "Choose which strategy class to run."
        : bad.length
          ? `Check ${bad.join(", ")}.`
          : !(end > start)
            ? "The end date must be after the start."
            : !(cashNum > 0)
              ? "Starting cash must be above zero."
              : !(spreadNum >= 0)
                ? "The spread can't be negative."
                : !warmupOk
                  ? "The warm-up must be a whole number of bars from 0 to 5000."
                  : optimizing
                    ? plan.problem
                    : null;

  const submit = (e: FormEvent) => {
    e.preventDefault();
    if (problem || !cls) return;
    const req = {
      class_name: cls.name,
      params: changedParams(cls, parsed),
      start,
      end,
      cash: cashNum,
      margin,
      spread_bps: spreadNum,
      fill_model: fill,
      extended_hours: ext,
      benchmark: bench === "custom" ? benchSymbol.trim() || "auto" : bench,
      warmup_bars: warmupNum,
    };
    if (!optimizing) return onRun(req);
    onOptimize({
      ...req,
      space,
      method: opt.method,
      samples: Number(opt.samples),
      objective: opt.objective,
      min_trades: Number(opt.minTrades),
      walk_forward: plan.walkForward,
    });
  };

  return (
    <form className="panel run-form" onSubmit={submit}>
      <header className="panel-head">
        <div className="seg" role="group" aria-label="What to run">
          {(["backtest", "optimize"] as const).map((m) => (
            <button
              type="button"
              key={m}
              className={mode === m ? "on" : ""}
              aria-pressed={mode === m}
              onClick={() => setMode(m)}
            >
              {m === "backtest" ? "Backtest" : "Optimise"}
            </button>
          ))}
        </div>
      </header>
      <div className="run-form-body">
        {optimizing && (
          <p className="muted small">
            Tick the parameters to vary. Every combination is backtested and ranked.
          </p>
        )}
        {classes.length > 1 && (
          <label className="field">
            <span>Strategy class</span>
            <select value={cls?.name ?? ""} onChange={(e) => setClassName(e.target.value)}>
              <option value="">Choose…</option>
              {classes.map((c) => (
                <option key={c.name} value={c.name}>
                  {c.name}
                </option>
              ))}
            </select>
          </label>
        )}
        {cls && cls.params.length > 0 && (
          <fieldset className="params">
            <legend>
              Parameters{" "}
              {Object.keys(values).length > 0 && (
                <button type="button" className="link-btn" onClick={() => setValues({})}>
                  reset
                </button>
              )}
            </legend>
            {(cls.presets?.length ?? 0) > 0 && (
              <label className="field preset-field">
                <span>Suggested settings</span>
                <select
                  value={preset >= 0 ? String(preset) : ""}
                  onChange={(e) => {
                    const chosen = cls.presets?.[Number(e.target.value)];
                    if (!chosen) return;
                    setValues(
                      Object.fromEntries(
                        Object.entries(chosen.params).map(([k, v]) => [
                          k,
                          typeof v === "boolean" ? v : String(v),
                        ]),
                      ),
                    );
                  }}
                >
                  <option value="">{preset >= 0 ? "" : "Custom"}</option>
                  {cls.presets?.map((p, i) => (
                    <option key={p.name} value={String(i)}>
                      {p.name}
                    </option>
                  ))}
                </select>
              </label>
            )}
            {cls.params.map((p) =>
              varied(p.name) ? (
                <div key={p.name} className="field varied">
                  <span>
                    <VaryToggle
                      on
                      name={p.name}
                      onToggle={() =>
                        setVary((v) => ({ ...v, [p.name]: { ...v[p.name]!, on: false } }))
                      }
                    />
                    {p.name} <span className="muted">{p.type}</span>
                  </span>
                  <VaryFields
                    p={p}
                    vary={vary[p.name]!}
                    onChange={(x) => setVary((v) => ({ ...v, [p.name]: x }))}
                  />
                  {p.help && <small className="muted">{p.help}</small>}
                </div>
              ) : p.type === "bool" ? (
                <div key={p.name} className="check-row">
                  {optimizing && (
                    <VaryToggle
                      on={false}
                      name={p.name}
                      onToggle={() =>
                        setVary((v) => ({ ...v, [p.name]: defaultVary(p, p.default) }))
                      }
                    />
                  )}
                  <label className="check" title={p.help ?? undefined}>
                    <input
                      type="checkbox"
                      checked={Boolean(values[p.name] ?? p.default)}
                      onChange={(e) => setValues((v) => ({ ...v, [p.name]: e.target.checked }))}
                    />
                    {p.name}
                  </label>
                </div>
              ) : (
                <ParamRow key={p.name} plain={optimizing}>
                  <span>
                    {optimizing && (
                      <VaryToggle
                        on={false}
                        name={p.name}
                        onToggle={() => {
                          const current = parseParam(p, values[p.name] ?? String(p.default));
                          setVary((v) => ({
                            ...v,
                            [p.name]: v[p.name]
                              ? { ...v[p.name]!, on: true }
                              : defaultVary(p, current ?? p.default),
                          }));
                        }}
                      />
                    )}
                    {p.name} <span className="muted">{p.type}</span>
                  </span>
                  <input
                    className={bad.includes(p.name) ? "invalid" : ""}
                    aria-label={p.name}
                    value={String(values[p.name] ?? p.default)}
                    inputMode={p.type === "str" ? "text" : "decimal"}
                    onChange={(e) => setValues((v) => ({ ...v, [p.name]: e.target.value }))}
                  />
                  {p.help && <small className="muted">{p.help}</small>}
                </ParamRow>
              ),
            )}
          </fieldset>
        )}
        <div className="field">
          <span>Period</span>
          <div className="seg" role="group" aria-label="Period preset">
            {PERIOD_PRESETS.map((p) => {
              const [a, b] = presetPeriod(p);
              const on = a === start && b === end;
              return (
                <button
                  type="button"
                  key={p}
                  className={on ? "on" : ""}
                  aria-pressed={on}
                  onClick={() => {
                    setStart(a);
                    setEnd(b);
                  }}
                >
                  {p.toUpperCase()}
                </button>
              );
            })}
          </div>
          <div className="input-row dates">
            <input
              type="date"
              value={start}
              onChange={(e) => setStart(e.target.value)}
              aria-label="Start date"
            />
            <input
              type="date"
              value={end}
              onChange={(e) => setEnd(e.target.value)}
              aria-label="End date"
            />
          </div>
        </div>
        <div className="run-row">
          <label className="field">
            <span>Starting cash</span>
            <input value={cash} inputMode="decimal" onChange={(e) => setCash(e.target.value)} />
          </label>
          <div className="field">
            <span>Account</span>
            <div className="seg" role="group" aria-label="Account type">
              <button
                type="button"
                className={!margin ? "on" : ""}
                aria-pressed={!margin}
                onClick={() => setMargin(false)}
              >
                Cash
              </button>
              <button
                type="button"
                className={margin ? "on" : ""}
                aria-pressed={margin}
                onClick={() => setMargin(true)}
              >
                Margin
              </button>
            </div>
          </div>
        </div>
        <details className="advanced">
          <summary>Advanced</summary>
          <div className="run-row">
            <label className="field">
              <span>Spread (bps)</span>
              <input
                value={spread}
                inputMode="decimal"
                onChange={(e) => setSpread(e.target.value)}
              />
            </label>
            <label className="field">
              <span>Fills</span>
              <select
                value={fill}
                onChange={(e) => setFill(e.target.value as "full" | "size_limited")}
              >
                <option value="full">Full size</option>
                <option value="size_limited">Limited by volume</option>
              </select>
            </label>
          </div>
          <div className="run-row">
            <label className="field">
              <span>Benchmark</span>
              <select value={bench} onChange={(e) => setBench(e.target.value as Bench)}>
                <option value="auto">Automatic</option>
                <option value="custom">Symbol…</option>
                <option value="none">None</option>
              </select>
            </label>
            {bench === "custom" && (
              <label className="field">
                <span>Symbol</span>
                <input
                  value={benchSymbol}
                  onChange={(e) => setBenchSymbol(e.target.value.toUpperCase())}
                />
              </label>
            )}
            <label
              className="field"
              title="Bars of history fed to the strategy before the start, so its averages are ready on day one"
            >
              <span>Warm-up (bars)</span>
              <input
                value={warmup}
                inputMode="numeric"
                aria-invalid={!warmupOk}
                onChange={(e) => setWarmup(e.target.value)}
              />
            </label>
          </div>
          <label className="check">
            <input type="checkbox" checked={ext} onChange={(e) => setExt(e.target.checked)} />
            Trade in extended hours (stocks)
          </label>
          <p className="muted small">
            The spread is the gap between bid and ask that every market order pays. Automatic
            benchmark: SPY for stocks, BTC for crypto. Warm-up: history the strategy sees before the
            start (its orders are ignored), as a live bot does, so a 200-day average is ready on the
            first day.
          </p>
        </details>
        {optimizing && <OptimizeOptions opt={opt} setOpt={setOpt} plan={plan} />}
        {problem && <p className="ticket-problem">{problem}</p>}
        <button className="btn-primary" disabled={busy || problem !== null}>
          {busy
            ? "Starting…"
            : optimizing
              ? `Optimise (${plan.backtests.toLocaleString()} backtests)`
              : "Run backtest"}
        </button>
      </div>
    </form>
  );
}

/** A parameter's form row: a <label>, except in optimise mode, where the row also holds the
 * "vary" checkbox and clicking the name must not toggle it. */
function ParamRow({ plain, children }: { plain: boolean; children: ReactNode }) {
  return plain ? (
    <div className="field">{children}</div>
  ) : (
    <label className="field">{children}</label>
  );
}

function VaryToggle({ on, name, onToggle }: { on: boolean; name: string; onToggle: () => void }) {
  return (
    <input
      type="checkbox"
      className="vary-toggle"
      checked={on}
      title={on ? "Stop varying" : "Vary this parameter"}
      aria-label={`Vary ${name}`}
      onChange={onToggle}
    />
  );
}

// ------------------------------------------------------------------ runs table

function StatusCell({ run }: { run: Run }) {
  if (run.status === "running")
    return (
      <div className="run-progress" title={run.message ?? undefined}>
        <div className="alloc-bar">
          <span style={{ width: `${Math.round(run.progress * 100)}%` }} />
        </div>
        <span className="muted small">
          {run.message === "loading data"
            ? "loading data"
            : `${Math.round(run.progress * 100)}%${run.kind === "optimize" && run.message ? ` · ${run.message}` : ""}`}
        </span>
      </div>
    );
  return <span className={`tag run-${run.status}`}>{run.status}</span>;
}

export function RunsTable({
  runs,
  loading,
  selected,
  onSelect,
  onCancel,
  onDelete,
}: {
  runs: Run[];
  loading: boolean;
  selected: string[];
  onSelect: (id: string, on: boolean) => void;
  onCancel: (id: string) => void;
  onDelete: (id: string) => void;
}) {
  return (
    <div className="table-wrap">
      <table className="grid runs">
        <thead>
          <tr>
            <th aria-label="Compare" />
            <th>Started</th>
            <th>Status</th>
            <th className="num">Return</th>
            <th className="num">Sharpe</th>
            <th className="num">Max DD</th>
            <th className="num">Trades</th>
            <th>Setup</th>
            <th />
          </tr>
        </thead>
        <tbody>
          {runs.map((r) => {
            const m = r.summary;
            return (
              <tr key={r.id}>
                <td>
                  <input
                    type="checkbox"
                    aria-label="Select for comparison"
                    title={r.kind === "optimize" ? "Optimisations can't be compared" : undefined}
                    disabled={r.status !== "done" || r.kind === "optimize"}
                    checked={selected.includes(r.id)}
                    onChange={(e) => onSelect(r.id, e.target.checked)}
                  />
                </td>
                <td>
                  <Link to={`/bots/runs/${r.id}`}>{when(r.created_at)}</Link>
                  {r.kind === "optimize" && (
                    <span
                      className="tag kind-tag"
                      title={
                        r.summary?.walk_forward
                          ? "Optimisation: figures are the stitched out-of-sample results"
                          : "Optimisation: figures are the best parameter set's (in-sample)"
                      }
                    >
                      {r.summary?.walk_forward || r.spec?.walk_forward ? "walk-fwd" : "optimise"}
                    </span>
                  )}
                </td>
                <td>
                  <StatusCell run={r} />
                </td>
                <td className={`num ${tone(m?.total_return)}`}>{pct(m?.total_return)}</td>
                <td className="num">{num(m?.sharpe)}</td>
                <td className="num">{pct(m?.max_drawdown, 1)}</td>
                <td className="num">{m ? m.trades : "—"}</td>
                <td className="setup muted small" title={runLabel(r)}>
                  {runLabel(r)}
                </td>
                <td className="row-actions">
                  {isActive(r.status) ? (
                    <button className="link-btn" onClick={() => onCancel(r.id)}>
                      Cancel
                    </button>
                  ) : (
                    <button className="link-btn" onClick={() => onDelete(r.id)}>
                      Delete
                    </button>
                  )}
                </td>
              </tr>
            );
          })}
          {!loading && runs.length === 0 && (
            <tr>
              <td colSpan={9} className="empty">
                No backtests yet. Set a period and press Run.
              </td>
            </tr>
          )}
        </tbody>
      </table>
    </div>
  );
}
