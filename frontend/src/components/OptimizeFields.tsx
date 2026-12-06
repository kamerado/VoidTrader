// The optimisation half of the run form: which parameters to vary (and over what range),
// how to search, what to rank by, and walk-forward settings.

import {
  comboCount,
  listValues,
  MAX_BACKTESTS,
  MAX_TRIALS,
  OBJECTIVES,
  rangeValues,
  type OptimizeSpec,
  type ParamInfo,
  type ParamValue,
  type WalkForwardSpec,
} from "../backtest";

export interface Vary {
  on: boolean;
  from: string;
  to: string;
  step: string;
  /** Text parameters: comma-separated values. */
  list: string;
}

export interface OptState {
  method: "grid" | "random";
  samples: string;
  objective: string;
  minTrades: string;
  wf: boolean;
  folds: string;
  ratio: string;
  anchored: boolean;
}

function nice(x: number): string {
  return String(Number(x.toPrecision(2)));
}

/** A starting range around the current value: half to double it, in about 6 steps. */
export function defaultVary(p: ParamInfo, current: ParamValue): Vary {
  const base = { on: true, from: "", to: "", step: "", list: "" };
  if (p.type === "str") return { ...base, list: String(current) };
  if (p.type === "bool") return base;
  const v = Number(current);
  if (p.type === "int") {
    const a = Math.max(1, Math.round(v / 2));
    const b = Math.max(a + 1, v * 2);
    return {
      ...base,
      from: String(a),
      to: String(b),
      step: String(Math.max(1, Math.round(v / 4))),
    };
  }
  if (v === 0) return { ...base, from: "0", to: "1", step: "0.25" };
  const lo = Math.min(v / 2, v * 2);
  const hi = Math.max(v / 2, v * 2);
  return { ...base, from: nice(lo), to: nice(hi), step: nice(Math.abs(v) / 4) };
}

/** The form state an earlier optimisation used (to start the next one from it). */
export function varyFromSpec(spec: OptimizeSpec | null | undefined): Record<string, Vary> {
  const out: Record<string, Vary> = {};
  for (const [name, values] of Object.entries(spec?.space ?? {})) {
    const base = { on: true, from: "", to: "", step: "", list: "" };
    if (values.every((v) => typeof v === "number")) {
      const nums = [...(values as number[])].sort((a, b) => a - b);
      const step = nums.length > 1 ? nums[1]! - nums[0]! : 1;
      out[name] = {
        ...base,
        from: String(nums[0]),
        to: String(nums[nums.length - 1]),
        step: nice(step),
      };
    } else if (values.every((v) => typeof v === "string")) {
      out[name] = { ...base, list: values.join(", ") };
    } else out[name] = base;
  }
  return out;
}

export function optFromSpec(spec: OptimizeSpec | null | undefined): OptState {
  const wf = spec?.walk_forward;
  return {
    method: spec?.method ?? "grid",
    samples: String(spec?.samples ?? 50),
    objective: spec?.objective ?? "sharpe",
    minTrades: String(spec?.min_trades ?? 5),
    wf: spec ? wf !== null : true,
    folds: String(wf?.folds ?? 4),
    ratio: String(wf?.ratio ?? 3),
    anchored: wf?.anchored ?? false,
  };
}

/** The values each ticked parameter will take; names whose range is invalid go in ``bad``. */
export function buildSpace(
  params: ParamInfo[],
  vary: Record<string, Vary>,
): { space: Record<string, ParamValue[]>; bad: string[] } {
  const space: Record<string, ParamValue[]> = {};
  const bad: string[] = [];
  for (const p of params) {
    const v = vary[p.name];
    if (!v?.on) continue;
    let values: ParamValue[] | null;
    if (p.type === "bool") values = [true, false];
    else if (p.type === "str") values = listValues(v.list);
    else values = rangeValues(p.type, v.from, v.to, v.step);
    if (!values || values.length === 0) bad.push(p.name);
    else space[p.name] = values;
  }
  return { space, bad };
}

export interface OptPlan {
  sets: number;
  backtests: number;
  walkForward: WalkForwardSpec | null;
  problem: string | null;
}

/** How many backtests the settings mean, and what (if anything) stops them from running. */
export function planOptimization(
  space: Record<string, ParamValue[]>,
  bad: string[],
  opt: OptState,
  days: number,
): OptPlan {
  const grid = comboCount(space);
  const samples = Number(opt.samples);
  const sets = opt.method === "grid" ? grid : Math.min(grid, samples || 0);
  const folds = Number(opt.folds);
  const ratio = Number(opt.ratio);
  const walkForward = opt.wf ? { folds, ratio, anchored: opt.anchored } : null;
  const backtests = walkForward ? sets * folds + folds : sets;
  const minTrades = Number(opt.minTrades);
  let problem: string | null = null;
  if (bad.length) problem = `Check the values of ${bad.join(", ")}.`;
  else if (grid === 0) problem = "Tick at least one parameter to vary.";
  else if (opt.method === "random" && !(Number.isInteger(samples) && samples >= 1))
    problem = "Random search needs a whole number of samples.";
  else if (sets > MAX_TRIALS)
    problem = `${sets.toLocaleString()} parameter sets is too many (at most ${MAX_TRIALS}): use bigger steps or random search.`;
  else if (!(Number.isInteger(minTrades) && minTrades >= 0))
    problem = "Minimum trades must be a whole number.";
  else if (walkForward && !(Number.isInteger(folds) && folds >= 1 && folds <= 20))
    problem = "Use 1 to 20 walk-forward windows.";
  else if (walkForward && !(ratio >= 0.25 && ratio <= 20))
    problem = "The in-sample length must be 0.25 to 20 times the out-of-sample length.";
  else if (walkForward && days / (ratio + folds) < 5)
    problem = `The period is too short for ${folds} windows: each test window would be under 5 days.`;
  else if (backtests > MAX_BACKTESTS)
    problem = `${backtests.toLocaleString()} backtests is too many (at most ${MAX_BACKTESTS}).`;
  return { sets, backtests, walkForward, problem };
}

