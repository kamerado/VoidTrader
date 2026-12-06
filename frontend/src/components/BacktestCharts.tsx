// Charts of a backtest report (lightweight-charts): equity vs benchmark with drawdown,
// price candles with the strategy's fills, custom plots, and runs overlaid for comparison.

import {
  AreaSeries,
  CandlestickSeries,
  createChart,
  createSeriesMarkers,
  LineSeries,
  type IChartApi,
  type SeriesMarker,
  type Time,
  type UTCTimestamp,
} from "lightweight-charts";
import { useEffect, useRef, useState } from "react";
import type { Candle, Point, Report, ReportFill } from "../backtest";

export const SERIES_COLORS = ["#4f8cff", "#f0b429", "#c792ea", "#26a69a", "#ef8a50", "#8ab4ff"];

export function toTime(iso: string): UTCTimestamp {
  return Math.floor(Date.parse(iso) / 1000) as UTCTimestamp;
}

/** Points as chart data: sorted, one per second (last wins), gaps dropped. */
export function lineData(points: Point[], map: (v: number) => number = (v) => v) {
  const byTime = new Map<number, number>();
  for (const [t, v] of points) if (v !== null) byTime.set(toTime(t), map(v));
  return [...byTime.entries()]
    .sort((a, b) => a[0] - b[0])
    .map(([time, value]) => ({ time: time as UTCTimestamp, value }));
}

/** Index of the last candle starting at or before ``t`` (fills land on their candle). */
export function candleIndex(starts: number[], t: number): number {
  let lo = 0;
  let hi = starts.length - 1;
  if (hi < 0 || t < starts[0]!) return -1;
  while (lo < hi) {
    const mid = (lo + hi + 1) >> 1;
    if (starts[mid]! <= t) lo = mid;
    else hi = mid - 1;
  }
  return lo;
}

/** Buy/sell markers, at most one of each side per candle (labelled with the fill count). */
export function fillMarkers(candles: Candle[], fills: ReportFill[]): SeriesMarker<Time>[] {
  const starts = candles.map((c) => toTime(c[0]));
  const groups = new Map<string, { time: number; side: "buy" | "sell"; n: number }>();
  for (const f of fills) {
    const i = candleIndex(starts, toTime(f.ts));
    if (i < 0) continue;
    const key = `${i}:${f.side}`;
    const g = groups.get(key);
    if (g) g.n += 1;
    else groups.set(key, { time: starts[i]!, side: f.side, n: 1 });
  }
  return [...groups.values()]
    .sort((a, b) => a.time - b.time)
    .map((g) => ({
      time: g.time as UTCTimestamp,
      position: g.side === "buy" ? "belowBar" : "aboveBar",
      shape: g.side === "buy" ? "arrowUp" : "arrowDown",
      color: g.side === "buy" ? "#26a69a" : "#ef5350",
      text: g.n > 1 ? `${g.side === "buy" ? "B" : "S"}×${g.n}` : g.side === "buy" ? "B" : "S",
    }));
}

function useChart(build: (chart: IChartApi) => void, deps: unknown[]) {
  const el = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!el.current) return;
    const chart = createChart(el.current, {
      autoSize: true,
      layout: {
        background: { color: "transparent" },
        textColor: "#7d8696",
        attributionLogo: true,
        panes: { separatorColor: "#222a37" },
      },
      grid: { vertLines: { color: "#151a23" }, horzLines: { color: "#151a23" } },
      rightPriceScale: { borderColor: "#222a37" },
      timeScale: { borderColor: "#222a37", timeVisible: true },
      crosshair: { mode: 0 },
    });
    build(chart);
    chart.timeScale().fitContent();
    return () => chart.remove();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, deps);
  return el;
}

const PCT = { type: "custom" as const, formatter: (v: number) => `${(v * 100).toFixed(1)}%` };

