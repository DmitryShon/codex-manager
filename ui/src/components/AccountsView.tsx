import { useEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import {
  Activity,
  AlertTriangle,
  ArrowRightLeft,
  Check,
  Clock,
  Copy,
  Globe,
  KeyRound,
  LogIn,
  LogOut,
  MailCheck,
  Monitor,
  MoreHorizontal,
  Pencil,
  Phone,
  Play,
  Plus,
  RefreshCw,
  RotateCcw,
  ShieldAlert,
  ShieldCheck,
  Smartphone,
  Snowflake,
  Sparkles,
  Tag,
  Trash2,
  Zap,
} from 'lucide-react';
import {
  copyToClipboard,
  countryToFlag,
  formatDateTimeShort,
  formatLatencyMs,
  formatRelativeAge,
  formatRemainingSeconds,
  secondsUntilIso,
} from '../api';
import type { AccountItem, OverviewResponse } from '../types';

export type AccountFilter = 'live' | 'cooldown_jail' | 'new' | 'deactivated' | 'all';

interface Props {
  overview: OverviewResponse | null;
  searchQuery: string;
  filter: AccountFilter;
  onFilterChange: (f: AccountFilter) => void;
  switchingAlias: string | null;
  launchingAlias: string | null;
  refreshingBalance: boolean;
  onRefreshBalance: () => void;
  bulkQuotaRunning: boolean;
  bulkWarmupRunning: boolean;
  bulkJailRunning: boolean;
  bulkRecoverRunning: boolean;
  onCheckAllQuotas: () => void;
  onWarmupAllAccounts: () => void;
  onProbeJailAllAccounts: () => void;
  onRecoverExpiredAccounts: () => void;
  onToggleAutoCheck: () => void;
  onToggleAutoSwapProxy: () => void;
  onSwitch: (acc: AccountItem) => void;
  onLaunchCodex: (acc: AccountItem) => void;
  onRunAction: (alias: string, action: string, payload?: Record<string, unknown>) => void;
  onOpen2FA: (alias: string) => void;
  onOpenProxyPicker: (acc: AccountItem) => void;
  onEditMeta: (acc: AccountItem) => void;
  onToggleAutoSwitch: (acc: AccountItem) => void;
  onSetAutoSwitchPool: (enabled: boolean) => void;
  poolBulkBusy: boolean;
  onRequestDelete: (acc: AccountItem, defaultBlacklist: boolean) => void;
  onOpenAddModal: () => void;
  onNotify: (tone: 'success' | 'info' | 'warning' | 'error', title: string, description?: string) => void;
}

const STATUS_META: Record<
  string,
  { label: string; badge: string; dot: string; hint: string }
> = {
  codex_ready: {
    label: 'Готов',
    badge: 'bg-[#22c58b]/12 text-[#34d399] border-[#22c58b]/25',
    dot: 'bg-[#22c58b]',
    hint: 'Аккаунт авторизован в Codex и готов к работе',
  },
  logged_in: {
    label: 'Без OAuth',
    badge: 'bg-[#6e8eb2]/15 text-[#9bc0e6] border-[#6e8eb2]/30',
    dot: 'bg-[#7fa3cb]',
    hint: 'Вход в браузере выполнен — остался шаг Codex OAuth',
  },
  email_change_ready: {
    label: 'Email готов',
    badge: 'bg-[#22c58b]/12 text-[#5eead4] border-[#22c58b]/25',
    dot: 'bg-[#2dd4bf]',
    hint: 'Доступна смена email',
  },
  probation: {
    label: 'На проверке',
    badge: 'bg-[#6e8eb2]/16 text-[#93c5fd] border-[#6e8eb2]/35',
    dot: 'bg-[#60a5fa]',
    hint: 'Устаревший статус проверки. Нажмите «Проверить» или «Jail», чтобы сразу перевести аккаунт в рабочий статус.',
  },
  cooldown: {
    label: 'Пауза',
    badge: 'bg-[#e5a03b]/14 text-[#f0b454] border-[#e5a03b]/30',
    dot: 'bg-[#e5a03b]',
    hint: 'Отлёга / короткая пауза (общий лаг OpenAI 30 мин, мягкий троттлинг 6ч или ручная пауза). Исключён из автопроверок и ротации до конца таймера.',
  },
  jailed_403: {
    label: 'Jail',
    badge: 'bg-[#e55b5b]/14 text-[#f07575] border-[#e55b5b]/30',
    dot: 'bg-[#e55b5b]',
    hint: 'Подтверждённый capacity jail (сравнение с базлайном пула + резервная прокси). Шаги отлёги настраиваются в Настройках; автопереключение снято, после выхода останется метка «После джейла» (2-й приоритет).',
  },
  session_expired: {
    label: 'Токен истёк',
    badge: 'bg-[#e5a03b]/12 text-[#e8b468] border-[#e5a03b]/25',
    dot: 'bg-[#e5a03b]',
    hint: 'OAuth-сессия истекла — обновите через меню ⋯ → Codex OAuth',
  },
  new: {
    label: 'Новый',
    badge: 'bg-white/[0.06] text-[#aeb6c4] border-white/[0.1]',
    dot: 'bg-[#8a93a2]',
    hint: 'Только добавлен — нужен Login и Codex OAuth',
  },
  deactivated: {
    label: 'Удалён',
    badge: 'bg-[#e55b5b]/14 text-[#f07575] border-[#e55b5b]/30',
    dot: 'bg-[#e55b5b]',
    hint: 'Аккаунт деактивирован OpenAI',
  },
};

function quotaBarColor(pct: number): string {
  if (pct >= 85) return 'bg-[#e55b5b]';
  if (pct >= 60) return 'bg-[#e5a03b]';
  return 'bg-[#22c58b]';
}

function latencyTone(ms: number | null, jailStatus: string | null): string {
  if (jailStatus === 'jailed_403' || jailStatus === 'jailed' || jailStatus === 'jailed_timeout') {
    return 'text-[#f07575] bg-[#e55b5b]/12 border-[#e55b5b]/25';
  }
  if (jailStatus === 'throttled_suspect' || (ms !== null && ms >= 5000)) {
    return 'text-[#f0b454] bg-[#e5a03b]/12 border-[#e5a03b]/25';
  }
  if (ms !== null && ms >= 3500) {
    return 'text-[#e8c170] bg-[#e5a03b]/10 border-[#e5a03b]/20';
  }
  return 'text-[#34d399] bg-[#22c58b]/10 border-[#22c58b]/20';
}

function formatProbeSuffix(jailStatus: string | null): string | null {
  if (!jailStatus) return null;
  switch (jailStatus) {
    case 'ok':
    case 'warmed':
    case 'skipped':
    case 'skipped_quota_exhausted':
    case 'already_active':
      return null;
    case 'throttled_suspect':
      return 'медленно';
    case 'jailed':
    case 'jailed_403':
    case 'jailed_timeout':
      return 'jail';
    case 'quota_exhausted':
      return 'лимит';
    case 'session_expired':
      return 'токен';
    default:
      return jailStatus;
  }
}

function formatProbeTooltip(acc: AccountItem): string | undefined {
  const parts: string[] = [];
  if (acc.last_probe_latency_ms != null) {
    parts.push(`Ответ: ${formatLatencyMs(acc.last_probe_latency_ms)}`);
  }
  if (acc.last_probe_queue_waits_ms && acc.last_probe_queue_waits_ms.length > 0) {
    const maxQ = Math.max(...acc.last_probe_queue_waits_ms);
    parts.push(`Очередь OpenAI: ${formatLatencyMs(maxQ)}`);
  }
  if (acc.last_probe_model) {
    parts.push(`Модель: ${acc.last_probe_model}`);
  }
  if (acc.last_cli_probe_status && acc.last_cli_probe_status !== 'skipped_cli_missing') {
    parts.push(`CLI: ${acc.last_cli_probe_status}`);
  }
  if (acc.last_baseline_summary && acc.last_baseline_summary.baseline_available) {
    const bs = acc.last_baseline_summary;
    const medText = bs.median_ref_latency_ms != null ? formatLatencyMs(bs.median_ref_latency_ms) : '—';
    parts.push(
      `Базлайн пула: ${medText} (${bs.healthy_ref_count}/${bs.ref_count} здоровых)`
    );
  }
  if (acc.last_peak_window === false) {
    parts.push('Время: тихие часы');
  } else if (acc.last_peak_window === true) {
    parts.push('Время: пик OpenAI');
  }
  const jailStatus = acc.last_jail_status;
  const diagnosis = acc.last_diagnosis;
  if (diagnosis === 'openai_global_overload') {
    parts.push('Общая перегрузка OpenAI (здоровые акки пула тоже лагали) — короткая пауза 30 мин без джейла');
  } else if (diagnosis === 'throttled_mild') {
    parts.push('Умеренный троттлинг без ошибки (200 OK) — мягкая пауза 6ч без эскалации');
  } else if (jailStatus === 'throttled_suspect' || diagnosis === 'suspected_capacity_throttle') {
    parts.push('Троттлинг / очередь >=4с — признак capacity jail OpenAI');
  } else if (jailStatus === 'jailed' || jailStatus === 'jailed_403' || jailStatus === 'jailed_timeout') {
    parts.push('Capacity jail (сервер перегружен / 403)');
  } else if (jailStatus === 'warmed') {
    parts.push('5h окно запущено (прогрев OK)');
  } else if (jailStatus === 'ok') {
    parts.push('Проба OK (не в джейле)');
  } else if (jailStatus) {
    parts.push(`Статус пробы: ${jailStatus}`);
  }
  if (
    diagnosis &&
    diagnosis !== 'suspected_capacity_throttle' &&
    diagnosis !== 'openai_global_overload' &&
    diagnosis !== 'throttled_mild'
  ) {
    parts.push(`Диагноз: ${diagnosis}`);
  }
  return parts.length > 0 ? parts.join(' · ') : undefined;
}

interface MenuAnchor {
  account: AccountItem;
  top: number;
  left: number;
  openUp: boolean;
}

export function AccountsView({
  overview,
  searchQuery,
  filter,
  onFilterChange,
  switchingAlias,
  launchingAlias,
  refreshingBalance,
  onRefreshBalance,
  bulkQuotaRunning,
  bulkWarmupRunning,
  bulkJailRunning,
  bulkRecoverRunning,
  onCheckAllQuotas,
  onWarmupAllAccounts,
  onProbeJailAllAccounts,
  onRecoverExpiredAccounts,
  onToggleAutoCheck,
  onToggleAutoSwapProxy,
  onSwitch,
  onLaunchCodex,
  onRunAction,
  onOpen2FA,
  onOpenProxyPicker,
  onEditMeta,
  onToggleAutoSwitch,
  onSetAutoSwitchPool,
  poolBulkBusy,
  onRequestDelete,
  onOpenAddModal,
  onNotify,
}: Props) {
  const [nowMs, setNowMs] = useState(() => Date.now());
  const [copiedEmailAlias, setCopiedEmailAlias] = useState<string | null>(null);
  const [menuAnchor, setMenuAnchor] = useState<MenuAnchor | null>(null);
  const menuRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    const id = window.setInterval(() => setNowMs(Date.now()), 1000);
    return () => window.clearInterval(id);
  }, []);

  useEffect(() => {
    if (!menuAnchor) return;
    const close = (e: MouseEvent) => {
      if (menuRef.current && menuRef.current.contains(e.target as Node)) return;
      setMenuAnchor(null);
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setMenuAnchor(null);
    };
    const onScroll = () => setMenuAnchor(null);
    window.addEventListener('mousedown', close);
    window.addEventListener('keydown', onKey);
    window.addEventListener('scroll', onScroll, true);
    return () => {
      window.removeEventListener('mousedown', close);
      window.removeEventListener('keydown', onKey);
      window.removeEventListener('scroll', onScroll, true);
    };
  }, [menuAnchor]);

  const accounts = overview?.accounts ?? [];
  const activeAccount = accounts.find((a) => a.is_active) ?? null;
  const readyCount = accounts.filter((a) => a.status === 'codex_ready').length;
  const poolSelectedCount = accounts.filter((a) => a.auto_switch_enabled !== false).length;
  const poolEligibleAccounts = accounts.filter(
    (a) => !a.post_jail && a.status !== 'jailed_403' && a.status !== 'deactivated'
  );
  const poolEligibleSelectedCount = poolEligibleAccounts.filter(
    (a) => a.auto_switch_enabled !== false
  ).length;
  const poolReadyCount = accounts.filter(
    (a) => a.status === 'codex_ready' && a.auto_switch_enabled !== false
  ).length;
  const problemCount = accounts.filter(
    (a) => a.status === 'cooldown' || a.status === 'jailed_403' || a.status === 'probation' || a.in_cooldown
  ).length;
  const recoverableCount = useMemo(
    () =>
      accounts.filter((a) => {
        if (a.status === 'deactivated' || a.in_cooldown) return false;
        const cdRem = a.cooldown_until ? secondsUntilIso(a.cooldown_until, nowMs) : 0;
        if (cdRem > 0) return false;
        const cdExpired =
          Boolean(a.cooldown_until) &&
          (a.status === 'cooldown' || a.status === 'jailed_403' || a.status === 'session_expired');
        return cdExpired || a.status === 'session_expired';
      }).length,
    [accounts, nowMs]
  );
  const freeGoodWarnCount = overview
    ? overview.proxy_summary.free
    : 0;
  const herosms = overview?.herosms;
  const router = overview?.router;

  const isJailOrCooldown = (a: AccountItem) =>
    a.status === 'cooldown' || a.status === 'jailed_403' || a.status === 'probation' || a.in_cooldown;
  const isLiveAccount = (a: AccountItem) =>
    a.status !== 'jailed_403' &&
    a.status !== 'cooldown' &&
    a.status !== 'deactivated' &&
    !a.in_cooldown;

  const jailRecoverableCount = useMemo(
    () =>
      accounts.filter((a) => {
        if (!isJailOrCooldown(a) || a.in_cooldown) return false;
        const cdRem = a.cooldown_until ? secondsUntilIso(a.cooldown_until, nowMs) : 0;
        return cdRem <= 0;
      }).length,
    [accounts, nowMs]
  );

  const filterCounts = useMemo(() => {
    return {
      live: accounts.filter(isLiveAccount).length,
      cooldown_jail: accounts.filter(isJailOrCooldown).length,
      new: accounts.filter((a) => a.status === 'new' || a.status === 'logged_in').length,
      deactivated: accounts.filter(
        (a) => a.status === 'deactivated' || a.status === 'session_expired'
      ).length,
      all: accounts.length,
    };
  }, [accounts]);

  const matchesSearch = (a: AccountItem, q: string) => {
    if (!q) return true;
    const country = a.proxy_info?.country?.toLowerCase() ?? '';
    const host = a.proxy_info?.host?.toLowerCase() ?? '';
    const purchase = a.purchase_info?.toLowerCase() ?? '';
    const note = a.notes?.toLowerCase() ?? '';
    return (
      a.alias.toLowerCase().includes(q) ||
      a.email.toLowerCase().includes(q) ||
      country.includes(q) ||
      host.includes(q) ||
      purchase.includes(q) ||
      note.includes(q) ||
      (a.status?.toLowerCase().includes(q) ?? false)
    );
  };

  const totalSearchMatches = useMemo(() => {
    const q = searchQuery.trim().toLowerCase();
    if (!q) return 0;
    return accounts.filter((a) => matchesSearch(a, q)).length;
  }, [accounts, searchQuery]);

  const filteredAccounts = useMemo(() => {
    const q = searchQuery.trim().toLowerCase();
    return accounts
      .filter((a) => {
        if (filter === 'live' && !isLiveAccount(a)) return false;
        if (filter === 'cooldown_jail' && !isJailOrCooldown(a)) return false;
        if (filter === 'new' && a.status !== 'new' && a.status !== 'logged_in') return false;
        if (
          filter === 'deactivated' &&
          a.status !== 'deactivated' &&
          a.status !== 'session_expired'
        ) {
          return false;
        }
        return matchesSearch(a, q);
      })
      .sort((a, b) => {
        if (a.is_active !== b.is_active) return a.is_active ? -1 : 1;
        if (filter === 'live' && Boolean(a.post_jail) !== Boolean(b.post_jail)) {
          return a.post_jail ? 1 : -1;
        }
        return a.alias.localeCompare(b.alias, undefined, { numeric: true });
      });
  }, [accounts, filter, searchQuery]);

  const handleCopyEmail = async (acc: AccountItem) => {
    const ok = await copyToClipboard(acc.email);
    if (ok) {
      setCopiedEmailAlias(acc.alias);
      onNotify('info', 'Email скопирован', acc.email);
      window.setTimeout(() => setCopiedEmailAlias((prev) => (prev === acc.alias ? null : prev)), 1500);
    }
  };

  const openMoreMenu = (e: React.MouseEvent<HTMLButtonElement>, acc: AccountItem) => {
    e.stopPropagation();
    const rect = e.currentTarget.getBoundingClientRect();
    const menuWidth = 244;
    const estimatedHeight = 420;
    const openUp = window.innerHeight - rect.bottom < estimatedHeight;
    const left = Math.max(12, Math.min(window.innerWidth - menuWidth - 12, rect.right - menuWidth));
    const top = openUp ? rect.top - 6 : rect.bottom + 6;
    setMenuAnchor((prev) =>
      prev && prev.account.alias === acc.alias ? null : { account: acc, top, left, openUp }
    );
  };

  const latestQuotaCheckedAt = useMemo(() => {
    let latestTs = 0;
    let latestIso: string | null = null;
    for (const a of accounts) {
      if (!a.quota_checked_at) continue;
      const ts = Date.parse(a.quota_checked_at);
      if (!Number.isNaN(ts) && ts > latestTs) {
        latestTs = ts;
        latestIso = a.quota_checked_at;
      }
    }
    return latestIso;
  }, [accounts]);

  const filterPills: Array<{
    id: AccountFilter;
    label: string;
    count: number;
    hint?: string;
    alertDot?: boolean;
  }> = [
    {
      id: 'live',
      label: 'Живые',
      count: filterCounts.live,
      hint: 'Рабочие аккаунты без Jail, отлёги и удалённых (аккаунты «После джейла» внизу списка)',
    },
    {
      id: 'cooldown_jail',
      label: 'Jail / Отлёга',
      count: filterCounts.cooldown_jail,
      hint:
        jailRecoverableCount > 0
          ? `В отлёге / Jail: ${filterCounts.cooldown_jail} (готовы к проверке: ${jailRecoverableCount})`
          : 'Замороженные аккаунты в Jail и на отлёге',
      alertDot: jailRecoverableCount > 0,
    },
    { id: 'new', label: 'Новые', count: filterCounts.new },
    { id: 'deactivated', label: 'Деактивированы', count: filterCounts.deactivated },
    { id: 'all', label: 'Все', count: filterCounts.all, hint: 'Показать абсолютно все аккаунты включая Jail и удалённые' },
  ];

  return (
    <div className="space-y-4">
      {/* Compact KPI Strip */}
      <div className="grid grid-cols-2 lg:grid-cols-5 gap-2.5">
        <div className="rounded-xl bg-[#111318] border border-white/[0.07] px-3.5 py-2.5">
          <div className="text-[10.5px] font-medium uppercase tracking-[0.06em] text-[#7c8594]">
            Активный аккаунт
          </div>
          <div className="mt-1.5 h-[22px] flex items-baseline justify-between gap-2">
            {activeAccount ? (
              <div className="flex items-center gap-1.5 min-w-0">
                <span className="text-[15px] leading-none">
                  {activeAccount.proxy_info?.country_flag ||
                    countryToFlag(router?.upstream_country)}
                </span>
                <span className="text-[16px] font-semibold text-[#34d399] leading-none truncate">
                  {activeAccount.alias}
                </span>
              </div>
            ) : (
              <span className="text-[14px] font-medium text-[#e57373] leading-none">Не выбран</span>
            )}
            <span className="font-mono-num text-[11px] text-[#7c8594] shrink-0">
              :{router?.port ?? 18088}
            </span>
          </div>
        </div>

        <div className="rounded-xl bg-[#111318] border border-white/[0.07] px-3.5 py-2.5">
          <div className="text-[10.5px] font-medium uppercase tracking-[0.06em] text-[#7c8594]">
            Живых (codex_ready)
          </div>
          <div className="mt-1.5 h-[22px] flex items-baseline gap-1.5">
            <span className="font-mono-num text-[18px] font-semibold text-[#34d399] leading-none">
              {readyCount}
            </span>
            <span className="font-mono-num text-[11.5px] text-[#626b7a]">
              из {accounts.length}
            </span>
          </div>
        </div>

        <div className="rounded-xl bg-[#111318] border border-white/[0.07] px-3.5 py-2.5">
          <div className="text-[10.5px] font-medium uppercase tracking-[0.06em] text-[#7c8594]">
            В отлёге / Jail
          </div>
          <div className="mt-1.5 h-[22px] flex items-baseline gap-1.5">
            <span
              className={`font-mono-num text-[18px] font-semibold leading-none ${
                problemCount > 0 ? 'text-[#f0b454]' : 'text-[#cfd5df]'
              }`}
            >
              {problemCount}
            </span>
            <span className="text-[11px] text-[#626b7a]">пауза</span>
          </div>
        </div>

        <div className="rounded-xl bg-[#111318] border border-white/[0.07] px-3.5 py-2.5">
          <div className="text-[10.5px] font-medium uppercase tracking-[0.06em] text-[#7c8594]">
            Свободных прокси
          </div>
          <div className="mt-1.5 h-[22px] flex items-baseline justify-between gap-2">
            <span className="font-mono-num text-[18px] font-semibold text-[#e6e8ec] leading-none">
              {freeGoodWarnCount}
            </span>
            {overview && (
              <span className="font-mono-num text-[10.5px] text-[#7c8594]">
                <span className="text-[#34d399]">{overview.proxy_summary.good}g</span>
                {' / '}
                <span className="text-[#f0b454]">{overview.proxy_summary.warn}w</span>
              </span>
            )}
          </div>
        </div>

        <div className="rounded-xl bg-[#111318] border border-white/[0.07] px-3.5 py-2.5">
          <div className="flex items-center justify-between gap-1">
            <span className="text-[10.5px] font-medium uppercase tracking-[0.06em] text-[#7c8594]">
              Hero-SMS
            </span>
            <button
              type="button"
              disabled={refreshingBalance}
              onClick={onRefreshBalance}
              title="Обновить баланс Hero-SMS"
              className="text-[#626b7a] hover:text-[#e6e8ec] transition-colors"
            >
              <RefreshCw className={`w-3 h-3 ${refreshingBalance ? 'animate-spin' : ''}`} />
            </button>
          </div>
          <div className="mt-1.5 h-[22px] flex items-baseline gap-1.5">
            {herosms?.configured ? (
              herosms.balance !== null ? (
                <span className="font-mono-num text-[18px] font-semibold text-[#e6e8ec] leading-none">
                  ${herosms.balance.toFixed(2)}
                </span>
              ) : (
                <span className="text-[12px] text-[#f0b454]" title={herosms.error || undefined}>
                  Ошибка
                </span>
              )
            ) : (
              <span className="text-[12px] text-[#626b7a]">Не настроен</span>
            )}
          </div>
        </div>
      </div>

      {/* Warning banner if active window account hit 100% while spare pool accounts exist */}
      {(() => {
        const win = overview?.gateway?.window_account;
        if (!overview?.gateway?.running || !win?.locked_by_quota) return null;
        const suggestedAcc = win.suggested_alias
          ? accounts.find((a) => a.alias === win.suggested_alias) ?? null
          : null;
        return (
          <div className="rounded-xl bg-[#f4b740]/[0.08] border border-[#f4b740]/30 px-4 py-3 flex items-center justify-between gap-3 flex-wrap">
            <div className="flex items-start gap-2.5 min-w-0">
              <AlertTriangle className="w-4 h-4 text-[#f4b740] shrink-0 mt-0.5" />
              <div className="text-[12px] text-[#f3dfb2] leading-snug">
                <span className="font-semibold text-[#fbcf72]">
                  Окно ChatGPT.app заблокировано по квоте ({win.alias} = 100%).
                </span>{' '}
                ChatGPT.app сам проверяет лимит своего аккаунта мимо Диспетчера и вешает замок «You&apos;re out of usage». Переключите окно на свободный аккаунт — дальше Диспетчер будет держать оконный в резерве (≤ {win.reserve_pct}%).
              </div>
            </div>
            {suggestedAcc && (
              <button
                type="button"
                disabled={launchingAlias === suggestedAcc.alias}
                onClick={() => onLaunchCodex(suggestedAcc)}
                className="h-8 px-3.5 rounded-lg bg-[#22c58b]/18 hover:bg-[#22c58b]/28 border border-[#22c58b]/40 text-[12px] font-medium text-[#34d399] inline-flex items-center gap-1.5 shrink-0 disabled:opacity-40 transition-colors"
              >
                <Play className="w-3.5 h-3.5" />
                <span>
                  {launchingAlias === suggestedAcc.alias
                    ? 'Переключаю...'
                    : `Переключить окно на ${suggestedAcc.alias} и открыть Codex`}
                </span>
              </button>
            )}
          </div>
        );
      })()}

      {/* Filter pills */}
      <div className="flex items-center justify-between gap-3 flex-wrap">
        <div className="flex items-center gap-1.5 flex-wrap">
          {filterPills.map((pill) => {
            const active = filter === pill.id;
            return (
              <button
                key={pill.id}
                type="button"
                title={pill.hint}
                onClick={() => onFilterChange(pill.id)}
                className={`h-7 px-2.5 rounded-lg text-[12px] font-medium flex items-center gap-1.5 border transition-colors ${
                  active
                    ? 'bg-[#171a21] border-[#6e8eb2]/45 text-[#eef0f4]'
                    : 'bg-transparent border-white/[0.06] text-[#8a93a2] hover:text-[#dce0e8] hover:bg-white/[0.03]'
                }`}
              >
                {pill.alertDot && (
                  <span className="w-1.5 h-1.5 rounded-full bg-[#22c58b] shrink-0" />
                )}
                <span>{pill.label}</span>
                <span
                  className={`font-mono-num text-[10.5px] px-1 rounded ${
                    active ? 'bg-white/[0.08] text-[#dce0e8]' : 'text-[#626b7a]'
                  }`}
                >
                  {pill.count}
                </span>
              </button>
            );
          })}
        </div>
        <div className="flex items-center gap-2 flex-wrap">
          {accounts.length > 0 && (
            <div
              title={`Пул автопереключения (L7 Gateway): выбрано галочками ${poolSelectedCount} из ${poolEligibleAccounts.length} здоровых (готовых к работе: ${poolReadyCount}; скрыто в Jail/удалённых: ${accounts.length - filterCounts.live})`}
              className="h-7 px-2 rounded-lg border border-white/[0.08] bg-[#14171f] text-[11px] inline-flex items-center gap-1.5"
            >
              <span className="font-mono-num text-[#c7cdd8]">
                Авто-пул:{' '}
                <span className={poolSelectedCount > 0 ? 'text-[#34d399]' : 'text-[#f0b454]'}>
                  {poolSelectedCount}
                </span>
                <span className="text-[#626b7a]">/{Math.max(poolEligibleAccounts.length, poolSelectedCount)}</span>
              </span>
              <span className="w-px h-3 bg-white/[0.08]" />
              <button
                type="button"
                disabled={
                  poolBulkBusy ||
                  poolEligibleAccounts.length === 0 ||
                  poolEligibleSelectedCount === poolEligibleAccounts.length
                }
                onClick={() => onSetAutoSwitchPool(true)}
                title="Включить все здоровые аккаунты в авто-пул (аккаунты в Jail, удалённые и с меткой «После джейла» пропускаются и включаются вручную)"
                className="text-[10.5px] text-[#8aa8c9] hover:text-[#e6e8ec] disabled:opacity-35 transition-colors"
              >
                Все
              </button>
              <span className="text-[#4a5260]">·</span>
              <button
                type="button"
                disabled={poolBulkBusy || poolSelectedCount === 0}
                onClick={() => onSetAutoSwitchPool(false)}
                className="text-[10.5px] text-[#8a93a2] hover:text-[#f0b454] disabled:opacity-35 transition-colors"
              >
                Снять
              </button>
            </div>
          )}

          {overview?.gateway?.running && (
            <span
              title={`L7 Авто-диспетчер активен на 127.0.0.1:${overview.gateway.bound_port ?? overview.gateway.port} · Готовых аккаунтов: ${overview.gateway.healthy_candidates} · Автопереключений: ${overview.gateway.stats?.failovers ?? 0}`}
              className="h-7 px-2 rounded-lg border text-[11px] font-mono-num inline-flex items-center gap-1.5 bg-[#22c58b]/10 border-[#22c58b]/30 text-[#34d399]"
            >
              <ArrowRightLeft className="w-3 h-3" />
              <span>
                Gateway :{overview.gateway.bound_port ?? overview.gateway.port} ({overview.gateway.healthy_candidates})
              </span>
            </span>
          )}

          {overview?.settings && (
            <button
              type="button"
              onClick={onToggleAutoCheck}
              title={
                overview.settings.auto_check_enabled
                  ? `Фоновое автообновление лимитов: все каждые ${overview.settings.auto_check_interval_min} мин, активный каждые 15–45с + сразу после ресета (клик — выключить)`
                  : 'Автообновление лимитов выключено (клик — включить каждые 3 мин)'
              }
              className={`h-7 px-2 rounded-lg border text-[11px] font-mono-num inline-flex items-center gap-1.5 transition-colors ${
                overview.settings.auto_check_enabled
                  ? 'bg-[#22c58b]/10 hover:bg-[#22c58b]/16 border-[#22c58b]/30 text-[#34d399]'
                  : 'bg-[#e5a03b]/14 hover:bg-[#e5a03b]/22 border-[#e5a03b]/35 text-[#f0b454]'
              }`}
            >
              <span
                className={`w-1.5 h-1.5 rounded-full ${
                  overview.settings.auto_check_enabled ? 'bg-[#22c58b] animate-pulse' : 'bg-[#e5a03b]'
                }`}
              />
              <span>
                {overview.settings.auto_check_enabled
                  ? `Авто ${overview.settings.auto_check_interval_min}м`
                  : 'Авто выкл'}
              </span>
            </button>
          )}

          {overview?.settings && (
            <button
              type="button"
              onClick={onToggleAutoSwapProxy}
              title={
                overview.settings.auto_swap_proxy_on_check_error !== false
                  ? 'Авто-подбор прокси ВКЛ: если чек лимитов падает по таймауту или ошибке прокси, автоматически подбирается рабочая свободная прокси из пула (клик — выключить)'
                  : 'Авто-подбор прокси при сбое чека выключен (клик — включить)'
              }
              className={`h-7 px-2 rounded-lg border text-[11px] font-mono-num inline-flex items-center gap-1.5 transition-colors ${
                overview.settings.auto_swap_proxy_on_check_error !== false
                  ? 'bg-[#22c58b]/10 hover:bg-[#22c58b]/16 border-[#22c58b]/30 text-[#34d399]'
                  : 'bg-[#171a21] hover:bg-[#1f242e] border-white/[0.09] text-[#7c8594]'
              }`}
            >
              <Globe className="w-3 h-3" />
              <span>
                {overview.settings.auto_swap_proxy_on_check_error !== false
                  ? 'Авто-прокси'
                  : 'Авто-прокси выкл'}
              </span>
            </button>
          )}

          {latestQuotaCheckedAt && (
            <span
              className="text-[11px] text-[#7c8594] font-mono-num"
              title={`Последнее обновление лимитов: ${formatDateTimeShort(latestQuotaCheckedAt)}`}
            >
              Обн.: {formatRelativeAge(latestQuotaCheckedAt, nowMs)}
            </span>
          )}

          <button
            type="button"
            disabled={bulkQuotaRunning || accounts.length === 0}
            onClick={onCheckAllQuotas}
            title="Обновить лимиты (5h / Weekly и время ресета) для всех готовых аккаунтов через их прокси"
            className="h-7 px-2.5 rounded-lg bg-[#171a21] hover:bg-[#1f242e] border border-white/[0.09] text-[11.5px] font-medium text-[#dce0e8] flex items-center gap-1.5 transition-colors disabled:opacity-50"
          >
            <RefreshCw className={`w-3 h-3 text-[#8aa8c9] ${bulkQuotaRunning ? 'animate-spin' : ''}`} />
            <span>{bulkQuotaRunning ? 'Обновляю...' : 'Обновить лимиты'}</span>
          </button>

          <button
            type="button"
            disabled={bulkWarmupRunning || readyCount === 0}
            onClick={onWarmupAllAccounts}
            title="Отправить короткий запрос с каждого готового аккаунта через его прокси, чтобы запустить отсчёт 5-часового окна лимитов (аккаунты с уже начатым окном пропускаются)"
            className="h-7 px-2.5 rounded-lg bg-[#e5a03b]/14 hover:bg-[#e5a03b]/24 border border-[#e5a03b]/35 text-[11.5px] font-medium text-[#f4c06c] flex items-center gap-1.5 transition-colors disabled:opacity-50"
          >
            <Zap className={`w-3 h-3 ${bulkWarmupRunning ? 'animate-pulse' : ''}`} />
            <span>{bulkWarmupRunning ? 'Запуск 5h...' : 'Старт 5h'}</span>
          </button>

          <button
            type="button"
            disabled={bulkJailRunning || (readyCount === 0 && problemCount === 0)}
            onClick={onProbeJailAllAccounts}
            title="Проверить аккаунты на capacity jail (сравнение с 2 здоровыми аккаунтами пула + резервная прокси; отлёга и 100% 5h пропускаются)"
            className="h-7 px-2.5 rounded-lg bg-[#171a21] hover:bg-[#1f242e] border border-white/[0.09] text-[11.5px] font-medium text-[#dce0e8] flex items-center gap-1.5 transition-colors disabled:opacity-50"
          >
            <ShieldCheck className={`w-3 h-3 text-[#8aa8c9] ${bulkJailRunning ? 'animate-pulse' : ''}`} />
            <span>{bulkJailRunning ? 'Проверяю Jail...' : 'Проверить Jail'}</span>
          </button>

          {(recoverableCount > 0 || bulkRecoverRunning) && (
            <button
              type="button"
              disabled={bulkRecoverRunning || recoverableCount === 0}
              onClick={onRecoverExpiredAccounts}
              title="Восстановить все аккаунты с вышедшей отлёгой или истёкшей сессией: при живом токене проверяет API без открытия браузера; при 401 делает OAuth + Deep Probe + сравнение с базлайном пула."
              className="h-7 px-2.5 rounded-lg bg-[#22c58b]/14 hover:bg-[#22c58b]/24 border border-[#22c58b]/40 text-[11.5px] font-medium text-[#5eead4] flex items-center gap-1.5 transition-colors disabled:opacity-50"
            >
              <RotateCcw className={`w-3 h-3 ${bulkRecoverRunning ? 'animate-spin' : ''}`} />
              <span>
                {bulkRecoverRunning
                  ? 'Восстанавливаю...'
                  : `Восстановить (${recoverableCount})`}
              </span>
            </button>
          )}

          <span className="text-[11.5px] text-[#626b7a] font-mono-num pl-1">
            Показано: {filteredAccounts.length}
          </span>
        </div>
      </div>

      {/* Accounts list */}
      {filteredAccounts.length === 0 ? (
        <div className="rounded-xl bg-[#111318] border border-white/[0.07] py-14 px-6 text-center">
          <div className="text-[14px] font-medium text-[#d5dae2]">
            {accounts.length === 0 ? 'В базе пока нет аккаунтов' : 'Нет аккаунтов по текущему фильтру'}
          </div>
          <p className="mt-1 text-[12px] text-[#7c8594]">
            {accounts.length === 0
              ? 'Добавьте первый аккаунт вручную или загрузите пачкой с привязкой otpauth://.'
              : 'Попробуйте сбросить фильтр статуса или поисковый запрос.'}
          </p>
          {accounts.length === 0 ? (
            <button
              type="button"
              onClick={onOpenAddModal}
              className="mt-4 h-8 px-3.5 rounded-lg bg-[#232b37] hover:bg-[#2a3444] border border-[#6e8eb2]/40 text-[12.5px] font-medium text-[#edf2f8] inline-flex items-center gap-1.5"
            >
              <Plus className="w-3.5 h-3.5" />
              <span>Добавить аккаунт</span>
            </button>
          ) : filter !== 'all' && (totalSearchMatches > 0 || filterCounts.cooldown_jail > 0) ? (
            <div className="mt-4 flex items-center justify-center gap-2 flex-wrap">
              {totalSearchMatches > 0 && (
                <button
                  type="button"
                  onClick={() => onFilterChange('all')}
                  className="h-8 px-3.5 rounded-lg bg-[#1c2632] hover:bg-[#243140] border border-[#6e8eb2]/40 text-[12px] font-medium text-[#edf2f8] inline-flex items-center gap-1.5"
                >
                  <span>Показать совпадения во всех ({totalSearchMatches})</span>
                </button>
              )}
              {!searchQuery.trim() && filter === 'live' && filterCounts.cooldown_jail > 0 && (
                <button
                  type="button"
                  onClick={() => onFilterChange('cooldown_jail')}
                  className="h-8 px-3.5 rounded-lg bg-[#171a21] hover:bg-[#1f242e] border border-white/[0.1] text-[12px] font-medium text-[#dce0e8] inline-flex items-center gap-1.5"
                >
                  <span>Открыть Jail / Отлёга ({filterCounts.cooldown_jail})</span>
                </button>
              )}
            </div>
          ) : null}
        </div>
      ) : (
        <div className="space-y-2">
          {filteredAccounts.map((acc) => {
            const st = STATUS_META[acc.status] ?? {
              label: acc.status,
              badge: 'bg-white/[0.06] text-[#aeb6c4] border-white/[0.1]',
              dot: 'bg-[#8a93a2]',
              hint: acc.status,
            };
            const cdRemaining = acc.cooldown_until
              ? secondsUntilIso(acc.cooldown_until, nowMs)
              : 0;
            const q5hResetSec = acc.quota_5h_reset_at
              ? secondsUntilIso(acc.quota_5h_reset_at, nowMs)
              : 0;
            const qWeeklyResetSec = acc.quota_weekly_reset_at
              ? secondsUntilIso(acc.quota_weekly_reset_at, nowMs)
              : 0;
            const checkedTs = acc.quota_checked_at ? Date.parse(acc.quota_checked_at) : 0;
            const q5hResetTs = acc.quota_5h_reset_at ? Date.parse(acc.quota_5h_reset_at) : 0;
            const qWeeklyResetTs = acc.quota_weekly_reset_at
              ? Date.parse(acc.quota_weekly_reset_at)
              : 0;
            const q5hStaleAfterReset =
              Boolean(acc.quota_5h_reset_at) &&
              q5hResetSec <= 0 &&
              (acc.quota_5h_used_pct ?? 0) > 0 &&
              (!checkedTs || (q5hResetTs > 0 && checkedTs < q5hResetTs));
            const qWeeklyStaleAfterReset =
              Boolean(acc.quota_weekly_reset_at) &&
              qWeeklyResetSec <= 0 &&
              (acc.quota_weekly_used_pct ?? 0) > 0 &&
              (!checkedTs || (qWeeklyResetTs > 0 && checkedTs < qWeeklyResetTs));
            const isDeactivated = acc.status === 'deactivated';
            const isCooldownExpired =
              !acc.in_cooldown &&
              cdRemaining <= 0 &&
              (acc.status === 'cooldown' ||
                acc.status === 'jailed_403' ||
                (acc.status === 'session_expired' && Boolean(acc.cooldown_until)));
            const needsRecover =
              !isDeactivated &&
              !acc.in_cooldown &&
              cdRemaining <= 0 &&
              (isCooldownExpired || acc.status === 'session_expired');
            const isSwitching = switchingAlias === acc.alias;
            const pInfo = acc.proxy_info;
            const inAutoPool = acc.auto_switch_enabled !== false;

            return (
              <div
                key={acc.alias}
                className={`group relative rounded-xl border transition-colors px-3.5 py-2.5 ${
                  acc.is_active
                    ? 'bg-[#121716] border-[#22c58b]/40 shadow-[inset_2px_0_0_#22c58b]'
                    : 'bg-[#111318] border-white/[0.07] hover:border-white/[0.13]'
                }`}
              >
                <div className="grid grid-cols-1 xl:grid-cols-[minmax(270px,1.35fr)_minmax(215px,1.05fr)_minmax(155px,0.8fr)_auto] gap-2.5 items-center">
                  {/* Column 1: Pool checkbox + Identity */}
                  <div className="min-w-0 flex items-start gap-2.5">
                    <button
                      type="button"
                      role="checkbox"
                      aria-checked={inAutoPool}
                      aria-label={`Автопереключение для ${acc.alias}`}
                      onClick={() => onToggleAutoSwitch(acc)}
                      title={
                        inAutoPool
                          ? 'В пуле автопереключения (L7 Gateway) — нажмите, чтобы исключить'
                          : 'Исключён из автопереключения — нажмите, чтобы вернуть в пул'
                      }
                      className={`mt-[3px] w-4 h-4 rounded-[4px] border flex items-center justify-center shrink-0 transition-colors ${
                        inAutoPool
                          ? 'bg-[#22c58b]/18 border-[#22c58b]/55 text-[#34d399] hover:bg-[#22c58b]/28'
                          : 'bg-[#0b0c0f] border-white/[0.18] hover:border-white/[0.38] text-transparent'
                      }`}
                    >
                      <Check className="w-2.5 h-2.5 stroke-[2.75]" />
                    </button>

                    <div className="min-w-0 flex-1 space-y-1">
                      <div className="flex items-center gap-1.5 flex-nowrap overflow-hidden">
                        <span className="text-[13.5px] font-semibold text-[#f0f2f6] tracking-[-0.01em] shrink-0">
                          {acc.alias}
                        </span>
                        {acc.is_active && (
                          <span className="inline-flex items-center px-1.5 py-0.5 rounded text-[10px] font-semibold tracking-[0.04em] bg-[#22c58b]/18 text-[#34d399] border border-[#22c58b]/35 shrink-0">
                            АКТИВЕН
                          </span>
                        )}
                        <span
                          title={st.hint}
                          className={`inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-[10.5px] font-medium border shrink-0 cursor-help ${st.badge}`}
                        >
                          <span className={`w-1.5 h-1.5 rounded-full ${st.dot}`} />
                          {st.label}
                        </span>
                        {acc.post_jail && (
                          <button
                            type="button"
                            onClick={() => onEditMeta(acc)}
                            title="После джейла: галочка автопереключения снята автоматически; если включить вручную, L7 Gateway использует этот аккаунт строго 2-м приоритетом (после здоровых). Клик — изменить метку."
                            className="px-1.5 py-0.5 rounded text-[10px] font-medium bg-[#e5a03b]/12 hover:bg-[#e5a03b]/20 text-[#f0b454] border border-[#e5a03b]/30 shrink-0 transition-colors"
                          >
                            После джейла
                          </button>
                        )}
                        {acc.plan_type && (
                          <span className="px-1.5 py-0.5 rounded text-[10px] font-semibold uppercase tracking-[0.04em] bg-white/[0.06] text-[#c7cdd8] border border-white/[0.08] shrink-0">
                            {acc.plan_type}
                          </span>
                        )}
                        {acc.purchase_info && (
                          <button
                            type="button"
                            onClick={() => onEditMeta(acc)}
                            title={`Цена / способ покупки: ${acc.purchase_info} (клик — изменить)`}
                            className="px-1.5 py-0.5 rounded text-[10px] font-medium bg-[#1a202c] hover:bg-[#232b3a] text-[#b9cde6] border border-[#6e8eb2]/25 truncate max-w-[130px] transition-colors"
                          >
                            {acc.purchase_info}
                          </button>
                        )}
                      </div>

                      <div className="flex items-center gap-1.5 flex-nowrap text-[11.5px] min-w-0">
                        <button
                          type="button"
                          onClick={() => void handleCopyEmail(acc)}
                          title={`Скопировать email: ${acc.email}`}
                          className="inline-flex items-center gap-1 text-[#98a0ae] hover:text-[#e6e8ec] transition-colors min-w-0 max-w-[185px]"
                        >
                          <span className="truncate">{acc.email}</span>
                          {copiedEmailAlias === acc.alias ? (
                            <Check className="w-3 h-3 text-[#22c58b] shrink-0" />
                          ) : (
                            <Copy className="w-3 h-3 opacity-50 shrink-0" />
                          )}
                        </button>

                        {acc.phone && (
                          <span
                            className="inline-flex items-center gap-0.5 text-[10.5px] text-[#7c8594] font-mono-num shrink-0"
                            title={`Телефон: ${acc.phone}`}
                          >
                            <Smartphone className="w-3 h-3" />
                          </span>
                        )}

                        {cdRemaining > 0 ? (
                          <span
                            title={`Отлёга до ${formatDateTimeShort(acc.cooldown_until)} — не дёргать до окончания таймера`}
                            className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded bg-[#e5a03b]/12 text-[#f0b454] border border-[#e5a03b]/25 font-mono-num text-[10.5px] shrink-0 whitespace-nowrap cursor-help"
                          >
                            <Clock className="w-2.5 h-2.5" />
                            {formatRemainingSeconds(cdRemaining)}
                          </span>
                        ) : isCooldownExpired ? (
                          <span
                            title="Таймер отлёги истёк — нажмите «Восстановить» (если токен жив, проверит API без браузера; сравнит с базлайном пула)"
                            className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded bg-[#22c58b]/12 text-[#5eead4] border border-[#22c58b]/25 text-[10.5px] font-medium shrink-0 whitespace-nowrap cursor-help"
                          >
                            Отлёга вышла
                          </span>
                        ) : null}

                        {acc.email_change_ready && (
                          <span className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded bg-[#22c58b]/12 text-[#34d399] border border-[#22c58b]/25 text-[10.5px] font-medium shrink-0 whitespace-nowrap">
                            Email ✓
                          </span>
                        )}

                        <button
                          type="button"
                          onClick={() => onEditMeta(acc)}
                          title={
                            acc.purchase_info || acc.notes
                              ? 'Изменить цену и заметку'
                              : 'Добавить цену / способ покупки и заметку'
                          }
                          className={`p-0.5 rounded text-[#7c8594] hover:text-[#dce0e8] transition-opacity shrink-0 ${
                            acc.purchase_info || acc.notes
                              ? 'opacity-45 group-hover:opacity-100'
                              : 'opacity-0 group-hover:opacity-75 hover:!opacity-100'
                          }`}
                        >
                          <Pencil className="w-3 h-3" />
                        </button>
                      </div>

                      {acc.notes && (
                        <button
                          type="button"
                          onClick={() => onEditMeta(acc)}
                          title={`${acc.notes} (клик — изменить)`}
                          className="block max-w-full text-left text-[11px] leading-tight text-[#7c8594] hover:text-[#b6becb] truncate transition-colors"
                        >
                          {acc.notes}
                        </button>
                      )}
                    </div>
                  </div>

                  {/* Column 2: Quotas, Reset Timers & Probe latency */}
                  <div className="space-y-1.5">
                    <div className="grid grid-cols-2 gap-2.5">
                      <div
                        title={
                          acc.quota_5h_used_pct != null
                            ? `5h окно: использовано ${Math.round(acc.quota_5h_used_pct)}%, осталось ${Math.max(0, 100 - Math.round(acc.quota_5h_used_pct))}%${
                                acc.quota_5h_reset_at
                                  ? ` · Ресет: ${formatDateTimeShort(acc.quota_5h_reset_at)}`
                                  : ''
                              }`
                            : undefined
                        }
                      >
                        <div className="flex items-center justify-between text-[10.5px]">
                          <span className="text-[#7c8594]">5h</span>
                          <span
                            className={`font-mono-num ${
                              q5hStaleAfterReset ? 'text-[#7c8594]' : 'text-[#cfd5df]'
                            }`}
                          >
                            {q5hStaleAfterReset
                              ? '0%*'
                              : acc.quota_5h_used_pct != null
                                ? `${Math.round(acc.quota_5h_used_pct)}%`
                                : '—'}
                          </span>
                        </div>
                        <div className="mt-1 h-1.5 rounded-full bg-white/[0.07] overflow-hidden">
                          <div
                            className={`h-full rounded-full transition-all ${
                              q5hStaleAfterReset
                                ? 'bg-white/[0.15]'
                                : acc.quota_5h_used_pct != null
                                  ? quotaBarColor(acc.quota_5h_used_pct)
                                  : 'bg-transparent'
                            }`}
                            style={{
                              width: q5hStaleAfterReset
                                ? '0%'
                                : `${Math.max(0, Math.min(100, acc.quota_5h_used_pct ?? 0))}%`,
                            }}
                          />
                        </div>
                        <div className="mt-0.5 text-[9.5px] font-mono-num text-[#7c8594] truncate">
                          {q5hResetSec > 0 ? (
                            <span>↻ {formatRemainingSeconds(q5hResetSec)}</span>
                          ) : q5hStaleAfterReset ? (
                            <button
                              type="button"
                              onClick={() => onRunAction(acc.alias, 'auto-proxy')}
                              title="Чек завис — кликните, чтобы подобрать свободную прокси из пула и обновить лимиты"
                              className="text-[#93c5fd] hover:text-[#bfdbfe] underline decoration-dotted underline-offset-2 cursor-pointer"
                            >
                              ↻ ждёт чек
                            </button>
                          ) : acc.quota_5h_used_pct === 0 ? (
                            <span className="text-[#626b7a]">не начато</span>
                          ) : acc.quota_5h_reset_at ? (
                            <span className="text-[#34d399]/80">↻ обновлён</span>
                          ) : (
                            <span className="text-[#525a68]">—</span>
                          )}
                        </div>
                      </div>

                      <div
                        title={
                          acc.quota_weekly_used_pct != null
                            ? `Weekly окно: использовано ${Math.round(acc.quota_weekly_used_pct)}%, осталось ${Math.max(0, 100 - Math.round(acc.quota_weekly_used_pct))}%${
                                acc.quota_weekly_reset_at
                                  ? ` · Ресет: ${formatDateTimeShort(acc.quota_weekly_reset_at)}`
                                  : ''
                              }`
                            : undefined
                        }
                      >
                        <div className="flex items-center justify-between text-[10.5px]">
                          <span className="text-[#7c8594]">Weekly</span>
                          <span
                            className={`font-mono-num ${
                              qWeeklyStaleAfterReset ? 'text-[#7c8594]' : 'text-[#cfd5df]'
                            }`}
                          >
                            {qWeeklyStaleAfterReset
                              ? '0%*'
                              : acc.quota_weekly_used_pct != null
                                ? `${Math.round(acc.quota_weekly_used_pct)}%`
                                : '—'}
                          </span>
                        </div>
                        <div className="mt-1 h-1.5 rounded-full bg-white/[0.07] overflow-hidden">
                          <div
                            className={`h-full rounded-full transition-all ${
                              qWeeklyStaleAfterReset
                                ? 'bg-white/[0.15]'
                                : acc.quota_weekly_used_pct != null
                                  ? quotaBarColor(acc.quota_weekly_used_pct)
                                  : 'bg-transparent'
                            }`}
                            style={{
                              width: qWeeklyStaleAfterReset
                                ? '0%'
                                : `${Math.max(0, Math.min(100, acc.quota_weekly_used_pct ?? 0))}%`,
                            }}
                          />
                        </div>
                        <div className="mt-0.5 text-[9.5px] font-mono-num text-[#7c8594] truncate">
                          {qWeeklyResetSec > 0 ? (
                            <span>↻ {formatRemainingSeconds(qWeeklyResetSec)}</span>
                          ) : qWeeklyStaleAfterReset ? (
                            <button
                              type="button"
                              onClick={() => onRunAction(acc.alias, 'auto-proxy')}
                              title="Чек завис — кликните, чтобы подобрать свободную прокси из пула и обновить лимиты"
                              className="text-[#93c5fd] hover:text-[#bfdbfe] underline decoration-dotted underline-offset-2 cursor-pointer"
                            >
                              ↻ ждёт чек
                            </button>
                          ) : acc.quota_weekly_reset_at ? (
                            <span className="text-[#34d399]/80">↻ обновлён</span>
                          ) : (
                            <span className="text-[#525a68]">—</span>
                          )}
                        </div>
                      </div>
                    </div>

                    <div className="flex items-center justify-between gap-1.5 flex-nowrap overflow-hidden text-[10.5px]">
                      {(() => {
                        const probeSuffix = formatProbeSuffix(acc.last_jail_status);
                        const hasProbe = acc.last_probe_latency_ms != null || probeSuffix !== null;
                        return hasProbe ? (
                          <span
                            className={`inline-flex items-center gap-1 px-1.5 py-0.5 rounded border font-mono-num min-w-0 max-w-full ${latencyTone(
                              acc.last_probe_latency_ms,
                              acc.last_jail_status
                            )}`}
                            title={formatProbeTooltip(acc)}
                          >
                            <Activity className="w-2.5 h-2.5 shrink-0" />
                            <span className="shrink-0">{formatLatencyMs(acc.last_probe_latency_ms)}</span>
                            {probeSuffix && (
                              <span className="opacity-90 truncate">· {probeSuffix}</span>
                            )}
                          </span>
                        ) : (
                          <span className="text-[#7c8594]">Проба не запускалась</span>
                        );
                      })()}

                      {acc.quota_checked_at && (
                        <span
                          className="text-[9.5px] font-mono-num text-[#626b7a] shrink-0 whitespace-nowrap"
                          title={`Лимиты обновлены: ${formatDateTimeShort(acc.quota_checked_at)}`}
                        >
                          {formatRelativeAge(acc.quota_checked_at, nowMs)}
                        </span>
                      )}
                    </div>
                  </div>

                  {/* Column 3: Proxy chip */}
                  <div className="min-w-0 space-y-1">
                    <button
                      type="button"
                      onClick={() => onOpenProxyPicker(acc)}
                      title="Нажмите, чтобы сменить прокси аккаунта"
                      className="w-full text-left px-2.5 py-1.5 rounded-lg bg-[#0b0c0f]/80 hover:bg-[#171a21] border border-white/[0.06] hover:border-white/[0.14] transition-colors"
                    >
                      {pInfo ? (
                        <div className="space-y-0.5">
                          <div className="flex items-center justify-between gap-1.5">
                            <span className="inline-flex items-center gap-1.5 text-[11.5px] font-medium text-[#dce0e8] min-w-0">
                              <span className="leading-none">{pInfo.country_flag}</span>
                              <span className="font-mono-num">{pInfo.country || '??'}</span>
                              {pInfo.verdict === 'warn' && (
                                <span className="px-1 py-[1px] rounded text-[9.5px] font-semibold bg-[#e5a03b]/16 text-[#f0b454]">
                                  warn
                                </span>
                              )}
                              {(pInfo.verdict === 'burned' || pInfo.verdict === 'dead') && (
                                <span className="px-1 py-[1px] rounded text-[9.5px] font-semibold bg-[#e55b5b]/16 text-[#f07575]">
                                  {pInfo.verdict}
                                </span>
                              )}
                            </span>
                            <span className="font-mono-num text-[10.5px] text-[#7c8594] shrink-0">
                              {formatLatencyMs(pInfo.openai_latency_ms)}
                            </span>
                          </div>
                          <div className="font-mono-num text-[10.5px] text-[#7c8594] truncate">
                            {pInfo.host}:{pInfo.port}
                          </div>
                        </div>
                      ) : (
                        <div className="flex items-center gap-1.5 text-[11.5px] text-[#e5a03b]">
                          <AlertTriangle className="w-3.5 h-3.5 shrink-0" />
                          <span>Назначить прокси</span>
                        </div>
                      )}
                    </button>
                    {(q5hStaleAfterReset ||
                      qWeeklyStaleAfterReset ||
                      !pInfo ||
                      pInfo.verdict === 'dead' ||
                      pInfo.verdict === 'burned') &&
                      !isDeactivated && (
                        <button
                          type="button"
                          onClick={() => onRunAction(acc.alias, 'auto-proxy')}
                          title="Подобрать рабочую свободную прокси из пула и перепроверить лимиты"
                          className="w-full h-6 px-2 rounded-md bg-[#1c2632] hover:bg-[#243140] border border-[#6e8eb2]/40 text-[10.5px] font-medium text-[#93c5fd] flex items-center justify-center gap-1 transition-colors"
                        >
                          <RefreshCw className="w-2.5 h-2.5 shrink-0" />
                          <span className="truncate">Подобрать прокси</span>
                        </button>
                      )}
                  </div>

                  {/* Column 4: Primary actions */}
                  <div className="flex items-center gap-1.5 flex-nowrap xl:justify-end">
                    {acc.is_active ? (
                      <button
                        type="button"
                        disabled={isDeactivated || launchingAlias === acc.alias}
                        onClick={() => onLaunchCodex(acc)}
                        title="Запустить (или перезапустить) Codex.app под этим аккаунтом и его прокси"
                        className="h-7 min-w-[116px] justify-center px-2.5 rounded-lg text-[11.5px] font-medium flex items-center gap-1.5 border transition-colors shrink-0 bg-[#22c58b]/16 hover:bg-[#22c58b]/26 border-[#22c58b]/40 text-[#34d399] disabled:opacity-50"
                      >
                        <Play className="w-3 h-3 fill-current shrink-0" />
                        <span>
                          {launchingAlias === acc.alias ? 'Запуск...' : 'Открыть Codex'}
                        </span>
                      </button>
                    ) : needsRecover ? (
                      <button
                        type="button"
                        onClick={() => onRunAction(acc.alias, 'recover')}
                        title="Восстановить аккаунт в 1 клик: если токен активен, проверяет Jail сразу по API без браузера; при истёкшей сессии делает OAuth + Deep Probe + сравнение с 2 здоровыми акками пула."
                        className="h-7 min-w-[116px] justify-center px-2.5 rounded-lg text-[11.5px] font-medium flex items-center gap-1.5 border transition-colors shrink-0 bg-[#22c58b]/14 hover:bg-[#22c58b]/24 border-[#22c58b]/40 text-[#5eead4]"
                      >
                        <RotateCcw className="w-3 h-3 shrink-0" />
                        <span>Восстановить</span>
                      </button>
                    ) : acc.status === 'probation' ? (
                      <button
                        type="button"
                        onClick={() => onRunAction(acc.alias, 'probe-jail', { via: 'deep' })}
                        title="Запустить Deep Probe (со сравнением с базлайном пула) и перевести аккаунт в рабочий статус"
                        className="h-7 min-w-[116px] justify-center px-2.5 rounded-lg text-[11.5px] font-medium flex items-center gap-1.5 border transition-colors shrink-0 bg-[#6e8eb2]/16 hover:bg-[#6e8eb2]/26 border-[#6e8eb2]/40 text-[#93c5fd]"
                      >
                        <ShieldCheck className="w-3 h-3 shrink-0" />
                        <span>Проверить</span>
                      </button>
                    ) : (
                      <button
                        type="button"
                        disabled={isDeactivated || isSwitching}
                        onClick={() => onSwitch(acc)}
                        className={`h-7 min-w-[116px] justify-center px-2.5 rounded-lg text-[11.5px] font-medium flex items-center gap-1.5 border transition-colors shrink-0 ${
                          isDeactivated
                            ? 'bg-white/[0.03] border-white/[0.06] text-[#555e6d] cursor-not-allowed'
                            : 'bg-[#1c2632] hover:bg-[#243140] border-[#6e8eb2]/40 text-[#e9f0f8]'
                        }`}
                      >
                        <ArrowRightLeft className="w-3 h-3 shrink-0" />
                        <span>{isSwitching ? '...' : 'Переключить'}</span>
                      </button>
                    )}

                    <button
                      type="button"
                      onClick={() => onRunAction(acc.alias, 'open', { headless: false })}
                      title="Открыть видимое окно браузера AliasMode"
                      className="h-7 px-2 rounded-lg bg-[#171a21] hover:bg-[#1f242e] border border-white/[0.08] text-[11.5px] text-[#c7cdd8] flex items-center gap-1 transition-colors shrink-0"
                    >
                      <Monitor className="w-3 h-3 text-[#8aa8c9]" />
                      <span>Браузер</span>
                    </button>

                    <button
                      type="button"
                      onClick={() => onRunAction(acc.alias, 'check')}
                      title="Проверить квоты (read-only wham/usage)"
                      className="h-7 px-2 rounded-lg bg-[#171a21] hover:bg-[#1f242e] border border-white/[0.08] text-[11.5px] text-[#c7cdd8] flex items-center gap-1 transition-colors shrink-0"
                    >
                      <Sparkles className="w-3 h-3 text-[#8aa8c9]" />
                      <span>Квоты</span>
                    </button>

                    <button
                      type="button"
                      onClick={() => {
                        if (cdRemaining > 0) {
                          const ok = window.confirm(
                            `Аккаунт ${acc.alias} сейчас в отлёге ещё ${formatRemainingSeconds(cdRemaining)}. Проверить на Jail принудительно?`
                          );
                          if (!ok) return;
                          onRunAction(acc.alias, 'probe-jail', { force: true });
                        } else {
                          onRunAction(acc.alias, 'probe-jail');
                        }
                      }}
                      title={
                        cdRemaining > 0
                          ? `Аккаунт в отлёге ещё ${formatRemainingSeconds(cdRemaining)} (клик — принудительная проверка)`
                          : 'Проверить на capacity jail (3 пробы + резервная прокси)'
                      }
                      className="h-7 px-2 rounded-lg bg-[#171a21] hover:bg-[#1f242e] border border-white/[0.08] text-[11.5px] text-[#c7cdd8] flex items-center gap-1 transition-colors shrink-0"
                    >
                      <ShieldCheck className="w-3 h-3 text-[#8aa8c9]" />
                      <span>Jail</span>
                    </button>

                    <button
                      type="button"
                      disabled={!acc.has_totp}
                      onClick={() => acc.has_totp && onOpen2FA(acc.alias)}
                      title={acc.has_totp ? 'Показать 2FA код и QR' : '2FA не привязан'}
                      className={`h-7 w-[52px] justify-center rounded-lg border text-[11.5px] flex items-center gap-1 transition-colors shrink-0 ${
                        acc.has_totp
                          ? 'bg-[#171a21] hover:bg-[#1f242e] border-white/[0.08] text-[#c7cdd8]'
                          : 'bg-white/[0.02] border-white/[0.05] text-[#4c5563] cursor-not-allowed opacity-50'
                      }`}
                    >
                      <KeyRound className={`w-3 h-3 ${acc.has_totp ? 'text-[#22c58b]' : 'text-[#4c5563]'}`} />
                      <span>2FA</span>
                    </button>

                    <button
                      type="button"
                      onClick={(e) => openMoreMenu(e, acc)}
                      title="Дополнительные действия"
                      className={`h-7 w-7 rounded-lg border flex items-center justify-center transition-colors shrink-0 ${
                        menuAnchor?.account.alias === acc.alias
                          ? 'bg-[#222733] border-[#6e8eb2]/50 text-[#edf0f4]'
                          : 'bg-[#171a21] hover:bg-[#1f242e] border-white/[0.08] text-[#98a0ae] hover:text-[#edf0f4]'
                      }`}
                    >
                      <MoreHorizontal className="w-3.5 h-3.5" />
                    </button>
                  </div>
                </div>
              </div>
            );
          })}
        </div>
      )}

      {/* Portal Popover Menu for "Ещё" (•••) */}
      {menuAnchor &&
        createPortal(
          <div
            ref={menuRef}
            style={{
              position: 'fixed',
              left: `${menuAnchor.left}px`,
              top: menuAnchor.openUp ? undefined : `${menuAnchor.top}px`,
              bottom: menuAnchor.openUp ? `${window.innerHeight - menuAnchor.top}px` : undefined,
            }}
            className="z-50 w-[244px] max-h-[calc(100vh-24px)] overflow-y-auto rounded-xl bg-[#161921] border border-white/[0.12] shadow-[0_18px_48px_rgba(0,0,0,0.75)] py-1.5 text-[12px] animate-modal"
          >
            <div className="px-3 py-1 text-[11px] font-mono-num font-semibold text-[#7c8594]">
              {menuAnchor.account.alias}
            </div>

            <MenuBtn
              icon={Play}
              label={
                menuAnchor.account.is_active
                  ? 'Открыть / перезапустить Codex'
                  : 'Переключить и открыть Codex'
              }
              onClick={() => {
                onLaunchCodex(menuAnchor.account);
                setMenuAnchor(null);
              }}
            />
            <MenuBtn
              icon={Zap}
              label="Старт 5h окна (прогрев)"
              tone="amber"
              onClick={() => {
                onRunAction(menuAnchor.account.alias, 'warmup', { only_idle: false });
                setMenuAnchor(null);
              }}
            />
            <div className="my-1 border-t border-white/[0.06]" />

            <MenuBtn
              icon={RotateCcw}
              label="Восстановить (релогин + Jail)"
              onClick={() => {
                onRunAction(menuAnchor.account.alias, 'recover');
                setMenuAnchor(null);
              }}
            />
            <MenuBtn
              icon={LogIn}
              label="Войти (Login)"
              onClick={() => {
                onRunAction(menuAnchor.account.alias, 'login');
                setMenuAnchor(null);
              }}
            />
            <MenuBtn
              icon={ShieldCheck}
              label="Codex OAuth"
              onClick={() => {
                onRunAction(menuAnchor.account.alias, 'codex-auth');
                setMenuAnchor(null);
              }}
            />
            <MenuBtn
              icon={LogOut}
              label="Сбросить сессии (Log out all)"
              onClick={() => {
                onRunAction(menuAnchor.account.alias, 'logout-all');
                setMenuAnchor(null);
              }}
            />

            <div className="my-1 border-t border-white/[0.07]" />

            <MenuBtn
              icon={MailCheck}
              label="Проверить смену email"
              onClick={() => {
                onRunAction(menuAnchor.account.alias, 'check-email-ready');
                setMenuAnchor(null);
              }}
            />
            <MenuBtn
              icon={KeyRound}
              label="Сменить 2FA"
              onClick={() => {
                onRunAction(menuAnchor.account.alias, 'rotate-2fa');
                setMenuAnchor(null);
              }}
            />
            <MenuBtn
              icon={Phone}
              label="Привязать телефон"
              onClick={() => {
                onRunAction(menuAnchor.account.alias, 'bind-phone');
                setMenuAnchor(null);
              }}
            />

            <div className="my-1 border-t border-white/[0.07]" />

            {menuAnchor.account.in_cooldown ? (
              <MenuBtn
                icon={Snowflake}
                label="Снять Cooldown"
                tone="live"
                onClick={() => {
                  onRunAction(menuAnchor.account.alias, 'clear-cooldown');
                  setMenuAnchor(null);
                }}
              />
            ) : (
              <MenuBtn
                icon={Clock}
                label="Поставить Cooldown (48ч)"
                tone="amber"
                onClick={() => {
                  onRunAction(menuAnchor.account.alias, 'cooldown', { hours: 48 });
                  setMenuAnchor(null);
                }}
              />
            )}

            <MenuBtn
              icon={Tag}
              label="Цена и заметка"
              onClick={() => {
                onEditMeta(menuAnchor.account);
                setMenuAnchor(null);
              }}
            />
            <MenuBtn
              icon={Globe}
              label="Сменить прокси"
              onClick={() => {
                onOpenProxyPicker(menuAnchor.account);
                setMenuAnchor(null);
              }}
            />
            <MenuBtn
              icon={RefreshCw}
              label="Подобрать свободную прокси"
              onClick={() => {
                onRunAction(menuAnchor.account.alias, 'auto-proxy');
                setMenuAnchor(null);
              }}
            />

            <div className="my-1 border-t border-white/[0.07]" />

            <MenuBtn
              icon={Trash2}
              label="Удалить"
              tone="danger"
              onClick={() => {
                onRequestDelete(menuAnchor.account, false);
                setMenuAnchor(null);
              }}
            />
            <MenuBtn
              icon={ShieldAlert}
              label="Удалить + Чёрный список"
              tone="danger"
              onClick={() => {
                onRequestDelete(menuAnchor.account, true);
                setMenuAnchor(null);
              }}
            />
          </div>,
          document.body
        )}
    </div>
  );
}

function MenuBtn({
  icon: Icon,
  label,
  tone = 'default',
  onClick,
}: {
  icon: typeof LogIn;
  label: string;
  tone?: 'default' | 'live' | 'amber' | 'danger';
  onClick: () => void;
}) {
  const toneCls =
    tone === 'danger'
      ? 'text-[#f07575] hover:bg-[#e55b5b]/12'
      : tone === 'amber'
        ? 'text-[#f0b454] hover:bg-[#e5a03b]/12'
        : tone === 'live'
          ? 'text-[#34d399] hover:bg-[#22c58b]/12'
          : 'text-[#d0d5df] hover:bg-white/[0.06]';

  return (
    <button
      type="button"
      onClick={onClick}
      className={`w-full px-3 py-1.5 text-left flex items-center gap-2 transition-colors ${toneCls}`}
    >
      <Icon className="w-3.5 h-3.5 shrink-0 opacity-85" />
      <span className="truncate">{label}</span>
    </button>
  );
}
