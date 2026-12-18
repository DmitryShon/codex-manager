import type {
  AccountItem,
  AppSettings,
  BackupImportResult,
  BatchAddResponse,
  BatchPreviewResponse,
  BlacklistItem,
  EventItem,
  JobRecord,
  OverviewResponse,
  ProxyInfo,
  RouterStatus,
  SetupStatusResponse,
  SwitchResult,
  TwoFAResponse,
  UpdateCheckResponse,
} from './types';

export class ApiError extends Error {
  status: number;
  detail: string;

  constructor(status: number, detail: string) {
    super(detail);
    this.name = 'ApiError';
    this.status = status;
    this.detail = detail;
  }
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(path, {
    cache: 'no-store',
    ...init,
    headers: {
      'Content-Type': 'application/json',
      'Cache-Control': 'no-cache',
      ...(init?.headers ?? {}),
    },
  });

  const text = await res.text();
  let parsed: unknown = null;
  if (text) {
    try {
      parsed = JSON.parse(text);
    } catch {
      parsed = null;
    }
  }

  if (!res.ok) {
    let detail = `HTTP ${res.status}`;
    if (parsed && typeof parsed === 'object') {
      const obj = parsed as Record<string, unknown>;
      if (typeof obj.detail === 'string') {
        detail = obj.detail;
      } else if (typeof obj.message === 'string') {
        detail = obj.message;
      }
    } else if (text) {
      detail = text.slice(0, 200);
    }
    throw new ApiError(res.status, detail);
  }

  return parsed as T;
}

