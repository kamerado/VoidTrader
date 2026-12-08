import { useQuery } from "@tanstack/react-query";
import { useEffect } from "react";
import { Link, NavLink, Outlet } from "react-router";
import { api } from "../api";
import { useAuth } from "../auth";
import { SOURCE_LABEL } from "../format";
import { useFeedStatuses, useStreamState } from "../hooks";
import { stream } from "../stream";
import { AccountProvider, useAccount } from "../account";
import { SiteNotice } from "../pages/LoginPage";
import { liveSummary, money, useLivePositions } from "./AccountPanel";

const NAV = [
  { to: "/trade", label: "Trade" },
  { to: "/markets", label: "Markets" },
  { to: "/portfolio", label: "Portfolio" },
  { to: "/bots", label: "Bots" },
  { to: "/live", label: "Live" },
  { to: "/connect", label: "Connect" },
];

const FEED_CLASS: Record<string, string> = {
  connected: "dot-ok",
  idle: "dot-idle",
  connecting: "dot-warn",
  disconnected: "dot-bad",
  disabled: "dot-off",
};

/** One dot per market-data source, plus a warning while the live stream is down. */
function FeedBadges() {
  const statuses = useFeedStatuses();
  const { state } = useStreamState();
  if (state === "connecting" || state === "closed") {
    return (
      <span className="health" title="Live data connection to the backend">
        <span className="dot dot-warn" /> Reconnecting…
      </span>
    );
  }
  return (
    <>
      {Object.values(statuses)
        .sort((a, b) => a.source.localeCompare(b.source))
        .map((s) => (
          <span
            key={s.source}
            className="health"
            title={`${SOURCE_LABEL[s.source] ?? s.source} data (${s.source}): ${s.state}${s.detail ? ` — ${s.detail}` : ""}`}
          >
            <span className={`dot ${FEED_CLASS[s.state] ?? ""}`} />
            {SOURCE_LABEL[s.source] ?? s.source}
          </span>
        ))}
    </>
  );
}

function HealthDot() {
  const { data, isError } = useQuery({
    queryKey: ["health"],
    queryFn: ({ signal }) => api.health(signal),
    refetchInterval: 15_000,
    retry: false,
  });
  const ok = !isError && data?.status === "ok";
  const title = isError
    ? "Backend unreachable"
    : data
      ? `Backend ${data.status} · v${data.version} · ${Object.entries(data.checks)
          .map(([k, v]) => `${k}: ${v}`)
          .join(", ")}`
      : "Checking backend…";
  return (
    <span className="health" title={title}>
      <span className={`dot ${data || isError ? (ok ? "dot-ok" : "dot-bad") : ""}`} />
      {ok ? "Connected" : isError ? "Offline" : data ? "Degraded" : "…"}
    </span>
  );
}

export function Layout() {
  const { user, logout } = useAuth();
  const userId = user?.id;

  useEffect(() => {
    if (!userId) return;
    stream.start(userId);
    return () => stream.stop();
  }, [userId]);
  const nav = user?.is_admin ? [...NAV, { to: "/admin", label: "Admin" }] : NAV;

  return (
    <AccountProvider>
      <div className="app">
        <header className="topbar">
          <div className="brand">
            <img src="/favicon.svg" alt="" width={22} height={22} />
            VoidTrader
            <span className="badge">PAPER</span>
          </div>
          <nav className="nav">
            {nav.map((n) => (
              <NavLink
                key={n.to}
                to={n.to}
                className={({ isActive }) => (isActive ? "active" : "")}
              >
                {n.label}
              </NavLink>
            ))}
          </nav>
          <div className="topbar-right">
            <AccountSwitcher />
            <span className="hide-narrow feeds">
              <FeedBadges />
            </span>
            <HealthDot />
            <Link className="btn-ghost user-link" to="/profile" title="Profile and password">
              {user?.display_name || user?.username}
            </Link>
            <button className="btn-ghost" onClick={() => void logout()}>
              Sign out
            </button>
          </div>
        </header>
        <SiteNotice />
        <main className="content">
          <Outlet />
        </main>
      </div>
    </AccountProvider>
  );
}

/** Account picker with live equity and today's P&L. */
function AccountSwitcher() {
  const { accounts, account, select } = useAccount();
  const live = useLivePositions(account?.id) ?? [];
  if (!accounts || !account) return null;
  const s = liveSummary(account, live);
  return (
    <div className="account-switcher">
      <select
        value={account.id}
        onChange={(e) => select(e.target.value)}
        aria-label="Paper account"
      >
        {accounts.map((a) => (
          <option key={a.id} value={a.id}>
            {a.name}
          </option>
        ))}
      </select>
      <span className="acct-equity" title="Equity (live)">
        {money(s.equity)}
      </span>
      {s.day !== null && (
        <span
          className={`small ${s.day > 0 ? "up" : s.day < 0 ? "down" : "muted"}`}
          title="Today's P&L"
        >
          {money(s.day, true)}
        </span>
      )}
    </div>
  );
}
