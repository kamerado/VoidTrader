import type { AssetClass } from "./api";

export const ASSET_CLASS_LABEL: Record<AssetClass, string> = {
  equity: "Stock",
  etf: "ETF",
  crypto: "Crypto",
  forex: "Forex",
  future: "Future",
  option: "Option",
  index: "Index",
};

export const SOURCE_LABEL: Record<string, string> = {
  coinbase: "Crypto",
  alpaca: "Stocks",
};

/** Adds thousands separators to a decimal string without converting to a float. */
export function formatDecimal(value: string | null | undefined): string {
  if (value == null || value === "") return "—";
  const negative = value.startsWith("-");
  const [int = "0", frac] = (negative ? value.slice(1) : value).split(".");
  const grouped = int.replace(/\B(?=(\d{3})+(?!\d))/g, ",");
  return `${negative ? "-" : ""}${grouped}${frac !== undefined ? `.${frac}` : ""}`;
}

/** Percent change of last vs reference (display only, so float precision is fine). */
export function changePct(last: string | null | undefined, ref: string | null | undefined) {
  if (!last || !ref) return null;
  const r = Number(ref);
  if (!r) return null;
  return ((Number(last) - r) / r) * 100;
}

export function formatPct(pct: number | null): string {
  if (pct === null || !Number.isFinite(pct)) return "—";
  return `${pct >= 0 ? "+" : ""}${pct.toFixed(2)}%`;
}

export function compactVolume(v: number): string {
  if (v >= 1e9) return `${(v / 1e9).toFixed(2)}B`;
  if (v >= 1e6) return `${(v / 1e6).toFixed(2)}M`;
  if (v >= 1e3) return `${(v / 1e3).toFixed(2)}K`;
  return v.toFixed(v < 10 ? 4 : 2).replace(/\.?0+$/, "");
}
