import { useQuery } from "@tanstack/react-query";
import {
  CandlestickSeries,
  createChart,
  CrosshairMode,
  HistogramSeries,
  LineSeries,
  LineStyle,
  TickMarkType,
  type CandlestickData,
  type IChartApi,
  type ISeriesApi,
  type LineData,
  type Time,
  type UTCTimestamp,
  type WhitespaceData,
} from "lightweight-charts";
import { useEffect, useRef, useState } from "react";
import { api, TIMEFRAMES, type Bar, type Instrument, type Timeframe } from "../api";
import { changePct, compactVolume, formatDecimal, formatPct, SOURCE_LABEL } from "../format";
import { useFeedStatuses, useQuote, useStreamState } from "../hooks";
import { ema, rsi, sma, vwap, type OhlcvPoint, type Series } from "../indicators";
import { stream } from "../stream";
import { usePersistentState, usePersistentString } from "../usePersistentState";
import { MarketStatus } from "./MarketStatus";
import { useOrderLines } from "./useOrderLines";

// Chart values are floats for drawing only; prices shown as text use the exact strings.

const C = {
  text: "#7d8696",
  grid: "#151a23",
  border: "#222a37",
  up: "#26a69a",
  down: "#ef5350",
  sma: "#f0b429",
  ema: "#b39dff",
  vwap: "#4f8cff",
  rsi: "#8ab4ff",
};

interface Indicators {
  volume: boolean;
  sma20: boolean;
  ema50: boolean;
  vwap: boolean;
  rsi14: boolean;
}

const INDICATOR_LABELS: [keyof Indicators, string][] = [
  ["volume", "Vol"],
  ["sma20", "SMA 20"],
  ["ema50", "EMA 50"],
  ["vwap", "VWAP"],
  ["rsi14", "RSI 14"],
];

interface Pt extends OhlcvPoint {
  time: UTCTimestamp;
  open: number;
}

interface Bundle {
  chart: IChartApi;
  candles: ISeriesApi<"Candlestick">;
  volume: ISeriesApi<"Histogram">;
  /** Background band behind pre-market / after-hours candles (stocks, intraday). */
  session: ISeriesApi<"Histogram">;
  sma: ISeriesApi<"Line">;
  ema: ISeriesApi<"Line">;
  vwap: ISeriesApi<"Line">;
  rsi: ISeriesApi<"Line"> | null;
}

const toPt = (b: Bar): Pt => ({
  time: Math.floor(Date.parse(b.t) / 1000) as UTCTimestamp,
  open: Number(b.o),
  high: Number(b.h),
  low: Number(b.l),
  close: Number(b.c),
  volume: Number(b.v),
});

const volPt = (p: Pt) => ({
  time: p.time,
  value: p.volume,
  color: p.close >= p.open ? "rgba(38,166,154,0.35)" : "rgba(239,83,80,0.35)",
});

const line = (pts: Pt[], values: Series): (LineData | WhitespaceData)[] =>
  pts.map((p, i) => (values[i] == null ? { time: p.time } : { time: p.time, value: values[i]! }));

/** VWAP restarts each trading day in the exchange's timezone: midnight UTC for crypto,
 *  midnight New York for US stocks (not 7–8 pm ET, mid after-hours). */
const sessionDays = new Map<string, (t: number) => string>();
function sessionDay(tz: string): (t: number) => string {
  let fn = sessionDays.get(tz);
  if (!fn) {
    const fmt = new Intl.DateTimeFormat("en-CA", { timeZone: tz, dateStyle: "short" });
    fn = (t: number) => fmt.format(new Date(t * 1000));
    sessionDays.set(tz, fn);
  }
  return fn;
}
// All exchanges currently in the instrument master are crypto (UTC) or US (New York).
const exchangeTz = (inst: Instrument) =>
  inst.asset_class === "crypto" ? "UTC" : "America/New_York";
const decimals = (tick: string) => (tick.includes(".") ? tick.split(".")[1]!.length : 0);

function timeLabel(time: Time, tf: Timeframe): string {
  const d = new Date((time as number) * 1000);
  if (tf === "1d") return d.toLocaleDateString(undefined, { timeZone: "UTC", dateStyle: "medium" });
  return d.toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });
}

function tickLabel(time: Time, type: TickMarkType, tf: Timeframe): string {
  const d = new Date((time as number) * 1000);
  const tz = tf === "1d" ? "UTC" : undefined;
  switch (type) {
    case TickMarkType.Year:
      return d.toLocaleDateString(undefined, { timeZone: tz, year: "numeric" });
    case TickMarkType.Month:
      return d.toLocaleDateString(undefined, { timeZone: tz, month: "short" });
    case TickMarkType.DayOfMonth:
      return d.toLocaleDateString(undefined, { timeZone: tz, day: "numeric", month: "short" });
    default:
      return d.toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" });
  }
}

