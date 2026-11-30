import { useQuery } from "@tanstack/react-query";
import {
  BaselineSeries,
  createChart,
  type ISeriesApi,
  type UTCTimestamp,
} from "lightweight-charts";
import { useEffect, useRef } from "react";
import { broker, type EquityRange } from "../api";
import { accountKeys } from "../account";
import { usePersistentString } from "../usePersistentState";

const RANGES: EquityRange[] = ["1d", "1w", "1m", "3m", "all"];

/** Account P&L over time (equity minus net deposits): green above zero, red below. */
export function EquityChart({ accountId }: { accountId: string }) {
  const [range, setRange] = usePersistentString<EquityRange>("vt.equity.range", "1w", RANGES);
  const { data, isPending } = useQuery({
    queryKey: accountKeys.equity(accountId, range),
    queryFn: ({ signal }) => broker.equity(accountId, range, signal),
    refetchInterval: 60_000,
  });
  const el = useRef<HTMLDivElement>(null);
  const series = useRef<ISeriesApi<"Baseline"> | null>(null);

  useEffect(() => {
    if (!el.current) return;
    const chart = createChart(el.current, {
      autoSize: true,
      layout: { background: { color: "transparent" }, textColor: "#7d8696", attributionLogo: true },
      grid: { vertLines: { color: "#151a23" }, horzLines: { color: "#151a23" } },
      rightPriceScale: { borderColor: "#222a37" },
      timeScale: { borderColor: "#222a37", timeVisible: true },
    });
    series.current = chart.addSeries(BaselineSeries, {
      baseValue: { type: "price", price: 0 },
      topLineColor: "#26a69a",
      topFillColor1: "rgba(38,166,154,0.28)",
      topFillColor2: "rgba(38,166,154,0.02)",
      bottomLineColor: "#ef5350",
      bottomFillColor1: "rgba(239,83,80,0.02)",
      bottomFillColor2: "rgba(239,83,80,0.28)",
      lineWidth: 2,
      priceFormat: { type: "price", precision: 2, minMove: 0.01 },
    });
    return () => {
      chart.remove();
      series.current = null;
    };
  }, []);

  useEffect(() => {
    if (!series.current || !data) return;
    const byTime = new Map<number, number>(); // one point per second, last wins
    for (const p of data) byTime.set(Math.floor(Date.parse(p.t) / 1000), Number(p.pnl));
    series.current.setData(
      [...byTime.entries()]
        .sort((a, b) => a[0] - b[0])
        .map(([time, value]) => ({ time: time as UTCTimestamp, value })),
    );
  }, [data]);

  return (
    <section className="panel equity-panel">
      <header className="panel-head">
        <h2>Profit &amp; loss over time</h2>
        <div className="seg" role="group" aria-label="Range">
          {RANGES.map((r) => (
            <button
              key={r}
              className={r === range ? "on" : ""}
              aria-pressed={r === range}
              onClick={() => setRange(r)}
            >
              {r.toUpperCase()}
            </button>
          ))}
        </div>
      </header>
      <div className="equity-body">
        <div ref={el} className="chart-canvas" />
        {!isPending && data && data.length < 3 && (
          <div className="chart-overlay muted small">
            History builds up as the platform runs (one snapshot a minute).
          </div>
        )}
      </div>
    </section>
  );
}
