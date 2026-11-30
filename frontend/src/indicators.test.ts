import { describe, expect, it } from "vitest";
import { ema, rsi, sma, vwap } from "./indicators";

describe("indicators", () => {
  it("sma", () => {
    expect(sma([1, 2, 3, 4, 5], 3)).toEqual([null, null, 2, 3, 4]);
  });

  it("ema seeds with sma then smooths", () => {
    const out = ema([1, 2, 3, 4, 5], 3);
    expect(out.slice(0, 2)).toEqual([null, null]);
    expect(out[2]).toBe(2);
    expect(out[3]).toBeCloseTo(3); // 4*0.5 + 2*0.5
    expect(out[4]).toBeCloseTo(4);
  });

  it("rsi matches the textbook example", () => {
    // Wilder's classic 14-period example data (closing prices).
    const closes = [
      44.34, 44.09, 44.15, 43.61, 44.33, 44.83, 45.1, 45.42, 45.84, 46.08, 45.89, 46.03, 45.61,
      46.28, 46.28, 46.0, 46.03, 46.41, 46.22, 45.64,
    ];
    const out = rsi(closes, 14);
    expect(out[13]).toBeNull();
    expect(out[14]).toBeCloseTo(70.46, 2); // textbook shows 70.53 (rounds intermediate averages)
    expect(out[19]).toBeCloseTo(57.92, 0);
  });

  it("rsi handles flat and one-way markets", () => {
    expect(rsi([1, 1, 1, 1], 2).at(-1)).toBe(50);
    expect(rsi([1, 2, 3, 4], 2).at(-1)).toBe(100);
  });

  it("vwap re-anchors each session", () => {
    const bar = (time: number, price: number, volume: number) => ({
      time,
      high: price,
      low: price,
      close: price,
      volume,
    });
    const out = vwap([bar(0, 10, 1), bar(60, 20, 3), bar(86400, 50, 2)], (t) =>
      String(Math.floor(t / 86400)),
    );
    expect(out).toEqual([10, 17.5, 50]);
  });

  it("vwap for US stocks re-anchors at New York midnight, not UTC midnight", () => {
    const ny = new Intl.DateTimeFormat("en-CA", { timeZone: "America/New_York", dateStyle: "short" });
    const key = (t: number) => ny.format(new Date(t * 1000));
    const t = (iso: string) => Date.parse(iso) / 1000;
    const bar = (time: number, price: number) => ({ time, high: price, low: price, close: price, volume: 1 });
    // 23:30Z and 00:30Z are the same New York evening (after-hours) → same session.
    const out = vwap(
      [bar(t("2026-11-30T23:30:00Z"), 10), bar(t("2026-12-01T00:30:00Z"), 20), bar(t("2026-12-01T14:30:00Z"), 40)],
      key,
    );
    expect(out).toEqual([10, 15, 40]);
  });
});