export const api = {
  getOverview(refreshBalance = false): Promise<OverviewResponse> {
    const qs = refreshBalance ? '?refresh_balance=true' : '';
    return request<OverviewResponse>(`/api/overview${qs}`);
  },

  refreshQuotasNow(
    minAgeSec = 20,
    activeOnly = false
  ): Promise<{ ok: boolean; triggered: boolean; reason?: string; age_sec?: number }> {
    const qs = `?min_age_sec=${encodeURIComponent(String(minAgeSec))}&active_only=${activeOnly ? 'true' : 'false'}`;
    return request(`/api/accounts/refresh-quotas-now${qs}`, { method: 'POST' });
  },

  createAccount(payload: {
    alias: string;
    email: string;
    password: string;
    totp?: string | null;
    proxy?: string | null;
    auto_proxy: boolean;
    no_create_profile: boolean;
    notes?: string | null;
    purchase_info?: string | null;
    auto_switch_enabled?: boolean;
    mode: 'normal' | 'new_account';
  }): Promise<{ ok: boolean; account: AccountItem; warning: string | null }> {
    return request('/api/accounts', {
      method: 'POST',
      body: JSON.stringify(payload),
    });
  },

  updateAccount(
    alias: string,
    payload: {
      purchase_info?: string | null;
      notes?: string | null;
      auto_switch_enabled?: boolean;
      post_jail?: boolean;
    }
  ): Promise<{
    ok: boolean;
    account: AccountItem;
    gateway?: import('./types').GatewayStatus | null;
  }> {
    return request(`/api/accounts/${encodeURIComponent(alias)}`, {
      method: 'PATCH',
      body: JSON.stringify(payload),
    });
  },

  setAutoSwitchPool(payload: {
    enabled: boolean;
    aliases?: string[] | null;
    include_post_jail?: boolean;
  }): Promise<{
    ok: boolean;
    enabled: boolean;
    updated: number;
    gateway?: import('./types').GatewayStatus | null;
  }> {
    return request('/api/accounts/auto-switch-pool', {
      method: 'POST',
      body: JSON.stringify(payload),
    });
  },

  previewBatchAccounts(payload: {
    accounts_text: string;
    totp_text?: string | null;
    alias_prefix?: string;
  }): Promise<BatchPreviewResponse> {
    return request('/api/accounts/batch/preview', {
      method: 'POST',
      body: JSON.stringify(payload),
    });
  },

  addBatchAccounts(payload: {
    accounts_text: string;
    totp_text?: string | null;
    alias_prefix?: string;
    auto_proxy: boolean;
    no_create_profile: boolean;
    purchase_info?: string | null;
    notes?: string | null;
    auto_switch_enabled?: boolean;
    mode: 'normal' | 'new_account';
  }): Promise<BatchAddResponse> {
    return request('/api/accounts/batch', {
      method: 'POST',
      body: JSON.stringify(payload),
    });
  },

  switchAccount(
    alias: string,
    payload: { force?: boolean; restart_codex?: boolean } = {}
  ): Promise<SwitchResult> {
    return request(`/api/accounts/${encodeURIComponent(alias)}/switch`, {
      method: 'POST',
      body: JSON.stringify({
        force: Boolean(payload.force),
        restart_codex: Boolean(payload.restart_codex),
      }),
    });
  },

  launchCodex(
    alias: string,
    payload: { force?: boolean; restart?: boolean } = {}
  ): Promise<{
    ok: boolean;
    status: string;
    alias: string;
    app_name?: string;
    proxy_url?: string;
    timezone?: string | null;
    warning_reason?: string | null;
    message: string;
  }> {
    return request(`/api/accounts/${encodeURIComponent(alias)}/launch-codex`, {
      method: 'POST',
      body: JSON.stringify({
        force: Boolean(payload.force),
        restart: payload.restart !== false,
      }),
    });
  },

  getAccount2FA(alias: string): Promise<TwoFAResponse> {
    return request(`/api/accounts/${encodeURIComponent(alias)}/2fa`);
  },

  runAccountAction(
    alias: string,
    action: string,
    payload: Record<string, unknown> = {}
  ): Promise<{ ok: boolean; job?: JobRecord; [key: string]: unknown }> {
    return request(`/api/accounts/${encodeURIComponent(alias)}/action/${encodeURIComponent(action)}`, {
      method: 'POST',
      body: JSON.stringify(payload),
    });
  },

  checkAllQuotas(payload: {
    include_cooldown?: boolean;
    concurrency?: number;
  } = {}): Promise<{ ok: boolean; job: JobRecord }> {
    return request('/api/accounts/check-all-quotas', {
      method: 'POST',
      body: JSON.stringify({
        include_cooldown: Boolean(payload.include_cooldown),
        concurrency: payload.concurrency ?? 5,
      }),
    });
  },

  warmupAllAccounts(payload: {
    only_idle?: boolean;
    include_cooldown?: boolean;
    concurrency?: number;
  } = {}): Promise<{ ok: boolean; job: JobRecord }> {
    return request('/api/accounts/warmup-all', {
      method: 'POST',
      body: JSON.stringify({
        only_idle: payload.only_idle !== false,
        include_cooldown: Boolean(payload.include_cooldown),
        concurrency: payload.concurrency ?? 5,
      }),
    });
  },

  probeJailAllAccounts(payload: {
    include_cooldown?: boolean;
    concurrency?: number;
  } = {}): Promise<{ ok: boolean; job: JobRecord }> {
    return request('/api/accounts/probe-jail-all', {
      method: 'POST',
      body: JSON.stringify({
        include_cooldown: Boolean(payload.include_cooldown),
        concurrency: payload.concurrency ?? 3,
      }),
    });
  },

  recoverExpiredAccounts(payload: {
    include_session_expired?: boolean;
    probe_jail?: boolean;
    verify_reserve?: number;
    auto_swap_proxy?: boolean;
  } = {}): Promise<{ ok: boolean; job: JobRecord }> {
    return request('/api/accounts/recover-expired', {
      method: 'POST',
      body: JSON.stringify({
        include_session_expired: payload.include_session_expired !== false,
        probe_jail: payload.probe_jail !== false,
        verify_reserve: payload.verify_reserve ?? 1,
        auto_swap_proxy: payload.auto_swap_proxy !== false,
      }),
    });
  },

  deleteAccount(
    alias: string,
    opts: { blacklist?: boolean; reason?: string; keep_files?: boolean } = {}
  ): Promise<{ ok: boolean; deleted_alias: string; blacklisted: boolean }> {
    const params = new URLSearchParams();
    if (opts.blacklist) params.set('blacklist', 'true');
    if (opts.reason) params.set('reason', opts.reason);
    if (opts.keep_files) params.set('keep_files', 'true');
    const qs = params.toString() ? `?${params.toString()}` : '';
    return request(`/api/accounts/${encodeURIComponent(alias)}${qs}`, {
      method: 'DELETE',
    });
  },

  setAccountProxy(
    alias: string,
    payload: { proxy_id?: number | null; proxy?: string | null; force?: boolean }
  ): Promise<{ ok: boolean; alias: string; proxy: ProxyInfo | null; warning?: string | null }> {
    return request(`/api/accounts/${encodeURIComponent(alias)}/proxy`, {
      method: 'POST',
      body: JSON.stringify(payload),
    });
  },

  listProxies(freeOnly = false): Promise<{ ok: boolean; proxies: ProxyInfo[] }> {
    const qs = freeOnly ? '?free_only=true' : '';
    return request(`/api/proxies${qs}`);
  },

  importProxies(proxiesText: string): Promise<{
    ok: boolean;
    imported: number;
    skipped: Array<{ line: string; error: string }>;
  }> {
    return request('/api/proxies/import', {
      method: 'POST',
      body: JSON.stringify({ proxies_text: proxiesText }),
    });
  },

  scanProxies(payload: {
    concurrency?: number;
    timeout?: number;
    prune_bad?: boolean;
  }): Promise<{ ok: boolean; job: JobRecord }> {
    return request('/api/proxies/scan', {
      method: 'POST',
      body: JSON.stringify(payload),
    });
  },

  listJobs(limit = 50): Promise<{ ok: boolean; jobs: JobRecord[] }> {
    return request(`/api/jobs?limit=${limit}`);
  },

  listBlacklist(): Promise<{ ok: boolean; blacklist: BlacklistItem[] }> {
    return request('/api/blacklist');
  },

  addBlacklist(email: string, reason: string): Promise<{ ok: boolean; email: string }> {
    return request('/api/blacklist', {
      method: 'POST',
      body: JSON.stringify({ email, reason }),
    });
  },

  removeBlacklist(email: string): Promise<{ ok: boolean; removed: boolean }> {
    return request(`/api/blacklist/${encodeURIComponent(email)}`, {
      method: 'DELETE',
    });
  },

  listEvents(limit = 100, alias?: string): Promise<{ ok: boolean; events: EventItem[] }> {
    const params = new URLSearchParams({ limit: String(limit) });
    if (alias) params.set('alias', alias);
    return request(`/api/events?${params.toString()}`);
  },

  patchSettings(payload: Partial<AppSettings>): Promise<{
    ok: boolean;
    settings: AppSettings;
    router: RouterStatus | null;
    gateway?: import('./types').GatewayStatus | null;
  }> {
    return request('/api/settings', {
      method: 'PATCH',
      body: JSON.stringify(payload),
    });
  },

  applyGatewayConfig(): Promise<{
    ok: boolean;
    message: string;
    gateway: import('./types').GatewayStatus | null;
  }> {
    return request('/api/gateway/apply-config', { method: 'POST' });
  },

  revertGatewayConfig(disableGateway = true): Promise<{
    ok: boolean;
    message: string;
    gateway: import('./types').GatewayStatus | null;
  }> {
    return request('/api/gateway/revert-config', {
      method: 'POST',
      body: JSON.stringify({ disable_gateway: disableGateway }),
    });
  },

  getBackupExportUrl(opts: { include_env?: boolean; include_sessions?: boolean } = {}): string {
    const params = new URLSearchParams({
      include_env: opts.include_env === false ? 'false' : 'true',
      include_sessions: opts.include_sessions === false ? 'false' : 'true',
      download: 'true',
    });
    return `/api/backup/export?${params.toString()}`;
  },

  importBackup(payload: {
    payload: Record<string, unknown>;
    mode: 'merge' | 'replace';
    reset_aliasmode_profiles: boolean;
    include_env: boolean;
    include_sessions: boolean;
  }): Promise<BackupImportResult> {
    return request('/api/backup/import', {
      method: 'POST',
      body: JSON.stringify(payload),
    });
  },

  getSetupStatus(refreshAliasmode = false): Promise<SetupStatusResponse> {
    const qs = refreshAliasmode ? '?refresh_aliasmode=true' : '';
    return request(`/api/setup/status${qs}`);
  },

  installSkill(payload: {
    targets?: string[] | null;
    install_cli?: boolean;
  } = {}): Promise<{
    ok: boolean;
    cli_installed: boolean;
    cli_path: string;
    cli_in_path: boolean;
    installed_skills: Record<string, string>;
    warnings: string[];
    status: SetupStatusResponse;
  }> {
    return request('/api/setup/install-skill', {
      method: 'POST',
      body: JSON.stringify(payload),
    });
  },

  checkUpdates(force = false): Promise<UpdateCheckResponse> {
    const qs = force ? '?force=true' : '';
    return request(`/api/updates/check${qs}`);
  },

  applyUpdate(payload: {
    dmg_url?: string | null;
    relaunch?: boolean;
  } = {}): Promise<{ ok: boolean; job: JobRecord }> {
    return request('/api/updates/apply', {
      method: 'POST',
      body: JSON.stringify({
        dmg_url: payload.dmg_url ?? null,
        relaunch: payload.relaunch !== false,
      }),
    });
  },

  updateSkillFromGitHub(): Promise<{
    ok: boolean;
    repo: string;
    branch: string;
    source_url: string;
    updated_skills: Record<string, string>;
    skipped_dev_symlinks: string[];
    message: string;
    status: SetupStatusResponse;
  }> {
    return request('/api/updates/skill', {
      method: 'POST',
      body: JSON.stringify({}),
    });
  },
};

