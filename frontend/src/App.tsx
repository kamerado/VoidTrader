import type { ReactNode } from "react";
import { Navigate, Route, Routes } from "react-router";
import { useAuth } from "./auth";
import { Layout } from "./components/Layout";
import { ComingSoon } from "./pages/ComingSoon";
import { LoginPage } from "./pages/LoginPage";
import { MarketsPage } from "./pages/MarketsPage";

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
        <Route index element={<Navigate to="/markets" replace />} />
        <Route path="/markets" element={<MarketsPage />} />
        <Route
          path="/trade"
          element={
            <ComingSoon title="Trade" phase="Phase 2–3">
              Order ticket, positions, open orders and the trade blotter.
            </ComingSoon>
          }
        />
        <Route
          path="/portfolio"
          element={
            <ComingSoon title="Portfolio" phase="Phase 3">
              Paper balance, equity curve, allocation and daily P&L.
            </ComingSoon>
          }
        />
        <Route
          path="/bots"
          element={
            <ComingSoon title="Bots" phase="Phase 5–6">
              Strategy editor, backtester and live paper bots.
            </ComingSoon>
          }
        />
        <Route path="*" element={<Navigate to="/markets" replace />} />
      </Route>
    </Routes>
  );
}