const nyClock = new Intl.DateTimeFormat("en-US", {
  timeZone: "America/New_York",
  hour: "2-digit",
  minute: "2-digit",
  hourCycle: "h23",
});

/** Is this bar (start time, unix seconds) outside regular US hours (09:30-16:00 ET)?
 *  Early-close days (13:00) aren't distinguished here. */
export function isExtendedHours(time: number): boolean {
  const parts = nyClock.formatToParts(new Date(time * 1000));
  const h = Number(parts.find((x) => x.type === "hour")?.value);
  const m = Number(parts.find((x) => x.type === "minute")?.value);
  const minutes = h * 60 + m;
  return minutes < 9 * 60 + 30 || minutes >= 16 * 60;
}

export function PriceChart({ instrument }: { instrument: Instrument }) {
  const [tf, setTf] = usePersistentString<Timeframe>("vt.chart.tf", "5m", TIMEFRAMES);
  const [ind, setInd] = usePersistentState<Indicators>("vt.chart.indicators", {
    volume: true,
    sma20: true,
    ema50: false,
    vwap: false,
    rsi14: false,
  });
  const quote = useQuote(instrument.id);
  const statuses = useFeedStatuses();
  const { generation } = useStreamState();

  const container = useRef<HTMLDivElement>(null);
  const bundle = useRef<Bundle | null>(null);
  const pts = useRef<Pt[]>([]);
  const loadedKey = useRef<string>("");
  const indRef = useRef(ind);
  const [legend, setLegend] = useState<Pt | null>(null);
  const [live, setLive] = useState<{ key: string; pt: Pt } | null>(null);
  /** True when the newest candles are scrolled off the right edge. */
  const [scrolledBack, setScrolledBack] = useState(false);

  const bars = useQuery({
    queryKey: ["bars", instrument.id, tf],
    queryFn: ({ signal }) => api.bars(instrument.id, tf, 1000, signal),
    staleTime: 0,
    refetchOnWindowFocus: false,
  });
  const { refetch } = bars;

  // ---------------------------------------------------------------- create chart once
  useEffect(() => {
    const el = container.current;
    if (!el) return;
    const chart = createChart(el, {
      autoSize: true,
      layout: {
        background: { color: "transparent" },
        textColor: C.text,
        fontFamily: "Inter, system-ui, sans-serif",
        panes: { separatorColor: C.border },
        attributionLogo: true,
      },
      grid: { vertLines: { color: C.grid }, horzLines: { color: C.grid } },
      rightPriceScale: { borderColor: C.border },
      // rightOffset: a few empty bars after the newest one, also used by "jump to latest".
      timeScale: {
        borderColor: C.border,
        timeVisible: true,
        secondsVisible: false,
        rightOffset: 6,
      },
      crosshair: { mode: CrosshairMode.Normal },
    });
    const precision = decimals(instrument.tick_size);
    const sessionBand = chart.addSeries(HistogramSeries, {
      priceScaleId: "session",
      lastValueVisible: false,
      priceLineVisible: false,
      base: 0,
    });
    chart
      .priceScale("session")
      .applyOptions({ scaleMargins: { top: 0, bottom: 0 }, visible: false });
    const candles = chart.addSeries(CandlestickSeries, {
      upColor: C.up,
      downColor: C.down,
      wickUpColor: C.up,
      wickDownColor: C.down,
      borderVisible: false,
      priceFormat: { type: "price", precision, minMove: Number(instrument.tick_size) || 0.01 },
    });
    candles.priceScale().applyOptions({ scaleMargins: { top: 0.08, bottom: 0.22 } });
    const volume = chart.addSeries(HistogramSeries, {
      priceScaleId: "vol",
      priceFormat: { type: "volume" },
      lastValueVisible: false,
      priceLineVisible: false,
    });
    chart.priceScale("vol").applyOptions({ scaleMargins: { top: 0.82, bottom: 0 } });
    const mkLine = (color: string) =>
      chart.addSeries(LineSeries, {
        color,
        lineWidth: 1,
        priceLineVisible: false,
        lastValueVisible: false,
        crosshairMarkerVisible: false,
        priceFormat: { type: "price", precision, minMove: Number(instrument.tick_size) || 0.01 },
      });
    bundle.current = {
      session: sessionBand,
      chart,
      candles,
      volume,
      sma: mkLine(C.sma),
      ema: mkLine(C.ema),
      vwap: mkLine(C.vwap),
      rsi: null,
    };
    // scrollPosition() = bars between the newest candle and the right edge; negative when
    // the newest candles are off-screen (the user scrolled back in time).
    const timeScale = chart.timeScale();
    timeScale.subscribeVisibleLogicalRangeChange(() =>
      setScrolledBack(timeScale.scrollPosition() < -1),
    );
    chart.subscribeCrosshairMove((param) => {
      const d = param.time
        ? (param.seriesData.get(candles) as CandlestickData | undefined)
        : undefined;
      if (!d) {
        setLegend(null);
        return;
      }
      const p = pts.current.find((x) => x.time === d.time);
      setLegend(p ?? null);
    });
    return () => {
      chart.remove();
      bundle.current = null;
    };
  }, [instrument.id, instrument.tick_size]);

  // Working orders / average cost as lines; drag to modify; Alt+click → ticket price.
  useOrderLines(bundle, container, instrument);

  // Stocks on intraday timeframes: shade candles outside 09:30-16:00 New York.
  const shadeSessions =
    (instrument.asset_class === "equity" || instrument.asset_class === "etf") && tf !== "1d";
  const shade = (p: Pt) =>
    shadeSessions && isExtendedHours(p.time)
      ? { time: p.time, value: 1, color: "rgba(240,180,41,0.07)" }
      : { time: p.time };

  // ---------------------------------------------------------------- helpers
  const redrawIndicators = (onlyLast: boolean) => {
    const b = bundle.current;
    if (!b) return;
    const data = pts.current;
    const closes = data.map((p) => p.close);
    const show = indRef.current;
    const set = (s: ISeriesApi<"Line">, values: Series) => {
      if (onlyLast) {
        const i = data.length - 1;
        if (i >= 0 && values[i] != null) s.update({ time: data[i]!.time, value: values[i]! });
      } else s.setData(line(data, values));
    };
    if (show.sma20) set(b.sma, sma(closes, 20));
    if (show.ema50) set(b.ema, ema(closes, 50));
    if (show.vwap && tf !== "1d") set(b.vwap, vwap(data, sessionDay(exchangeTz(instrument))));
    if (show.rsi14 && b.rsi) set(b.rsi, rsi(closes, 14));
  };

  const applyIndicatorVisibility = () => {
    const b = bundle.current;
    if (!b) return;
    const show = indRef.current;
    b.volume.applyOptions({ visible: show.volume });
    b.sma.applyOptions({ visible: show.sma20 });
    b.ema.applyOptions({ visible: show.ema50 });
    b.vwap.applyOptions({ visible: show.vwap && tf !== "1d" });
    if (show.rsi14 && !b.rsi) {
      const r = b.chart.addSeries(
        LineSeries,
        { color: C.rsi, lineWidth: 1, priceLineVisible: false, lastValueVisible: true },
        1,
      );
      for (const level of [70, 30]) {
        r.createPriceLine({
          price: level,
          color: C.border,
          lineStyle: LineStyle.Dashed,
          lineWidth: 1,
          axisLabelVisible: false,
        });
      }
      b.chart.panes()[1]?.setHeight(110);
      b.rsi = r;
    } else if (!show.rsi14 && b.rsi) {
      b.chart.removeSeries(b.rsi);
      b.chart.removePane(1);
      b.rsi = null;
    }
  };

  // ---------------------------------------------------------------- history → chart
  useEffect(() => {
    const b = bundle.current;
    const data = bars.data;
    if (!b || !data || data.instrument_id !== instrument.id || data.timeframe !== tf) return;
    const key = `${instrument.id}|${tf}`;
    pts.current = data.bars.map(toPt);
    b.chart.applyOptions({
      localization: { timeFormatter: (t: Time) => timeLabel(t, tf) },
      timeScale: { tickMarkFormatter: (t: Time, type: TickMarkType) => tickLabel(t, type, tf) },
    });
    b.candles.setData(pts.current);
    b.volume.setData(pts.current.map(volPt));
    b.session.setData(pts.current.map(shade));
    applyIndicatorVisibility();
    redrawIndicators(false);
    if (loadedKey.current !== key) {
      const n = pts.current.length;
      b.chart.timeScale().setVisibleLogicalRange({ from: Math.max(0, n - 160), to: n + 6 });
      loadedKey.current = key;
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [bars.data]);

  // ---------------------------------------------------------------- indicator toggles
  useEffect(() => {
    indRef.current = ind;
    applyIndicatorVisibility();
    redrawIndicators(false);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [ind, tf]);

  // ---------------------------------------------------------------- live bars
  useEffect(() => {
    const key = `${instrument.id}|${tf}`;
    return stream.subscribeBars(instrument.id, tf, (bar) => {
      const b = bundle.current;
      if (!b || loadedKey.current !== key) return; // history for this view not drawn yet
      const p = toPt(bar);
      const data = pts.current;
      const last = data.at(-1);
      if (last && p.time < last.time) return;
      if (last && p.time === last.time) data[data.length - 1] = p;
      else data.push(p);
      b.candles.update(p);
      b.volume.update(volPt(p));
      b.session.update(shade(p));
      redrawIndicators(true);
      setLive({ key, pt: p });
    });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [instrument.id, tf]);

  // After a reconnect, reload history so the gap while offline is filled in.
  const seenGeneration = useRef(generation);
  useEffect(() => {
    if (generation !== seenGeneration.current) {
      const first = seenGeneration.current === 0;
      seenGeneration.current = generation;
      if (!first) void refetch();
    }
  }, [generation, refetch]);

  // ---------------------------------------------------------------- render
  const pct = changePct(quote?.last, quote?.ref_price);
  const status = quote ? statuses[quote.source] : undefined;
  const histLast = bars.data?.bars.at(-1);
  const lastPt =
    live && live.key === `${instrument.id}|${tf}` ? live.pt : histLast ? toPt(histLast) : null;
  const shown = legend ?? lastPt;
  const noData = bars.data && bars.data.bars.length === 0;

  return (
    <section className="panel chart-panel">
      <header className="chart-head">
        <div className="chart-title">
          <h1>{instrument.symbol}</h1>
          <span className="muted">
            {instrument.name} · {instrument.exchange_code}
          </span>
          <MarketStatus instrument={instrument} />
        </div>
        <div className="chart-quote">
          <span className="price">{formatDecimal(quote?.last)}</span>
          <span className={pct === null ? "muted" : pct >= 0 ? "up" : "down"}>
            {formatPct(pct)}
            {quote?.ref_kind === "open_24h" ? " 24h" : ""}
          </span>
          <span className="muted small">
            Bid {formatDecimal(quote?.bid)} · Ask {formatDecimal(quote?.ask)}
          </span>
          {status && status.state !== "connected" && (
            <span className="badge warn" title={status.detail ?? undefined}>
              {SOURCE_LABEL[status.source] ?? status.source} feed {status.state}
            </span>
          )}
        </div>
      </header>

      <div className="chart-toolbar">
        <div className="seg" role="group" aria-label="Timeframe">
          {TIMEFRAMES.map((t) => (
            <button
              key={t}
              className={t === tf ? "on" : ""}
              aria-pressed={t === tf}
              onClick={() => setTf(t)}
            >
              {t}
            </button>
          ))}
        </div>
        <div className="seg" role="group" aria-label="Indicators">
          {INDICATOR_LABELS.map(([k, label]) => (
            <button
              key={k}
              className={ind[k] ? "on" : ""}
              aria-pressed={ind[k]}
              disabled={k === "vwap" && tf === "1d"}
              onClick={() => setInd({ ...ind, [k]: !ind[k] })}
            >
              {label}
            </button>
          ))}
        </div>
        {shown && (
          <div className="ohlc small">
            <span>
              O <b>{shown.open}</b>
            </span>
            <span>
              H <b>{shown.high}</b>
            </span>
            <span>
              L <b>{shown.low}</b>
            </span>
            <span>
              C <b className={shown.close >= shown.open ? "up" : "down"}>{shown.close}</b>
            </span>
            <span>
              V <b>{compactVolume(shown.volume)}</b>
            </span>
          </div>
        )}
      </div>

      <div className="chart-body">
        <div ref={container} className="chart-canvas" />
        {scrolledBack && (
          <button
            type="button"
            className="jump-latest"
            title="Scroll to the newest candles"
            onClick={() => bundle.current?.chart.timeScale().scrollToRealTime()}
          >
            Latest »
          </button>
        )}
        {bars.isPending && <div className="chart-overlay muted">Loading {tf} history…</div>}
        {bars.isError && (
          <div className="chart-overlay error">Could not load history: {bars.error.message}</div>
        )}
        {noData && (
          <div className="chart-overlay">
            <p>No price history available.</p>
            {bars.data?.errors.map((e) => (
              <p key={e} className="muted small">
                {e}
              </p>
            ))}
          </div>
        )}
      </div>
    </section>
  );
}
