// Admin: who can sign up, per-user limits, and the users themselves.

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState, type FormEvent } from "react";
import { Navigate } from "react-router";
import {
  adminApi,
  type AdminUser,
  type NewUser,
  type SiteSettings,
  type UserPatch,
} from "../admin";
import { ApiError } from "../api";
import { useAuth } from "../auth";
import { Modal } from "../components/Modal";
import { useToast } from "../toast";

const keys = {
  settings: ["admin", "settings"] as const,
  users: ["admin", "users"] as const,
  stats: ["admin", "stats"] as const,
  audit: ["admin", "audit"] as const,
};

const errText = (e: unknown) => (e instanceof ApiError ? e.message : String(e));
const when = (iso: string | null) => (iso ? new Date(iso).toLocaleString() : "—");

const LIMITS: { key: keyof SiteSettings; label: string }[] = [
  { key: "max_accounts_per_user", label: "Paper accounts" },
  { key: "max_strategies_per_user", label: "Saved strategies" },
  { key: "max_watchlists_per_user", label: "Watchlists" },
  { key: "max_running_bots_per_user", label: "Running bots" },
  { key: "max_active_backtests_per_user", label: "Backtests at once" },
  { key: "max_api_keys_per_user", label: "API keys" },
  { key: "max_webhooks_per_user", label: "Webhooks" },
];

// ------------------------------------------------------------------ settings

function SettingsPanel() {
  const settings = useQuery({ queryKey: keys.settings, queryFn: adminApi.settings });
  if (settings.isPending) return <p className="pad muted">Loading…</p>;
  if (settings.isError) return <p className="pad error">{errText(settings.error)}</p>;
  // Remount the form whenever the saved settings change, so its fields start from them.
  return <SettingsForm key={JSON.stringify(settings.data)} s={settings.data} />;
}

function SettingsForm({ s }: { s: SiteSettings }) {
  const qc = useQueryClient();
  const notify = useToast();
  const [notice, setNotice] = useState(s.site_notice);
  const [limits, setLimits] = useState<Record<string, string>>(() =>
    Object.fromEntries(LIMITS.map((l) => [l.key, String(s[l.key])])),
  );

  const save = useMutation({
    mutationFn: adminApi.updateSettings,
    onSuccess: (data) => {
      qc.setQueryData(keys.settings, data);
      void qc.invalidateQueries({ queryKey: ["auth-config"] });
      notify("success", "Settings saved");
    },
    onError: (e) => notify("error", "Could not save", errText(e)),
  });

  const toggle = (key: keyof SiteSettings, label: string, help: string) => (
    <label className="check-row">
      <input
        type="checkbox"
        checked={Boolean(s[key])}
        disabled={save.isPending}
        onChange={(e) => save.mutate({ [key]: e.target.checked })}
      />
      <span>
        <strong>{label}</strong>
        <span className="muted small"> — {help}</span>
      </span>
    </label>
  );

  const limitsChanged = LIMITS.some((l) => limits[l.key] !== String(s[l.key]));

  return (
    <section className="panel">
      <header className="panel-head">
        <h2>Sign-ups and limits</h2>
      </header>
      <div className="pad admin-settings">
        {toggle(
          "signup_enabled",
          "Allow new accounts to sign up",
          "anyone with the link can create an account",
        )}
        {toggle(
          "signup_requires_approval",
          "New sign-ups need approval",
          "accounts start disabled until you enable them below",
        )}
        {toggle(
          "new_users_can_run_code",
          "New sign-ups may write strategy code",
          "their code runs as Python on your server; leave off for strangers",
        )}
        <label className="field">
          <span>Notice shown on every page (empty: none)</span>
          <div className="inline">
            <input
              value={notice}
              maxLength={500}
              placeholder="e.g. Demo server — data is reset every Sunday"
              onChange={(e) => setNotice(e.target.value)}
            />
            <button
              className="btn-ghost"
              disabled={notice === s.site_notice || save.isPending}
              onClick={() => save.mutate({ site_notice: notice })}
            >
              Save
            </button>
          </div>
        </label>
        <div>
          <p className="small muted">Limits per user (admins have none)</p>
          <div className="limits-grid">
            {LIMITS.map((l) => (
              <label className="field" key={l.key}>
                <span>{l.label}</span>
                <input
                  type="number"
                  min={0}
                  max={10000}
                  value={limits[l.key] ?? ""}
                  onChange={(e) => setLimits({ ...limits, [l.key]: e.target.value })}
                />
              </label>
            ))}
          </div>
          <button
            className="btn-primary"
            disabled={!limitsChanged || save.isPending}
            onClick={() =>
              save.mutate(
                Object.fromEntries(LIMITS.map((l) => [l.key, Number(limits[l.key])])) as Partial<
                  SiteSettings
                >,
              )
            }
          >
            Save limits
          </button>
        </div>
      </div>
    </section>
  );
}