/**
 * Clipboard copy helper with fallback for macOS WKWebView contexts.
 */
export async function copyToClipboard(text: string): Promise<boolean> {
  if (!text) return false;
  try {
    if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    // fallback below
  }
  try {
    const ta = document.createElement('textarea');
    ta.value = text;
    ta.setAttribute('readonly', '');
    ta.style.position = 'fixed';
    ta.style.opacity = '0';
    ta.style.left = '-9999px';
    document.body.appendChild(ta);
    ta.select();
    const ok = document.execCommand('copy');
    document.body.removeChild(ta);
    return ok;
  } catch {
    return false;
  }
}

export function countryToFlag(code: string | null | undefined): string {
  if (!code) return '🌐';
  const clean = code.trim().toUpperCase();
  if (clean.length !== 2 || !/^[A-Z]{2}$/.test(clean)) return '🌐';
  return String.fromCodePoint(
    0x1f1e6 + clean.charCodeAt(0) - 65,
    0x1f1e6 + clean.charCodeAt(1) - 65
  );
}

export function formatRemainingSeconds(totalSec: number | null | undefined): string {
  if (totalSec == null || totalSec <= 0) return '0с';
  const s = Math.floor(totalSec);
  const d = Math.floor(s / 86400);
  const h = Math.floor((s % 86400) / 3600);
  const m = Math.floor((s % 3600) / 60);
  const remS = s % 60;
  if (d > 0) return `${d}д ${h}ч`;
  if (h > 0) return `${h}ч ${String(m).padStart(2, '0')}м`;
  if (m > 0) return `${m}м ${String(remS).padStart(2, '0')}с`;
  return `${remS}с`;
}

