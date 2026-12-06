import { vi } from "vitest";

/** Minimal stand-in for the browser WebSocket used by StreamClient. */
export class FakeSocket {
  static readonly OPEN = 1;
  static instances: FakeSocket[] = [];
  readyState = 0;
  sent: unknown[] = [];
  onopen: (() => void) | null = null;
  onmessage: ((ev: { data: string }) => void) | null = null;
  onclose: ((ev: { code: number }) => void) | null = null;

  constructor(public url: string) {
    FakeSocket.instances.push(this);
  }
  send(data: string) {
    this.sent.push(JSON.parse(data));
  }
  close(code = 1000) {
    this.readyState = 3;
    this.onclose?.({ code });
  }
  // test helpers
  open() {
    this.readyState = 1;
    this.onopen?.();
  }
  receive(msg: unknown) {
    this.onmessage?.({ data: JSON.stringify(msg) });
  }
}

/** The mocked chart's time axis, so tests can simulate scrolling. */
export const fakeTimeScale = {
  position: 0,
  rangeHandlers: [] as (() => void)[],
  setVisibleLogicalRange: vi.fn(),
  fitContent: vi.fn(),
  scrollToRealTime: vi.fn(() => fakeTimeScale.scrollTo(0)),
  scrollPosition: () => fakeTimeScale.position,
  subscribeVisibleLogicalRangeChange: (h: () => void) => fakeTimeScale.rangeHandlers.push(h),
  /** Simulate the user scrolling: negative = newest candles off-screen to the right. */
  scrollTo(position: number) {
    fakeTimeScale.position = position;
    fakeTimeScale.rangeHandlers.forEach((h) => h());
  },
  reset() {
    fakeTimeScale.position = 0;
    fakeTimeScale.rangeHandlers = [];
    fakeTimeScale.scrollToRealTime.mockClear();
  },
};

/** lightweight-charts draws on <canvas>, which jsdom lacks — replace it with no-ops. */
export function chartLibraryMock() {
  const scale = () => ({ applyOptions: vi.fn() });
  const series = () => ({
    setData: vi.fn(),
    update: vi.fn(),
    applyOptions: vi.fn(),
    priceScale: scale,
    createPriceLine: vi.fn(() => ({ applyOptions: vi.fn() })),
    removePriceLine: vi.fn(),
    priceToCoordinate: vi.fn(() => null),
    coordinateToPrice: vi.fn(() => null),
  });
  return {
    createChart: () => ({
      addSeries: series,
      priceScale: scale,
      subscribeCrosshairMove: vi.fn(),
      applyOptions: vi.fn(),
      timeScale: () => fakeTimeScale,
      panes: () => [],
      removeSeries: vi.fn(),
      removePane: vi.fn(),
      remove: vi.fn(),
    }),
    CandlestickSeries: {},
    HistogramSeries: {},
    LineSeries: {},
    BaselineSeries: {},
    AreaSeries: {},
    createSeriesMarkers: vi.fn(() => ({ setMarkers: vi.fn(), detach: vi.fn() })),
    CrosshairMode: { Normal: 0 },
    LineStyle: { Solid: 0, Dotted: 1, Dashed: 2, LargeDashed: 3, SparseDotted: 4 },
    TickMarkType: { Year: 0, Month: 1, DayOfMonth: 2, Time: 3, TimeWithSeconds: 4 },
  };
}