// ------------------------------------------------------------------ users

const BLANK: NewUser = {
  username: "",
  password: "",
  display_name: "",
  role: "user",
  is_active: true,
  can_run_code: false,
  notes: "",
  provision: true,
};

function NewUserDialog({ onClose }: { onClose: () => void }) {
  const qc = useQueryClient();
  const notify = useToast();
  const [f, setF] = useState<NewUser>(BLANK);
  const create = useMutation({
    mutationFn: adminApi.createUser,
    onSuccess: (u) => {
      void qc.invalidateQueries({ queryKey: ["admin"] });
      notify("success", `Created ${u.username}`);
      onClose();
    },
  });
  const submit = (e: FormEvent) => {
    e.preventDefault();
    create.mutate({ ...f, display_name: f.display_name || null, notes: f.notes || null });
  };
  return (
    <Modal title="New user" onClose={onClose}>
      <form className="modal-body" onSubmit={submit}>
        <label className="field">
          <span>Username</span>
          <input
            value={f.username}
            autoComplete="off"
            onChange={(e) => setF({ ...f, username: e.target.value })}
            autoFocus
          />
        </label>
        <label className="field">
          <span>Password (tell them to change it)</span>
          <input
            type="password"
            autoComplete="new-password"
            value={f.password}
            onChange={(e) => setF({ ...f, password: e.target.value })}
          />
        </label>
        <label className="field">
          <span>Display name (optional)</span>
          <input
            value={f.display_name ?? ""}
            onChange={(e) => setF({ ...f, display_name: e.target.value })}
          />
        </label>
        <label className="field">
          <span>Role</span>
          <select
            value={f.role}
            onChange={(e) => setF({ ...f, role: e.target.value as NewUser["role"] })}
          >
            <option value="user">User</option>
            <option value="admin">Admin</option>
          </select>
        </label>
        <label className="check-row">
          <input
            type="checkbox"
            checked={f.can_run_code}
            onChange={(e) => setF({ ...f, can_run_code: e.target.checked })}
          />
          <span>May write strategy code (runs on your server)</span>
        </label>
        <label className="check-row">
          <input
            type="checkbox"
            checked={f.provision}
            onChange={(e) => setF({ ...f, provision: e.target.checked })}
          />
          <span>Give them a starter paper account and watchlist</span>
        </label>
        <label className="field">
          <span>Notes (only admins see these)</span>
          <input value={f.notes ?? ""} onChange={(e) => setF({ ...f, notes: e.target.value })} />
        </label>
        {create.isError && <p className="error">{errText(create.error)}</p>}
        <div className="modal-actions">
          <button type="button" className="btn-ghost" onClick={onClose}>
            Cancel
          </button>
          <button className="btn-primary" disabled={!f.username || !f.password || create.isPending}>
            Create user
          </button>
        </div>
      </form>
    </Modal>
  );
}

function EditUserDialog({ user, onClose }: { user: AdminUser; onClose: () => void }) {
  const qc = useQueryClient();
  const notify = useToast();
  const { user: me } = useAuth();
  const [displayName, setDisplayName] = useState(user.display_name ?? "");
  const [notes, setNotes] = useState(user.notes ?? "");
  const [role, setRole] = useState(user.role);
  const [password, setPassword] = useState("");
  const update = useMutation({
    mutationFn: (patch: UserPatch) => adminApi.updateUser(user.id, patch),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["admin"] });
      notify("success", `Saved ${user.username}`);
      onClose();
    },
  });
  const locked = user.is_primary || user.id === me?.id;
  const submit = (e: FormEvent) => {
    e.preventDefault();
    const patch: UserPatch = { display_name: displayName, notes };
    if (role !== user.role) patch.role = role;
    if (password) patch.password = password;
    update.mutate(patch);
  };
  return (
    <Modal title={`Edit ${user.username}`} onClose={onClose}>
      <form className="modal-body" onSubmit={submit}>
        <label className="field">
          <span>Display name</span>
          <input value={displayName} onChange={(e) => setDisplayName(e.target.value)} />
        </label>
        <label className="field">
          <span>Role</span>
          <select
            value={role}
            disabled={locked}
            onChange={(e) => setRole(e.target.value as AdminUser["role"])}
          >
            <option value="user">User</option>
            <option value="admin">Admin</option>
          </select>
        </label>
        <label className="field">
          <span>New password (leave empty to keep; signs them out everywhere)</span>
          <input
            type="password"
            autoComplete="new-password"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
          />
        </label>
        <label className="field">
          <span>Notes (only admins see these)</span>
          <input value={notes} onChange={(e) => setNotes(e.target.value)} />
        </label>
        {update.isError && <p className="error">{errText(update.error)}</p>}
        <div className="modal-actions">
          <button type="button" className="btn-ghost" onClick={onClose}>
            Cancel
          </button>
          <button className="btn-primary" disabled={update.isPending}>
            Save
          </button>
        </div>
      </form>
    </Modal>
  );
}

