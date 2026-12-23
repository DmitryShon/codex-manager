export interface ProxyInfo {
  id: number;
  proxy: string;
  host: string;
  port: number;
  exit_ip: string | null;
  country: string | null;
  country_flag: string;
  timezone: string | null;
  is_hosting: boolean;
  openai_latency_ms: number | null;
  verdict: 'good' | 'warn' | 'burned' | 'dead' | 'unchecked' | string;
  verdict_reason: string | null;
  assigned_alias: string | null;
  last_checked_at: string | null;
}

export interface BaselineSummary {
  verdict: 'global_overload' | 'confirmed_jail' | 'mild_throttle' | 'healthy' | string;
  baseline_available: boolean;
  ref_count: number;
  healthy_ref_count: number;
  overloaded_ref_count: number;
  median_ref_latency_ms: number | null;
  median_ref_queue_ms: number | null;
  ratio_latency: number | null;
}

export interface AccountItem {
  id: number;
  alias: string;
  email: string;
  has_totp: boolean;
  phone: string | null;
  proxy_id: number | null;
  proxy: string | null;
  proxy_info: ProxyInfo | null;
  aliasmode_profile_id: string | null;
  status:
    | 'codex_ready'
    | 'probation'
    | 'cooldown'
    | 'jailed_403'
    | 'logged_in'
    | 'new'
    | 'session_expired'
    | 'deactivated'
    | 'email_change_ready'
    | string;
  plan_type: string | null;
  subscription_expires_at: string | null;
  quota_5h_used_pct: number | null;
  quota_weekly_used_pct: number | null;
  quota_5h_reset_at: string | null;
  quota_weekly_reset_at: string | null;
  quota_checked_at: string | null;
  token_expires_at: string | null;
  first_login_at: string | null;
  email_change_after: string | null;
  email_change_ready: boolean;
  email_change_waiting: boolean;
  email_change_remaining_sec: number | null;
  cooldown_until: string | null;
  in_cooldown: boolean;
  cooldown_remaining_sec: number | null;
  notes: string | null;
  purchase_info: string | null;
  auto_switch_enabled: boolean;
  post_jail?: boolean;
  created_at: string;
  updated_at: string;
  is_active: boolean;
  has_codex_auth: boolean;
  has_web_session: boolean;
  last_probe_latency_ms: number | null;
  last_probe_latencies_ms: number[];
  last_probe_queue_waits_ms?: number[];
  last_probe_model?: string | null;
  last_probe_mode?: string | null;
  last_cli_probe_status?: string | null;
  last_peak_window?: boolean | null;
  last_jail_status: string | null;
  last_diagnosis: string | null;
  last_baseline_summary?: BaselineSummary | null;
  last_checked_at: string | null;
}

export interface RouterStats {
  total_requests?: number;
  connect_requests?: number;
  http_requests?: number;
  blocked_requests?: number;
  upstream_errors?: number;
  active_connections?: number;
  bytes_tx?: number;
  bytes_rx?: number;
}

export interface RouterStatus {
  running: boolean;
  host: string;
  port: number;
  active_alias: string | null;
  upstream_masked: string | null;
  upstream_host?: string | null;
  upstream_port?: number | null;
  upstream_country?: string | null;
  upstream_exit_ip?: string | null;
  upstream_verdict?: string | null;
  fail_closed: boolean;
  started_at?: string | null;
  last_switch_at?: string | null;
  stats: RouterStats;
}

export interface ProxySummary {
  total: number;
  free: number;
  good: number;
  warn: number;
  burned: number;
  dead: number;
  unchecked: number;
}

export interface GatewayCodexConfigStatus {
  applied: boolean;
  port: number | null;
  config_path: string;
  backup_exists: boolean;
  backup_path: string;
}

export interface GatewayStickySession {
  chat_key: string;
  alias: string;
  switch_count: number;
  created_at: string;
}

export interface GatewayFailoverItem {
  timestamp: string;
  from_alias: string | null;
  to_alias: string;
  reason: string;
  chat_key: string;
}

export interface GatewayRequestTraceItem {
  timestamp: string;
  method: string;
  path: string;
  alias: string | null;
  status: number;
  latency_ms: number;
  kind: string;
  input_tokens?: number;
  cached_input_tokens?: number;
  output_tokens?: number;
  cache_hit_pct?: number;
}

export interface GatewayCacheStats {
  input_tokens: number;
  cached_input_tokens: number;
  uncached_input_tokens: number;
  output_tokens: number;
  reasoning_tokens: number;
  responses: number;
  cache_hit_pct: number | null;
  ws_native_turns: number;
  ws_fallback_turns: number;
}

export interface GatewayWindowAccountInfo {
  alias: string;
  status: string | null;
  quota_5h: number;
  quota_weekly: number;
  reserve_pct: number;
  protected: boolean;
  locked_by_quota: boolean;
  suggested_alias: string | null;
}

export interface GatewayStatus {
  enabled: boolean;
  running: boolean;
  host?: string;
  port: number;
  bound_port?: number | null;
  started_at?: string | null;
  new_chat_threshold_pct: number;
  failover_threshold_pct: number;
  window_reserve_pct?: number;
  window_account?: GatewayWindowAccountInfo | null;
  healthy_candidates: number;
  candidate_aliases: string[];
  pool_selected_count?: number;
  pool_total_count?: number;
  pool_selected_aliases?: string[];
  temp_blocked_aliases: string[];
  sticky_sessions: GatewayStickySession[];
  recent_failovers: GatewayFailoverItem[];
  recent_requests?: GatewayRequestTraceItem[];
  stats: Record<string, number>;
  cache_stats?: GatewayCacheStats;
  codex_config: GatewayCodexConfigStatus;
}