export function secondsUntilIso(iso: string | null | undefined, nowMs: number): number {
  if (!iso) return 0;
  const ts = Date.parse(iso);
  if (Number.isNaN(ts)) return 0;
  return Math.max(0, Math.floor((ts - nowMs) / 1000));
}

export function formatRelativeAge(iso: string | null | undefined, nowMs: number): string {
  if (!iso) return 'не обновлялись';
  const ts = Date.parse(iso);
  if (Number.isNaN(ts)) return '—';
  const diffSec = Math.max(0, Math.floor((nowMs - ts) / 1000));
  if (diffSec < 45) return 'только что';
  const m = Math.floor(diffSec / 60);
  if (m < 60) return `${m}м назад`;
  const h = Math.floor(m / 60);
  if (h < 24) return `${h}ч назад`;
  const d = Math.floor(h / 24);
  return `${d}д назад`;
}

export function formatLatencyMs(ms: number | null | undefined): string {
  if (ms == null) return '—';
  if (ms >= 1000) return `${(ms / 1000).toFixed(1)}s`;
  return `${Math.round(ms)}ms`;
}

export function formatBytes(bytes: number | null | undefined): string {
  const n = bytes ?? 0;
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  if (n < 1024 * 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(1)} MB`;
  return `${(n / (1024 * 1024 * 1024)).toFixed(2)} GB`;
}

export function formatTimeShort(iso: string | null | undefined): string {
  if (!iso) return '—';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return '—';
  return d.toLocaleTimeString('ru-RU', {
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
  });
}

export function formatDateTimeShort(iso: string | null | undefined): string {
  if (!iso) return '—';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return '—';
  return d.toLocaleString('ru-RU', {
    day: '2-digit',
    month: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
  });
}
