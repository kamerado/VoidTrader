import type { ReactNode } from "react";
import { Navigate, Route, Routes } from "react-router";
import { useAuth } from "./auth";
import { Layout } from "./components/Layout";
import { BacktestComparePage } from "./pages/BacktestComparePage";
import { BacktestReportPage } from "./pages/BacktestReportPage";
import { BotsPage } from "./pages/BotsPage";
import { ConnectPage } from "./pages/ConnectPage";
import { LiveBotPage } from "./pages/LiveBotPage";
import { ConsistencyPage } from "./pages/ConsistencyPage";
import { LiveBotsPage } from "./pages/LiveBotsPage";
import { LoginPage } from "./pages/LoginPage";
import { MarketsPage } from "./pages/MarketsPage";
import { PortfolioPage } from "./pages/PortfolioPage";
import { TradePage } from "./pages/TradePage";

function RequireAuth({ children }: { children: ReactNode }) {
  const { apiKey } = useAuth();
  return apiKey ? children : <Navigate to="/login" replace />;
}

export function App() {
  return (
    <Routes>
      <Route path="/login" element={<LoginPage />} />
      <Route
        element={
          <RequireAuth>
            <Layout />
          </RequireAuth>
        }
      >
        <Route index element={<Navigate to="/trade" replace />} />
        <Route path="/markets" element={<MarketsPage />} />
        <Route path="/trade" element={<TradePage />} />
        <Route path="/trade/:instrumentId" element={<TradePage />} />
        <Route path="/portfolio" element={<PortfolioPage />} />
        <Route path="/bots" element={<BotsPage />} />
        <Route path="/bots/compare" element={<BacktestComparePage />} />
        <Route path="/bots/runs/:runId" element={<BacktestReportPage />} />
        <Route path="/bots/:strategyId" element={<BotsPage />} />
        <Route path="/live" element={<LiveBotsPage />} />
        <Route path="/live/:botId" element={<LiveBotPage />} />
        <Route path="/live/:botId/checks/:runId" element={<ConsistencyPage />} />
        <Route path="/connect" element={<ConnectPage />} />
        <Route path="*" element={<Navigate to="/trade" replace />} />
      </Route>
    </Routes>
  );
}