export interface AppSettings {
  router_port: number;
  headless_default: boolean;
  isolate_installation_id: boolean;
  auto_check_enabled: boolean;
  auto_check_interval_min: number;
  auto_swap_proxy_on_check_error?: boolean;
  auto_jail_check_enabled: boolean;
  auto_jail_check_interval_hours: number;
  jail_cooldown_steps_hours?: number[];
  gateway_enabled?: boolean;
  gateway_port?: number;
  gateway_new_chat_threshold_pct?: number;
  gateway_failover_threshold_pct?: number;
  active_alias: string | null;
}

export interface HeroSmsInfo {
  configured: boolean;
  balance: number | null;
  error: string | null;
  cached_at: string | null;
}

export interface AliasModeInfo {
  available: boolean;
  api_url: string;
  checked_at?: string | null;
}

export interface SkillTargetStatus {
  installed: boolean;
  path: string;
  is_symlink: boolean;
}

export interface SetupStatusResponse {
  ok: boolean;
  root_dir: string;
  home_pointer: string | null;
  cli_installed: boolean;
  cli_path: string;
  cli_in_path: boolean;
  skill_source_found: boolean;
  skills: Record<string, SkillTargetStatus>;
  aliasmode?: AliasModeInfo;
}

export interface BackupImportResult {
  ok: boolean;
  mode: 'merge' | 'replace' | string;
  reset_aliasmode_profiles: boolean;
  proxies_imported: number;
  accounts_created: number;
  accounts_updated: number;
  files_restored: number;
  blacklist_imported: number;
  app_settings_restored: boolean;
  env_keys_updated: string[];
  warnings: string[];
}

export interface UpdateCheckResponse {
  ok: boolean;
  repo: string;
  current_version: string;
  latest_version: string | null;
  tag_name?: string;
  update_available: boolean;
  release_url: string;
  published_at: string | null;
  release_notes: string;
  dmg_url: string | null;
  dmg_name: string | null;
  dmg_size: number | null;
  app_installed: boolean;
  is_dev_checkout: boolean;
  can_self_update: boolean;
  checked_at: string;
  error: string | null;
}

export interface OverviewResponse {
  ok: boolean;
  app_version?: string;
  active_alias: string | null;
  accounts: AccountItem[];
  router: RouterStatus;
  gateway?: GatewayStatus | null;
  proxy_summary: ProxySummary;
  settings: AppSettings;
  herosms: HeroSmsInfo;
  aliasmode?: AliasModeInfo;
  peak_window?: {
    is_peak: boolean;
    next_peak_at: string;
  };
  active_jobs: number;
  blacklist_count: number;
}

export interface SwitchResult {
  ok: boolean;
  status: 'ok' | 'needs_confirm' | 'blocked_deactivated' | 'missing_auth' | 'error' | string;
  alias: string;
  previous_alias: string | null;
  synced_back_alias: string | null;
  router_updated: boolean;
  installation_id_updated: boolean;
  codex_restarted: boolean;
  warning_reason: string | null;
  cooldown_until: string | null;
  proxy_masked: string | null;
  message: string;
  details: Record<string, unknown>;
}

export interface TwoFAResponse {
  ok: boolean;
  alias: string;
  email: string;
  code: string;
  seconds_remaining: number;
  qr_data_uri: string;
}

export interface JobLogEntry {
  ts: string;
  text: string;
}

export interface JobRecord {
  id: string;
  kind: string;
  target: string;
  status: 'queued' | 'running' | 'ok' | 'needs_human' | 'needs_agent' | 'error' | string;
  progress: number | null;
  message: string;
  logs: JobLogEntry[];
  result: Record<string, unknown> | null;
  created_at: string;
  started_at: string | null;
  finished_at: string | null;
}

export interface BlacklistItem {
  id: number;
  email: string;
  reason: string;
  created_at: string;
}

export interface EventItem {
  id: number;
  account_id: number | null;
  alias: string | null;
  event_type: string;
  status: string;
  details: Record<string, unknown> | null;
  created_at: string;
}

export interface BatchPreviewItem {
  line: number;
  alias: string | null;
  email: string;
  has_totp: boolean;
  totp_source?: string;
  status: 'ready' | 'blacklisted' | 'duplicate' | 'invalid' | string;
  reason: string;
}

export interface BatchPreviewResponse {
  ok: boolean;
  items: BatchPreviewItem[];
  ready_count: number;
  matched_totp_count: number;
}

export interface BatchAddResponse {
  ok: boolean;
  added: Array<{ account: AccountItem; warning: string | null }>;
  skipped: BatchPreviewItem[];
  errors: Array<{ alias: string | null; email: string | null; error: string }>;
}

export type NavSection = 'accounts' | 'proxies' | 'operations' | 'settings';

export type ToastTone = 'success' | 'warning' | 'error' | 'info';

export interface ToastItem {
  id: string;
  tone: ToastTone;
  title: string;
  description?: string;
}

export interface StreamEvent {
  type: 'connected' | 'job_update' | 'overview_changed' | string;
  ts: string;
  data?: unknown;
}