function UsersPanel() {
  const qc = useQueryClient();
  const notify = useToast();
  const { user: me } = useAuth();
  const users = useQuery({ queryKey: keys.users, queryFn: adminApi.users });
  const [creating, setCreating] = useState(false);
  const [editing, setEditing] = useState<AdminUser | null>(null);
  const [filter, setFilter] = useState("");
  const done = (what: string) => ({
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["admin"] });
      notify("success", what);
    },
    onError: (e: unknown) => notify("error", "Failed", errText(e)),
  });
  const update = useMutation({
    mutationFn: ({ id, patch }: { id: string; patch: UserPatch }) => adminApi.updateUser(id, patch),
    ...done("Saved"),
  });
  const remove = useMutation({ mutationFn: adminApi.deleteUser, ...done("User deleted") });
  const signOut = useMutation({ mutationFn: adminApi.signOutUser, ...done("Signed out") });

  const list = (users.data ?? []).filter(
    (u) =>
      !filter ||
      u.username.includes(filter.toLowerCase()) ||
      (u.display_name ?? "").toLowerCase().includes(filter.toLowerCase()),
  );

  return (
    <section className="panel">
      <header className="panel-head">
        <h2>Users</h2>
        <div className="inline">
          <input
            placeholder="Filter…"
            value={filter}
            onChange={(e) => setFilter(e.target.value)}
            aria-label="Filter users"
          />
          <button className="btn-primary" onClick={() => setCreating(true)}>
            New user
          </button>
        </div>
      </header>
      {users.isPending ? (
        <p className="pad muted">Loading…</p>
      ) : users.isError ? (
        <p className="pad error">{errText(users.error)}</p>
      ) : (
        <div className="table-wrap">
          <table className="grid">
            <thead>
              <tr>
                <th>User</th>
                <th>Role</th>
                <th>Active</th>
                <th>Code</th>
                <th>Created</th>
                <th>Last sign-in</th>
                <th className="num">Accounts</th>
                <th className="num">Bots</th>
                <th className="num">Backtests</th>
                <th />
              </tr>
            </thead>
            <tbody>
              {list.map((u) => {
                const self = u.id === me?.id;
                const protectedUser = u.is_primary || self;
                return (
                  <tr key={u.id}>
                    <td>
                      <strong>{u.username}</strong>
                      {u.display_name && <span className="muted small"> {u.display_name}</span>}
                      {u.is_primary && <span className="badge">primary</span>}
                      {u.locked_until && new Date(u.locked_until) > new Date() && (
                        <span className="badge badge-warn">locked</span>
                      )}
                      {!u.is_active && !u.last_login_at && (
                        <span className="badge badge-warn">waiting</span>
                      )}
                      {u.notes && <div className="muted small">{u.notes}</div>}
                    </td>
                    <td className="small">{u.role}</td>
                    <td>
                      <input
                        type="checkbox"
                        aria-label={`${u.username} active`}
                        checked={u.is_active}
                        disabled={protectedUser || update.isPending}
                        onChange={(e) =>
                          update.mutate({ id: u.id, patch: { is_active: e.target.checked } })
                        }
                      />
                    </td>
                    <td>
                      <input
                        type="checkbox"
                        aria-label={`${u.username} may write code`}
                        checked={u.can_run_code || u.role === "admin"}
                        disabled={u.role === "admin" || update.isPending}
                        title={u.role === "admin" ? "Admins always may" : undefined}
                        onChange={(e) => {
                          if (
                            e.target.checked &&
                            !window.confirm(
                              `Let ${u.username} write strategy code? It runs as Python on your server — only for people you trust.`,
                            )
                          )
                            return;
                          update.mutate({ id: u.id, patch: { can_run_code: e.target.checked } });
                        }}
                      />
                    </td>
                    <td className="small">{new Date(u.created_at).toLocaleDateString()}</td>
                    <td className="small" title={u.last_login_ip ?? undefined}>
                      {when(u.last_login_at)}
                    </td>
                    <td className="num">{u.usage.accounts ?? 0}</td>
                    <td className="num">
                      {u.usage.running_bots ? `${u.usage.running_bots}/` : ""}
                      {u.usage.bots ?? 0}
                    </td>
                    <td className="num">{u.usage.backtests ?? 0}</td>
                    <td className="row-actions">
                      {u.locked_until && new Date(u.locked_until) > new Date() && (
                        <button
                          className="btn-ghost small"
                          onClick={() => update.mutate({ id: u.id, patch: { unlock: true } })}
                        >
                          Unlock
                        </button>
                      )}
                      <button className="btn-ghost small" onClick={() => setEditing(u)}>
                        Edit
                      </button>
                      <button
                        className="btn-ghost small"
                        disabled={u.sessions === 0}
                        title={`${u.sessions} signed-in browser(s)`}
                        onClick={() => signOut.mutate(u.id)}
                      >
                        Sign out
                      </button>
                      <button
                        className="btn-ghost small danger-text"
                        disabled={protectedUser}
                        onClick={() => {
                          if (
                            window.confirm(
                              `Delete ${u.username} and everything they own (paper accounts, bots, strategies, backtests)? This can't be undone.`,
                            )
                          )
                            remove.mutate(u.id);
                        }}
                      >
                        Delete
                      </button>
                    </td>
                  </tr>
                );
              })}
              {list.length === 0 && (
                <tr>
                  <td className="empty" colSpan={10}>
                    No users match.
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
      )}
      {creating && <NewUserDialog onClose={() => setCreating(false)} />}
      {editing && <EditUserDialog user={editing} onClose={() => setEditing(null)} />}
    </section>
  );
}

// ------------------------------------------------------------------ overview + audit

function Overview() {
  const qc = useQueryClient();
  const notify = useToast();
  const stats = useQuery({ queryKey: keys.stats, queryFn: adminApi.stats, refetchInterval: 15_000 });
  const stopAll = useMutation({
    mutationFn: adminApi.stopAllBots,
    onSuccess: (r) => {
      void qc.invalidateQueries({ queryKey: ["admin"] });
      notify("success", `Stopped ${r.stopped} bot(s)`);
    },
    onError: (e) => notify("error", "Could not stop bots", errText(e)),
  });
  const s = stats.data;
  const tile = (label: string, value: number | undefined) => (
    <div className="stat-tile">
      <div className="muted small">{label}</div>
      <div className="stat-value">{value ?? "—"}</div>
    </div>
  );
  return (
    <section className="panel">
      <header className="panel-head">
        <h2>Overview</h2>
        <button
          className="btn-danger"
          disabled={!s?.running_bots || stopAll.isPending}
          onClick={() => {
            if (window.confirm("Stop every running bot on the server, for every user?"))
              stopAll.mutate();
          }}
        >
          Stop all bots (everyone)
        </button>
      </header>
      <div className="pad stat-tiles">
        {tile("Users", s?.users)}
        {tile("Active", s?.active_users)}
        {tile("Waiting for approval", s?.pending_users)}
        {tile("Signed-in sessions", s?.sessions)}
        {tile("Paper accounts", s?.accounts)}
        {tile("Running bots", s?.running_bots)}
        {tile("Backtests running", s?.active_backtests)}
      </div>
    </section>
  );
}

function AuditPanel() {
  const audit = useQuery({ queryKey: keys.audit, queryFn: () => adminApi.audit(200) });
  const [open, setOpen] = useState(false);
  return (
    <section className="panel">
      <header className="panel-head">
        <h2>Activity log</h2>
        <button className="btn-ghost small" onClick={() => setOpen(!open)}>
          {open ? "Hide" : "Show"}
        </button>
      </header>
      {open && (
        <div className="table-wrap">
          <table className="grid">
            <thead>
              <tr>
                <th>When</th>
                <th>Who</th>
                <th>What</th>
                <th>Target</th>
                <th>Details</th>
                <th>Address</th>
              </tr>
            </thead>
            <tbody>
              {(audit.data ?? []).map((e) => (
                <tr key={e.id}>
                  <td className="small">{when(e.ts)}</td>
                  <td>{e.actor ?? "—"}</td>
                  <td className={e.action.includes("fail") || e.action.includes("lock") ? "down" : ""}>
                    {e.action.replaceAll("_", " ")}
                  </td>
                  <td>{e.target ?? ""}</td>
                  <td className="small muted">
                    {Object.keys(e.detail).length ? JSON.stringify(e.detail) : ""}
                  </td>
                  <td className="small muted">{e.ip ?? ""}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}

export function AdminPage() {
  const { user } = useAuth();
  if (user && !user.is_admin) return <Navigate to="/trade" replace />;
  return (
    <section className="page admin">
      <div className="page-head">
        <h1>Admin</h1>
        <p className="muted">Who can sign up, what each user may do, and the users themselves.</p>
      </div>
      <Overview />
      <SettingsPanel />
      <UsersPanel />
      <AuditPanel />
    </section>
  );
}
