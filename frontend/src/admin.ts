// Admin API: site settings and user management.
import { apiFetch } from "./api";

export interface SiteSettings {
  signup_enabled: boolean;
  signup_requires_approval: boolean;
  new_users_can_run_code: boolean;
  site_notice: string;
  max_accounts_per_user: number;
  max_strategies_per_user: number;
  max_watchlists_per_user: number;
  max_running_bots_per_user: number;
  max_active_backtests_per_user: number;
  max_api_keys_per_user: number;
  max_webhooks_per_user: number;
}

export interface AdminUser {
  id: string;
  username: string;
  display_name: string | null;
  role: "admin" | "user";
  is_active: boolean;
  can_run_code: boolean;
  is_primary: boolean;
  has_password: boolean;
  created_at: string;
  last_login_at: string | null;
  last_login_ip: string | null;
  locked_until: string | null;
  notes: string | null;
  sessions: number;
  usage: Partial<Record<"accounts" | "strategies" | "backtests" | "bots" | "running_bots", number>>;
}

export interface NewUser {
  username: string;
  password: string;
  display_name?: string | null;
  role: "admin" | "user";
  is_active: boolean;
  can_run_code: boolean;
  notes?: string | null;
  provision: boolean;
}

export interface UserPatch {
  display_name?: string | null;
  role?: "admin" | "user";
  is_active?: boolean;
  can_run_code?: boolean;
  notes?: string | null;
  password?: string;
  unlock?: boolean;
}

export interface AuditEvent {
  id: string;
  ts: string;
  actor: string | null;
  action: string;
  target: string | null;
  detail: Record<string, unknown>;
  ip: string | null;
}

export interface AdminStats {
  users: number;
  active_users: number;
  pending_users: number;
  sessions: number;
  accounts: number;
  running_bots: number;
  active_backtests: number;
}

export const adminApi = {
  settings: () => apiFetch<SiteSettings>("/admin/settings"),
  updateSettings: (changes: Partial<SiteSettings>) =>
    apiFetch<SiteSettings>("/admin/settings", { method: "PATCH", body: changes }),
  stats: () => apiFetch<AdminStats>("/admin/stats"),
  users: () => apiFetch<AdminUser[]>("/admin/users"),
  createUser: (u: NewUser) => apiFetch<AdminUser>("/admin/users", { method: "POST", body: u }),
  updateUser: (id: string, patch: UserPatch) =>
    apiFetch<AdminUser>(`/admin/users/${id}`, { method: "PATCH", body: patch }),
  deleteUser: (id: string) => apiFetch<void>(`/admin/users/${id}`, { method: "DELETE" }),
  signOutUser: (id: string) => apiFetch<void>(`/admin/users/${id}/logout`, { method: "POST" }),
  audit: (limit = 200) => apiFetch<AuditEvent[]>("/admin/audit", { params: { limit } }),
  stopAllBots: () =>
    apiFetch<{ stopped: number; closed: string[] }>("/bots/stop-all", {
      method: "POST",
      params: { everyone: true },
    }),
};
