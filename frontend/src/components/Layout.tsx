import { useQuery } from "@tanstack/react-query";
import { NavLink, Outlet } from "react-router";
import { api } from "../api";
import { useAuth } from "../auth";

const NAV = [
  { to: "/markets", label: "Markets" },
  { to: "/trade", label: "Trade" },
  { to: "/portfolio", label: "Portfolio" },
  { to: "/bots", label: "Bots" },
];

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
  const { logout } = useAuth();
  return (
    <div className="app">
      <header className="topbar">
        <div className="brand">
          <img src="/favicon.svg" alt="" width={22} height={22} />
          VoidTrader
          <span className="badge">PAPER</span>
        </div>
        <nav className="nav">
          {NAV.map((n) => (
            <NavLink key={n.to} to={n.to} className={({ isActive }) => (isActive ? "active" : "")}>
              {n.label}
            </NavLink>
          ))}
        </nav>
        <div className="topbar-right">
          <HealthDot />
          <button className="btn-ghost" onClick={logout}>
            Sign out
          </button>
        </div>
      </header>
      <main className="content">
        <Outlet />
      </main>
    </div>
  );
}
