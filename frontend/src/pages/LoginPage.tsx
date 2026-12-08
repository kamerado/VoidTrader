import { useQuery } from "@tanstack/react-query";
import { useState, type FormEvent } from "react";
import { Link, Navigate, useLocation } from "react-router";
import { api, ApiError } from "../api";
import { useAuth } from "../auth";

function message(err: unknown, fallback: string): string {
  if (err instanceof ApiError) return err.message || fallback;
  return "Could not reach the server. Try again in a moment.";
}

export function SiteNotice() {
  const config = useQuery({ queryKey: ["auth-config"], queryFn: api.authConfig, retry: false });
  const notice = config.data?.site_notice;
  return notice ? (
    <div className="site-notice" role="note">
      {notice}
    </div>
  ) : null;
}

/** Sign in, or sign up when the admin allows it (/signup). */
export function LoginPage() {
  const { user, login, signup } = useAuth();
  const signingUp = useLocation().pathname === "/signup";
  const config = useQuery({ queryKey: ["auth-config"], queryFn: api.authConfig, retry: false });
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [confirm, setConfirm] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [pending, setPending] = useState(false);
  const [busy, setBusy] = useState(false);

  if (user) return <Navigate to="/trade" replace />;
  const open = config.data?.signup_enabled ?? false;
  const minLength = config.data?.password_min_length ?? 10;

  async function onSubmit(e: FormEvent) {
    e.preventDefault();
    setError(null);
    if (signingUp && password !== confirm) {
      setError("The passwords don't match.");
      return;
    }
    setBusy(true);
    try {
      if (signingUp) {
        const active = await signup(username.trim(), password);
        if (!active) setPending(true);
      } else {
        await login(username.trim(), password);
      }
    } catch (err) {
      setError(
        message(err, signingUp ? "Could not create the account." : "Could not sign in."),
      );
    } finally {
      setBusy(false);
    }
  }

  if (pending) {
    return (
      <div className="login">
        <div className="panel login-card">
          <div className="brand">
            <img src="/favicon.svg" alt="" width={28} height={28} />
            VoidTrader
          </div>
          <p>Your account was created. The admin needs to approve it before you can sign in.</p>
          <Link to="/login">Back to sign in</Link>
        </div>
      </div>
    );
  }

  return (
    <div className="login">
      <form className="panel login-card" onSubmit={onSubmit}>
        <div className="brand">
          <img src="/favicon.svg" alt="" width={28} height={28} />
          VoidTrader
          <span className="badge">PAPER</span>
        </div>
        <SiteNotice />
        <p className="muted">
          {signingUp
            ? "Create an account. Everything here is simulated: no real money is involved."
            : "Sign in to your paper-trading account."}
        </p>
        {signingUp && !open && config.isSuccess ? (
          <>
            <p className="error">Sign-ups are closed right now.</p>
            <Link to="/login">Back to sign in</Link>
          </>
        ) : (
          <>
            <label htmlFor="username">Username</label>
            <input
              id="username"
              autoComplete="username"
              value={username}
              onChange={(e) => setUsername(e.target.value)}
              maxLength={32}
              autoFocus
            />
            <label htmlFor="password">Password</label>
            <input
              id="password"
              type="password"
              autoComplete={signingUp ? "new-password" : "current-password"}
              value={password}
              onChange={(e) => setPassword(e.target.value)}
            />
            {signingUp && (
              <>
                <label htmlFor="confirm">Repeat password</label>
                <input
                  id="confirm"
                  type="password"
                  autoComplete="new-password"
                  value={confirm}
                  onChange={(e) => setConfirm(e.target.value)}
                />
                <p className="muted small">
                  At least {minLength} characters. Usernames: 3–32 letters, digits, &quot;.&quot;,
                  &quot;_&quot; or &quot;-&quot;.
                </p>
              </>
            )}
            {error && (
              <p className="error" role="alert">
                {error}
              </p>
            )}
            <button
              className="btn-primary"
              type="submit"
              disabled={busy || !username.trim() || !password}
            >
              {busy ? "One moment…" : signingUp ? "Create account" : "Sign in"}
            </button>
            {signingUp ? (
              <p className="small muted">
                Have an account? <Link to="/login">Sign in</Link>
              </p>
            ) : (
              open && (
                <p className="small muted">
                  New here? <Link to="/signup">Create an account</Link>
                </p>
              )
            )}
          </>
        )}
      </form>
    </div>
  );
}
