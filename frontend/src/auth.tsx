import { createContext, use, useCallback, useEffect, useMemo, useState, type ReactNode } from "react";
import { api, ApiError, LOGOUT_EVENT, type Me } from "./api";

interface AuthState {
  /** undefined while checking whether the browser is already signed in. */
  user: Me | null | undefined;
  login: (username: string, password: string) => Promise<void>;
  /** Returns false when the account waits for the admin's approval. */
  signup: (username: string, password: string, displayName?: string) => Promise<boolean>;
  logout: () => Promise<void>;
  refresh: () => Promise<void>;
}

const AuthContext = createContext<AuthState | null>(null);

export function AuthProvider({ children }: { children: ReactNode }) {
  const [user, setUser] = useState<Me | null | undefined>(undefined);

  const refresh = useCallback(
    () =>
      api.me().then(setUser, (err: unknown) => {
        if (err instanceof ApiError && err.status === 401) setUser(null);
        else setUser((u) => (u === undefined ? null : u)); // offline: keep what we know
      }),
    [],
  );

  // Am I signed in? Only a 401 means no; if the server can't be reached (restarting),
  // keep showing "Loading…" and ask again rather than sending people to the sign-in page.
  useEffect(() => {
    let live = true;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const check = (attempt: number) => {
      api.me().then(
        (me) => live && setUser(me),
        (err: unknown) => {
          if (!live) return;
          if ((err instanceof ApiError && err.status === 401) || attempt >= 10) setUser(null);
          else timer = setTimeout(() => check(attempt + 1), Math.min(5000, 500 * 2 ** attempt));
        },
      );
    };
    check(0);
    return () => {
      live = false;
      clearTimeout(timer);
    };
  }, []);

  const login = useCallback(async (username: string, password: string) => {
    setUser(await api.login(username, password)); // throws ApiError on failure
  }, []);

  const signup = useCallback(async (username: string, password: string, displayName?: string) => {
    const me = await api.signup(username, password, displayName);
    // 202: created but not active until approved — we are not signed in.
    const active = await api.me().then(
      () => true,
      () => false,
    );
    if (active) setUser(me);
    return active;
  }, []);

  const logout = useCallback(async () => {
    try {
      await api.logout();
    } catch {
      // signed out locally either way
    }
    setUser(null);
  }, []);

  useEffect(() => {
    const onLogout = () => setUser(null); // a request came back 401: the session ended
    window.addEventListener(LOGOUT_EVENT, onLogout);
    return () => window.removeEventListener(LOGOUT_EVENT, onLogout);
  }, []);

  const value = useMemo(
    () => ({ user, login, signup, logout, refresh }),
    [user, login, signup, logout, refresh],
  );
  return <AuthContext value={value}>{children}</AuthContext>;
}

/** The auth state, or null outside an <AuthProvider> (components rendered on their own). */
export function useMaybeAuth(): AuthState | null {
  return use(AuthContext);
}

export function useAuth(): AuthState {
  const ctx = use(AuthContext);
  if (!ctx) throw new Error("useAuth must be used inside <AuthProvider>");
  return ctx;
}
