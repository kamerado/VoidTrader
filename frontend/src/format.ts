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
