import { createContext, use, useCallback, useEffect, useMemo, useState, type ReactNode } from "react";
import { api, getStoredApiKey, LOGOUT_EVENT, storeApiKey } from "./api";

interface AuthState {
  apiKey: string | null;
  login: (key: string) => Promise<void>;
  logout: () => void;
}

const AuthContext = createContext<AuthState | null>(null);

export function AuthProvider({ children }: { children: ReactNode }) {
  const [apiKey, setApiKey] = useState<string | null>(() => getStoredApiKey());

  const logout = useCallback(() => {
    storeApiKey(null);
    setApiKey(null);
  }, []);

  const login = useCallback(async (key: string) => {
    await api.checkKey(key); // throws ApiError(401) on a bad key
    storeApiKey(key);
    setApiKey(key);
  }, []);

  useEffect(() => {
    window.addEventListener(LOGOUT_EVENT, logout);
    return () => window.removeEventListener(LOGOUT_EVENT, logout);
  }, [logout]);

  const value = useMemo(() => ({ apiKey, login, logout }), [apiKey, login, logout]);
  return <AuthContext value={value}>{children}</AuthContext>;
}

export function useAuth(): AuthState {
  const ctx = use(AuthContext);
  if (!ctx) throw new Error("useAuth must be used inside <AuthProvider>");
  return ctx;
}