export function VaryFields({
  p,
  vary,
  onChange,
}: {
  p: ParamInfo;
  vary: Vary;
  onChange: (v: Vary) => void;
}) {
  if (p.type === "bool") return <small className="muted">Tries both on and off.</small>;
  if (p.type === "str")
    return (
      <input
        value={vary.list}
        placeholder="comma-separated: AAPL, MSFT"
        aria-label={`${p.name} values`}
        onChange={(e) => onChange({ ...vary, list: e.target.value })}
      />
    );
  const values = rangeValues(p.type, vary.from, vary.to, vary.step);
  return (
    <>
      <div className="input-row vary-range">
        {(["from", "to", "step"] as const).map((k) => (
          <input
            key={k}
            className={values ? "" : "invalid"}
            value={vary[k]}
            inputMode="decimal"
            placeholder={k}
            aria-label={`${p.name} ${k}`}
            onChange={(e) => onChange({ ...vary, [k]: e.target.value })}
          />
        ))}
      </div>
      <small className="muted">
        {values
          ? `${values.length} value${values.length === 1 ? "" : "s"}: ${values.slice(0, 6).join(", ")}${values.length > 6 ? ", …" : ""}`
          : "from ≤ to, a positive step, at most 200 values"}
      </small>
    </>
  );
}

export function OptimizeOptions({
  opt,
  setOpt,
  plan,
}: {
  opt: OptState;
  setOpt: (o: OptState) => void;
  plan: OptPlan;
}) {
  const set = (patch: Partial<OptState>) => setOpt({ ...opt, ...patch });
  const objective = OBJECTIVES.find((o) => o[0] === opt.objective);
  return (
    <fieldset className="params optimize-options">
      <legend>Optimisation</legend>
      <div className="run-row">
        <div className="field">
          <span>Search</span>
          <div className="seg" role="group" aria-label="Search method">
            {(["grid", "random"] as const).map((m) => (
              <button
                type="button"
                key={m}
                className={opt.method === m ? "on" : ""}
                aria-pressed={opt.method === m}
                onClick={() => set({ method: m })}
              >
                {m === "grid" ? "Every combination" : "Random sample"}
              </button>
            ))}
          </div>
        </div>
        {opt.method === "random" && (
          <label className="field">
            <span>Samples</span>
            <input
              value={opt.samples}
              inputMode="numeric"
              onChange={(e) => set({ samples: e.target.value })}
            />
          </label>
        )}
      </div>
      <div className="run-row">
        <label className="field">
          <span>Rank by</span>
          <select value={opt.objective} onChange={(e) => set({ objective: e.target.value })}>
            {OBJECTIVES.map(([k, label]) => (
              <option key={k} value={k}>
                {label}
              </option>
            ))}
          </select>
          {objective && <small className="muted">{objective[2]}</small>}
        </label>
        <label className="field">
          <span>Min. trades</span>
          <input
            value={opt.minTrades}
            inputMode="numeric"
            onChange={(e) => set({ minTrades: e.target.value })}
          />
          <small className="muted">Fewer and a result isn&apos;t ranked</small>
        </label>
      </div>
      <label className="check">
        <input type="checkbox" checked={opt.wf} onChange={(e) => set({ wf: e.target.checked })} />
        Walk-forward test (recommended)
      </label>
      {opt.wf ? (
        <>
          <div className="run-row">
            <label className="field">
              <span>Windows</span>
              <input
                value={opt.folds}
                inputMode="numeric"
                onChange={(e) => set({ folds: e.target.value })}
              />
            </label>
            <label className="field">
              <span>In-sample ×</span>
              <input
                value={opt.ratio}
                inputMode="decimal"
                onChange={(e) => set({ ratio: e.target.value })}
              />
            </label>
          </div>
          <label className="check">
            <input
              type="checkbox"
              checked={opt.anchored}
              onChange={(e) => set({ anchored: e.target.checked })}
            />
            Anchored (every search starts at the beginning)
          </label>
          <p className="muted small">
            Each window searches on a stretch of data, then tests the winner on the stretch right
            after it, which the search never saw. &ldquo;In-sample ×&rdquo; is how many times longer
            the search stretch is than the test stretch.
          </p>
        </>
      ) : (
        <p className="muted small">
          Without walk-forward you only see how the best settings did on the data they were picked
          on, which always flatters them.
        </p>
      )}
      {!plan.problem && (
        <p className="opt-plan small">
          {plan.sets} parameter set{plan.sets === 1 ? "" : "s"}
          {plan.walkForward
            ? ` × ${plan.walkForward.folds} window${plan.walkForward.folds === 1 ? "" : "s"} + ${plan.walkForward.folds} test${plan.walkForward.folds === 1 ? "" : "s"}`
            : ""}{" "}
          = <b>{plan.backtests.toLocaleString()} backtests</b>
        </p>
      )}
    </fieldset>
  );
}