export function EquityChart({ report }: { report: Report }) {
  const el = useChart(
    (chart) => {
      if (report.benchmark_equity.length) {
        chart
          .addSeries(LineSeries, {
            color: "#7d8696",
            lineWidth: 1,
            title: String(report.settings.benchmark ?? "benchmark"),
            priceLineVisible: false,
            lastValueVisible: false,
          })
          .setData(lineData(report.benchmark_equity));
      }
      chart
        .addSeries(LineSeries, {
          color: "#4f8cff",
          lineWidth: 2,
          title: "strategy",
          priceFormat: { type: "price", precision: 0, minMove: 1 },
        })
        .setData(lineData(report.equity));
      chart
        .addSeries(
          AreaSeries,
          {
            lineColor: "#ef5350",
            topColor: "rgba(239,83,80,0.05)",
            bottomColor: "rgba(239,83,80,0.35)",
            lineWidth: 1,
            invertFilledArea: true,
            priceFormat: PCT,
            priceLineVisible: false,
          },
          1,
        )
        .setData(lineData(report.drawdown));
      chart.panes()[1]?.setHeight(110);
    },
    [report],
  );
  return <div ref={el} className="bt-chart bt-chart-tall" />;
}

export function PriceChart({ report }: { report: Report }) {
  const symbols = Object.keys(report.prices);
  const [symbol, setSymbol] = useState(symbols[0] ?? "");
  const candles = report.prices[symbol] ?? [];
  const el = useChart(
    (chart) => {
      const series = chart.addSeries(CandlestickSeries, {
        upColor: "#26a69a",
        downColor: "#ef5350",
        borderVisible: false,
        wickUpColor: "#26a69a",
        wickDownColor: "#ef5350",
      });
      series.setData(
        candles.map(([t, open, high, low, close]) => ({ time: toTime(t), open, high, low, close })),
      );
      createSeriesMarkers(
        series,
        fillMarkers(
          candles,
          report.fills.filter((f) => f.symbol === symbol),
        ),
      );
    },
    [report, symbol],
  );
  if (!symbols.length) return null;
  return (
    <section className="panel">
      <header className="panel-head">
        <h2>Price and trades</h2>
        {symbols.length > 1 && (
          <div className="seg" role="group" aria-label="Symbol">
            {symbols.map((s) => (
              <button key={s} className={s === symbol ? "on" : ""} onClick={() => setSymbol(s)}>
                {s}
              </button>
            ))}
          </div>
        )}
      </header>
      <div ref={el} className="bt-chart" />
      <p className="muted small bt-note">
        ▲ buys and ▼ sells. Long periods are shown as merged candles, so several fills can share
        one.
      </p>
    </section>
  );
}

export function PlotsChart({ plots }: { plots: Record<string, Point[]> }) {
  const names = Object.keys(plots);
  const el = useChart(
    (chart) => {
      names.forEach((name, i) => {
        chart
          .addSeries(LineSeries, {
            color: SERIES_COLORS[i % SERIES_COLORS.length],
            lineWidth: 2,
            title: name,
            priceLineVisible: false,
          })
          .setData(lineData(plots[name]!));
      });
    },
    [plots],
  );
  return <div ref={el} className="bt-chart" />;
}

export interface CompareSeries {
  name: string;
  points: Point[];
  start: number;
}

/** Runs overlaid as % return (so runs with different starting cash line up). */
export function CompareChart({ series }: { series: CompareSeries[] }) {
  const el = useChart(
    (chart) => {
      series.forEach((s, i) => {
        chart
          .addSeries(LineSeries, {
            color: SERIES_COLORS[i % SERIES_COLORS.length],
            lineWidth: 2,
            title: s.name,
            priceFormat: PCT,
            priceLineVisible: false,
          })
          .setData(lineData(s.points, (v) => v / s.start - 1));
      });
    },
    [series],
  );
  return <div ref={el} className="bt-chart bt-chart-tall" />;
}
