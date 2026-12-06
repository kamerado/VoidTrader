// The selected paper account, its data queries, and live order/fill updates.

import { useQuery, useQueryClient } from "@tanstack/react-query";
import {
  createContext,
  use,
  useCallback,
  useEffect,
  useMemo,
  useState,
  type ReactNode,
} from "react";
import { broker, type Account, type Order } from "./api";
import { formatDecimal } from "./format";
import { stream, type AccountMessage } from "./stream";
import { useToast } from "./toast";

interface AccountState {
  accounts: Account[] | undefined;
  account: Account | undefined;
  accountId: string | undefined;
  select: (id: string) => void;
}

const AccountContext = createContext<AccountState | null>(null);

export const accountKeys = {
  all: ["accounts"] as const,
  one: (id: string) => ["account", id] as const,
  positions: (id: string) => ["positions", id] as const,
  orders: (id: string, status: string) => ["orders", id, status] as const,
  fills: (id: string) => ["fills", id] as const,
  activity: (id: string) => ["activity", id] as const,
  corporate: (id: string) => ["corporate", id] as const,
  equity: (id: string, range: string) => ["equity", id, range] as const,
};

const TYPE_LABEL: Record<Order["type"], string> = {
  market: "market",
  limit: "limit",
  stop: "stop",
  stop_limit: "stop-limit",
  trailing_stop: "trailing stop",
};

/** "Buy", "Sell", "Sell short" or "Buy to cover", from the side and position effect. */
export function sideLabel(side: Order["side"], effect: Order["position_effect"] | undefined) {
  if (side === "sell") return effect === "open" ? "Sell short" : "Sell";
  return effect === "close" ? "Buy to cover" : "Buy";
}

/** One-line description of an order for notifications: "Buy 0.01 BTC-USD limit @ 58,000". */
export function describeOrder(o: Order): string {
  const side = sideLabel(o.side, o.position_effect);
  if (o.type === "trailing_stop") {
    const trail = o.trail_percent ? `${o.trail_percent}%` : formatDecimal(o.trail_amount);
    return `${side} ${formatDecimal(o.qty)} ${o.symbol} trailing stop ${trail}`;
  }
  const price = o.type === "stop" ? o.stop_price : o.limit_price;
  return `${side} ${formatDecimal(o.qty)} ${o.symbol} ${TYPE_LABEL[o.type]}${price ? ` @ ${formatDecimal(price)}` : ""}`;
}

export function AccountProvider({ children }: { children: ReactNode }) {
  const qc = useQueryClient();
  const notify = useToast();
  const accountsQuery = useQuery({
    queryKey: accountKeys.all,
    queryFn: ({ signal }) => broker.accounts(signal),
    refetchInterval: 15_000,
  });
  const accounts = accountsQuery.data;
  // Remembered choice; validated against the loaded accounts below (falls back to the first).
  const [stored, setStored] = useState<string>(() => {
    try {
      return localStorage.getItem("vt.account") ?? "";
    } catch {
      return "";
    }
  });
  const select = useCallback((id: string) => {
    setStored(id);
    try {
      localStorage.setItem("vt.account", id);
    } catch {
      // storage unavailable — keep in memory only
    }
  }, []);
  const account = accounts?.find((a) => a.id === stored) ?? accounts?.[0];
  const accountId = account?.id;

  // Live updates: refresh account data and tell the user what happened.
  useEffect(() => {
    if (!accountId) return;
    const refresh = () => {
      for (const key of [
        accountKeys.all,
        accountKeys.one(accountId),
        accountKeys.positions(accountId),
        ["orders", accountId],
        accountKeys.fills(accountId),
        accountKeys.activity(accountId),
        accountKeys.corporate(accountId),
      ]) {
        void qc.invalidateQueries({ queryKey: key });
      }
    };
    return stream.subscribeAccount(accountId, (msg: AccountMessage) => {
      refresh();
      if (msg.type === "corporate") {
        notify("info", "Corporate action", msg.message);
      } else if (msg.type === "margin") {
        const title =
          msg.kind === "call"
            ? "Margin call"
            : msg.kind === "liquidation"
              ? "Positions liquidated"
              : "Margin call met";
        notify(msg.kind === "met" ? "success" : "error", title, msg.message);
      } else if (msg.type === "fill") {
        const f = msg.fill;
        const verb =
          f.side === "buy"
            ? f.position_effect === "close" || f.position_effect === "both"
              ? "Bought to cover"
              : "Bought"
            : f.position_effect === "open"
              ? "Sold short"
              : "Sold";
        notify(
          "success",
          `${verb} ${formatDecimal(f.qty)} ${f.symbol} @ ${formatDecimal(f.price)}`,
          `Fee ${formatDecimal(f.commission)} (${f.liquidity})` +
            (f.realized_pnl ? ` · Realized P&L ${formatDecimal(f.realized_pnl)}` : "") +
            (f.day_trade ? " · day trade" : ""),
        );
      } else if (msg.type === "order") {
        const o = msg.order;
        if (o.status === "rejected")
          notify("error", `Rejected: ${describeOrder(o)}`, o.reject_reason ?? "");
        else if (o.status === "expired") notify("info", `Expired: ${describeOrder(o)}`);
        else if (
          o.status === "canceled" &&
          o.reject_reason &&
          o.reject_reason !== "canceled by user"
        )
          notify("info", `Canceled: ${describeOrder(o)}`, o.reject_reason);
      }
    });
  }, [accountId, qc, notify]);

  const value = useMemo(
    () => ({ accounts, account, accountId, select }),
    [accounts, account, accountId, select],
  );
  return <AccountContext value={value}>{children}</AccountContext>;
}

export function useAccount(): AccountState {
  const ctx = use(AccountContext);
  if (!ctx) throw new Error("useAccount must be used inside <AccountProvider>");
  return ctx;
}

export function usePositions(accountId: string | undefined) {
  return useQuery({
    queryKey: accountKeys.positions(accountId ?? ""),
    queryFn: ({ signal }) => broker.positions(accountId!, signal),
    enabled: !!accountId,
  });
}

export function useOrders(accountId: string | undefined, status: "open" | "closed" | "all") {
  return useQuery({
    queryKey: accountKeys.orders(accountId ?? "", status),
    queryFn: ({ signal }) => broker.orders(accountId!, status, signal),
    enabled: !!accountId,
  });
}

export function useFills(accountId: string | undefined) {
  return useQuery({
    queryKey: accountKeys.fills(accountId ?? ""),
    queryFn: ({ signal }) => broker.fills(accountId!, signal),
    enabled: !!accountId,
  });
}

export function useCorporateActions(accountId: string | undefined) {
  return useQuery({
    queryKey: accountKeys.corporate(accountId ?? ""),
    queryFn: ({ signal }) => broker.corporateActions(accountId!, signal),
    enabled: !!accountId,
  });
}

export function useBrokerConfig() {
  return useQuery({
    queryKey: ["broker-config"],
    queryFn: ({ signal }) => broker.config(signal),
    staleTime: Infinity,
  });
}
