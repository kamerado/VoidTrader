import { useState, type FormEvent } from "react";
import { api, ApiError } from "../api";
import { useAuth } from "../auth";
import { useToast } from "../toast";

export function ProfilePage() {
  const { user } = useAuth();
  const toast = useToast();
  const [current, setCurrent] = useState("");
  const [next, setNext] = useState("");
  const [confirm, setConfirm] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  if (!user) return null;

  async function onSubmit(e: FormEvent) {
    e.preventDefault();
    setError(null);
    if (next !== confirm) {
      setError("The new passwords don't match.");
      return;
    }
    setBusy(true);
    try {
      await api.changePassword(current, next);
      setCurrent("");
      setNext("");
      setConfirm("");
      toast("success", "Password changed", "Other browsers were signed out.");
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Could not change the password.");
    } finally {
      setBusy(false);
    }
  }

  return (
    <section className="page profile">
      <div className="page-head">
        <h1>Profile</h1>
        <p className="muted">
          Signed in as <strong>{user.username}</strong>
          {user.is_admin ? " (admin)" : ""}.
        </p>
      </div>
      <section className="panel">
        <header className="panel-head">
          <h2>Your account</h2>
        </header>
        <div className="pad">
          <p>
            Strategy code:{" "}
            {user.can_run_code
              ? "you can write your own strategies."
              : "you can use the built-in strategy library and tune its parameters. Ask the admin if you need to write your own code."}
          </p>
          <p className="muted small">
            Member since {new Date(user.created_at).toLocaleDateString()}
            {user.last_login_at
              ? ` · last sign-in ${new Date(user.last_login_at).toLocaleString()}`
              : ""}
          </p>
        </div>
      </section>
      <section className="panel">
        <header className="panel-head">
          <h2>Change password</h2>
        </header>
        <form className="pad profile-form" onSubmit={onSubmit}>
          <label className="field">
            <span>Current password</span>
            <input
              type="password"
              autoComplete="current-password"
              value={current}
              onChange={(e) => setCurrent(e.target.value)}
            />
          </label>
          <label className="field">
            <span>New password</span>
            <input
              type="password"
              autoComplete="new-password"
              value={next}
              onChange={(e) => setNext(e.target.value)}
            />
          </label>
          <label className="field">
            <span>Repeat new password</span>
            <input
              type="password"
              autoComplete="new-password"
              value={confirm}
              onChange={(e) => setConfirm(e.target.value)}
            />
          </label>
          {error && (
            <p className="error" role="alert">
              {error}
            </p>
          )}
          <div>
            <button className="btn-primary" disabled={busy || !current || !next}>
              {busy ? "Saving…" : "Change password"}
            </button>
          </div>
        </form>
      </section>
      <section className="panel">
        <header className="panel-head">
          <h2>Sessions</h2>
        </header>
        <div className="pad">
          <p className="muted small">Signed in on a computer you no longer use?</p>
          <button
            className="btn-ghost"
            onClick={() =>
              void api
                .logoutEverywhere()
                .then(() => toast("success", "Other browsers signed out"))
            }
          >
            Sign out everywhere else
          </button>
        </div>
      </section>
    </section>
  );
}
