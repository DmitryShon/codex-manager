import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  Activity,
  AlertTriangle,
  Loader2,
  RefreshCw,
  Search,
  X,
} from 'lucide-react';
import { ApiError, api } from './api';
import { AccountsView, type AccountFilter } from './components/AccountsView';
import {
  JobsAndBlacklistView,
  type OperationsTab,
} from './components/JobsAndBlacklistView';
import { ProxiesView } from './components/ProxiesView';
import { SettingsView } from './components/SettingsView';
import { Sidebar } from './components/Sidebar';
import { ToastContainer } from './components/ToastContainer';
import { AccountMetaModal } from './components/modals/AccountMetaModal';
import { AddAccountsModal } from './components/modals/AddAccountsModal';
import { AssignProxyModal } from './components/modals/AssignProxyModal';
import {
  ConfirmModal,
  type ConfirmDialogState,
} from './components/modals/ConfirmModal';
import { TwoFAModal } from './components/modals/TwoFAModal';
import type {
  AccountItem,
  BlacklistItem,
  EventItem,
  JobRecord,
  NavSection,
  OverviewResponse,
  ProxyInfo,
  StreamEvent,
  ToastItem,
  ToastTone,
  UpdateCheckResponse,
} from './types';

const SECTION_TITLES: Record<NavSection, string> = {
  accounts: 'Аккаунты',
  proxies: 'Прокси-пул',
  operations: 'Задачи и ЧС',
  settings: 'Настройки',
};

export function App() {
  const [section, setSection] = useState<NavSection>('accounts');
  const [opsTab, setOpsTab] = useState<OperationsTab>('jobs');

  const [overview, setOverview] = useState<OverviewResponse | null>(null);
  const [proxies, setProxies] = useState<ProxyInfo[]>([]);
  const [jobs, setJobs] = useState<JobRecord[]>([]);
  const [blacklist, setBlacklist] = useState<BlacklistItem[]>([]);
  const [events, setEvents] = useState<EventItem[]>([]);
  const [eventsAliasFilter, setEventsAliasFilter] = useState('');

  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [refreshingBalance, setRefreshingBalance] = useState(false);
  const [sseConnected, setSseConnected] = useState(false);

  const [searchQuery, setSearchQuery] = useState('');
  const [accountFilter, setAccountFilter] = useState<AccountFilter>('live');

  const [switchingAlias, setSwitchingAlias] = useState<string | null>(null);
  const [launchingAlias, setLaunchingAlias] = useState<string | null>(null);
  const [updateInfo, setUpdateInfo] = useState<UpdateCheckResponse | null>(null);
  const [checkingUpdates, setCheckingUpdates] = useState(false);
  const [addModalOpen, setAddModalOpen] = useState(false);
  const [editMetaAccount, setEditMetaAccount] = useState<AccountItem | null>(null);
  const [poolBulkBusy, setPoolBulkBusy] = useState(false);
  const [twoFAlias, setTwoFAlias] = useState<string | null>(null);
  const [proxyModalMode, setProxyModalMode] = useState<
    | { kind: 'for_account'; account: AccountItem }
    | { kind: 'for_proxy'; proxy: ProxyInfo }
    | null
  >(null);
  const [confirmDialog, setConfirmDialog] = useState<ConfirmDialogState | null>(null);
  const [confirmBusy, setConfirmBusy] = useState(false);

  const [toasts, setToasts] = useState<ToastItem[]>([]);
  const notifiedJobsRef = useRef<Set<string>>(new Set());
  const eventsAliasFilterRef = useRef<string>(eventsAliasFilter);
  eventsAliasFilterRef.current = eventsAliasFilter;

  const notify = useCallback(
    (tone: ToastTone, title: string, description?: string) => {
      const id = `${Date.now()}-${Math.random().toString(36).slice(2, 7)}`;
      setToasts((prev) => [...prev.slice(-4), { id, tone, title, description }]);
      window.setTimeout(() => {
        setToasts((prev) => prev.filter((t) => t.id !== id));
      }, tone === 'error' || tone === 'warning' ? 6000 : 3800);
    },
    []
  );

  const dismissToast = useCallback((id: string) => {
    setToasts((prev) => prev.filter((t) => t.id !== id));
  }, []);

  const loadOverview = useCallback(async (refreshBalance = false) => {
    const data = await api.getOverview(refreshBalance);
    setOverview(data);
    return data;
  }, []);

  const loadProxies = useCallback(async () => {
    const res = await api.listProxies(false);
    setProxies(res.proxies);
  }, []);

  const loadJobs = useCallback(async () => {
    const res = await api.listJobs(50);
    setJobs(res.jobs);
  }, []);

  const loadBlacklist = useCallback(async () => {
    const res = await api.listBlacklist();
    setBlacklist(res.blacklist);
  }, []);

  const loadEvents = useCallback(async (alias?: string) => {
    const res = await api.listEvents(100, alias || undefined);
    setEvents(res.events);
  }, []);

  const refreshAll = useCallback(
    async (silent = false) => {
      if (!silent) setRefreshing(true);
      try {
        await Promise.all([
          loadOverview(false),
          loadProxies(),
          loadJobs(),
          loadBlacklist(),
          loadEvents(eventsAliasFilterRef.current),
        ]);
      } catch (err) {
        if (!silent) {
          notify(
            'error',
            'Нет связи с локальным API',
            err instanceof Error ? err.message : undefined
          );
        }
      } finally {
        setLoading(false);
        if (!silent) setRefreshing(false);
      }
    },
    [loadOverview, loadProxies, loadJobs, loadBlacklist, loadEvents, notify]
  );

  // Initial load + trigger fresh quota check if stale
  useEffect(() => {
    void refreshAll(false);
    void api.refreshQuotasNow(20, false).catch(() => {});
  }, [refreshAll]);

  const handleCheckUpdates = useCallback(
    async (force: boolean) => {
      setCheckingUpdates(true);
      try {
        const res = await api.checkUpdates(force);
        setUpdateInfo(res);
        if (force) {
          if (!res.ok) {
            notify('warning', 'Не удалось проверить обновления', res.error || undefined);
          } else if (res.update_available && res.latest_version) {
            notify(
              'info',
              `Доступна новая версия v${res.latest_version}`,
              'Нажмите «Установить» в разделе Обновления'
            );
          } else {
            notify('success', `Установлена актуальная версия v${res.current_version}`);
          }
        }
      } catch (err) {
        if (force) {
          notify(
            'error',
            'Ошибка проверки обновлений',
            err instanceof Error ? err.message : undefined
          );
        }
      } finally {
        setCheckingUpdates(false);
      }
    },
    [notify]
  );

  // Silent background update check after initial load
  useEffect(() => {
    const t = window.setTimeout(() => {
      void handleCheckUpdates(false);
    }, 1500);
    return () => window.clearTimeout(t);
  }, [handleCheckUpdates]);

  // Reload events when alias filter changes
  useEffect(() => {
    void loadEvents(eventsAliasFilter).catch(() => {});
  }, [eventsAliasFilter, loadEvents]);

  // Fallback polling every 30s + immediate refresh & live quota trigger on window focus/wake
  useEffect(() => {
    const id = window.setInterval(() => {
      void loadOverview(false).catch(() => {});
      void loadJobs().catch(() => {});
      if (section === 'proxies') void loadProxies().catch(() => {});
    }, 30000);
    const onVisible = () => {
      if (!document.hidden) {
        void loadOverview(false).catch(() => {});
        void api.refreshQuotasNow(20, false).catch(() => {});
      }
    };
    const onAppActivated = () => {
      void loadOverview(false).catch(() => {});
      void api.refreshQuotasNow(15, false).catch(() => {});
    };
    document.addEventListener('visibilitychange', onVisible);
    window.addEventListener('focus', onVisible);
    window.addEventListener('pageshow', onVisible);
    window.addEventListener('codex-app-activated', onAppActivated);
    return () => {
      window.clearInterval(id);
      document.removeEventListener('visibilitychange', onVisible);
      window.removeEventListener('focus', onVisible);
      window.removeEventListener('pageshow', onVisible);
      window.removeEventListener('codex-app-activated', onAppActivated);
    };
  }, [loadOverview, loadJobs, loadProxies, section]);

  // SSE /api/stream with auto-reconnect & stale-connection watchdog (survives macOS sleep/wake)
  useEffect(() => {
    let es: EventSource | null = null;
    let reconnectTimer: number | null = null;
    let closed = false;
    let attempt = 0;
    let lastActivityAt = Date.now();

    const connect = () => {
      if (closed) return;
      if (reconnectTimer !== null) {
        window.clearTimeout(reconnectTimer);
        reconnectTimer = null;
      }
      es?.close();
      es = new EventSource('/api/stream');
      lastActivityAt = Date.now();

      es.onopen = () => {
        attempt = 0;
        lastActivityAt = Date.now();
        setSseConnected(true);
      };

      es.onmessage = (evt) => {
        lastActivityAt = Date.now();
        if (!evt.data) return;
        let msg: StreamEvent;
        try {
          msg = JSON.parse(evt.data) as StreamEvent;
        } catch {
          return;
        }

        if (msg.type === 'connected' || msg.type === 'ping') {
          setSseConnected(true);
          return;
        }

        if (msg.type === 'overview_changed') {
          void loadOverview(false).catch(() => {});
          void loadProxies().catch(() => {});
          void loadBlacklist().catch(() => {});
          void loadEvents(eventsAliasFilterRef.current).catch(() => {});
          return;
        }

        if (msg.type === 'job_update' && msg.data && typeof msg.data === 'object') {
          const updated = msg.data as JobRecord;
          setJobs((prev) => {
            const idx = prev.findIndex((j) => j.id === updated.id);
            if (idx === -1) return [updated, ...prev].slice(0, 50);
            const copy = [...prev];
            copy[idx] = updated;
            return copy;
          });

          // Update overview active_jobs optimistically & notify on terminal states
          if (
            (updated.status === 'ok' ||
              updated.status === 'error' ||
              updated.status === 'needs_human' ||
              updated.status === 'needs_agent') &&
            !notifiedJobsRef.current.has(updated.id)
          ) {
            notifiedJobsRef.current.add(updated.id);
            void loadOverview(false).catch(() => {});
            void loadProxies().catch(() => {});

            if (updated.status === 'needs_human') {
              notify(
                'warning',
                `Требуется действие в браузере (${updated.target})`,
                updated.message
              );
            } else if (updated.status === 'error') {
              notify('error', `Задача ${updated.kind} (${updated.target})`, updated.message);
            } else if (updated.status === 'ok') {
              notify('success', `Готово: ${updated.kind} (${updated.target})`, updated.message);
            }
          }
        }
      };

      es.onerror = () => {
        setSseConnected(false);
        es?.close();
        es = null;
        if (closed) return;
        attempt += 1;
        const delay = Math.min(10000, 1500 * Math.pow(1.5, Math.min(attempt, 5)));
        reconnectTimer = window.setTimeout(connect, delay);
      };
    };

    connect();
    const watchdog = window.setInterval(() => {
      if (closed) return;
      const stale = Date.now() - lastActivityAt > 45000;
      const dead = !es || es.readyState === EventSource.CLOSED;
      if (stale || dead) {
        setSseConnected(false);
        connect();
        void loadOverview(false).catch(() => {});
      }
    }, 15000);
    const onAppActivated = () => {
      if (closed) return;
      if (!es || es.readyState !== EventSource.OPEN || Date.now() - lastActivityAt > 25000) {
        connect();
      }
    };
    window.addEventListener('codex-app-activated', onAppActivated);
    return () => {
      closed = true;
      window.clearInterval(watchdog);
      window.removeEventListener('codex-app-activated', onAppActivated);
      if (reconnectTimer !== null) window.clearTimeout(reconnectTimer);
      es?.close();
    };
  }, [loadOverview, loadProxies, loadBlacklist, loadEvents, notify]);

  const handleRefreshBalance = async () => {
    setRefreshingBalance(true);
    try {
      await loadOverview(true);
      notify('info', 'Баланс Hero-SMS обновлён');
    } catch (err) {
      notify(
        'error',
        'Не удалось обновить баланс',
        err instanceof Error ? err.message : undefined
      );
    } finally {
      setRefreshingBalance(false);
    }
  };

  const handleSwitch = async (acc: AccountItem, force = false) => {
    setSwitchingAlias(acc.alias);
    try {
      const res = await api.switchAccount(acc.alias, { force });
      if (res.status === 'needs_confirm') {
        const cleanMsg = (res.message || '')
          .replace(/\s*\(--force\)/g, '')
          .replace(/Подтвердите переключение\s*или выберите другой аккаунт\.?/i, 'Переключить всё равно или выбрать другой аккаунт?')
          .trim();
        setConfirmDialog({
          kind: 'switch_force',
          alias: acc.alias,
          email: acc.email,
          title: 'Подтвердите переключение',
          description:
            cleanMsg ||
            res.warning_reason ||
            'Аккаунт имеет предупреждение (отлёга / проблемы прокси). Переключить всё равно?',
          confirmLabel: 'Переключить всё равно',
          tone: 'warning',
        });
        return;
      }
      if (!res.ok) {
        notify('error', `Не удалось переключить на ${acc.alias}`, res.message);
        return;
      }
      notify('success', `Активен аккаунт ${acc.alias}`, res.message);
      await loadOverview(false);
    } catch (err) {
      notify(
        'error',
        `Ошибка переключения на ${acc.alias}`,
        err instanceof Error ? err.message : undefined
      );
    } finally {
      setSwitchingAlias(null);
    }
  };

  const handleLaunchCodex = async (acc: AccountItem, force = false) => {
    setLaunchingAlias(acc.alias);
    try {
      const res = await api.launchCodex(acc.alias, { force, restart: true });
      if (res.status === 'needs_confirm') {
        const confirmed = window.confirm(
          `${res.message}\n\nПереключить и запустить Codex всё равно?`
        );
        if (confirmed) {
          setLaunchingAlias(null);
          await handleLaunchCodex(acc, true);
        }
        return;
      }
      if (!res.ok) {
        notify('warning', `Не удалось открыть Codex (${acc.alias})`, res.message);
        return;
      }
      notify('success', `Codex открыт (${acc.alias})`, res.message);
      await loadOverview(false);
    } catch (err) {
      notify(
        'error',
        `Ошибка запуска Codex (${acc.alias})`,
        err instanceof Error ? err.message : undefined
      );
    } finally {
      setLaunchingAlias(null);
    }
  };

  const handleRunAction = async (
    alias: string,
    action: string,
    payload: Record<string, unknown> = {}
  ) => {
    try {
      const res = await api.runAccountAction(alias, action, payload);
      if (res.job) {
        const job = res.job;
        setJobs((prev) => [job, ...prev.filter((j) => j.id !== job.id)].slice(0, 50));
        notify('info', `Запущено: ${action} (${alias})`, job.message);
      } else {
        notify('success', `Выполнено: ${action} (${alias})`);
        await loadOverview(false);
      }
    } catch (err) {
      if (err instanceof ApiError && err.status === 503) {
        notify('warning', 'AliasMode не запущен', err.detail);
        return;
      }
      notify(
        'error',
        `Ошибка: ${action} (${alias})`,
        err instanceof Error ? err.message : undefined
      );
    }
  };

  const handleCheckAllQuotas = async () => {
    try {
      const res = await api.checkAllQuotas({ include_cooldown: false });
      const job = res.job;
      setJobs((prev) => [job, ...prev.filter((j) => j.id !== job.id)].slice(0, 50));
      notify('info', 'Обновление всех лимитов запущено', job.message);
    } catch (err) {
      notify(
        'error',
        'Не удалось запустить обновление лимитов',
        err instanceof Error ? err.message : undefined
      );
    }
  };

  const handleWarmupAllAccounts = async () => {
    try {
      const res = await api.warmupAllAccounts({ only_idle: true, include_cooldown: false });
      const job = res.job;
      setJobs((prev) => [job, ...prev.filter((j) => j.id !== job.id)].slice(0, 50));
      notify('info', 'Запуск 5h окна для всех аккаунтов', job.message);
    } catch (err) {
      notify(
        'error',
        'Не удалось запустить 5h окно',
        err instanceof Error ? err.message : undefined
      );
    }
  };

  const handleProbeJailAllAccounts = async () => {
    try {
      const res = await api.probeJailAllAccounts({ include_cooldown: false });
      const job = res.job;
      setJobs((prev) => [job, ...prev.filter((j) => j.id !== job.id)].slice(0, 50));
      notify('info', 'Проверка всех аккаунтов на Jail запущена', job.message);
    } catch (err) {
      notify(
        'error',
        'Не удалось запустить проверку на Jail',
        err instanceof Error ? err.message : undefined
      );
    }
  };

  const handleRecoverExpiredAccounts = async () => {
    try {
      const res = await api.recoverExpiredAccounts({ include_session_expired: true });
      const job = res.job;
      setJobs((prev) => [job, ...prev.filter((j) => j.id !== job.id)].slice(0, 50));
      notify('info', 'Восстановление аккаунтов запущено', job.message);
    } catch (err) {
      notify(
        'error',
        'Не удалось запустить восстановление',
        err instanceof Error ? err.message : undefined
      );
    }
  };

  const handleToggleAutoCheck = async () => {
    const currentEnabled = Boolean(overview?.settings?.auto_check_enabled);
    const currentInterval = overview?.settings?.auto_check_interval_min ?? 3;
    const nextEnabled = !currentEnabled;
    const nextInterval = nextEnabled && currentInterval >= 30 ? 3 : currentInterval;
    try {
      await api.patchSettings({
        auto_check_enabled: nextEnabled,
        auto_check_interval_min: nextInterval,
      });
      await loadOverview(false);
      notify(
        'info',
        nextEnabled
          ? `Автообновление лимитов включено (каждые ${nextInterval} мин)`
          : 'Автообновление лимитов выключено'
      );
    } catch (err) {
      notify(
        'error',
        'Не удалось изменить настройку автообновления',
        err instanceof Error ? err.message : undefined
      );
    }
  };

  const handleToggleAutoSwapProxy = async () => {
    const currentEnabled = overview?.settings?.auto_swap_proxy_on_check_error !== false;
    const nextEnabled = !currentEnabled;
    try {
      await api.patchSettings({
        auto_swap_proxy_on_check_error: nextEnabled,
      });
      await loadOverview(false);
      notify(
        'info',
        nextEnabled
          ? 'Авто-подбор прокси при сбое чека включён'
          : 'Авто-подбор прокси при сбое чека выключен'
      );
    } catch (err) {
      notify(
        'error',
        'Не удалось изменить настройку авто-прокси',
        err instanceof Error ? err.message : undefined
      );
    }
  };

  const handleConfirmSubmit = async (opts: { blacklist?: boolean; reason?: string }) => {
    if (!confirmDialog) return;
    setConfirmBusy(true);
    try {
      if (confirmDialog.kind === 'switch_force') {
        const res = await api.switchAccount(confirmDialog.alias, { force: true });
        if (res.ok) {
          notify('success', `Активен аккаунт ${confirmDialog.alias}`, res.message);
        } else {
          notify('error', 'Не удалось переключить', res.message);
        }
        await loadOverview(false);
      } else if (confirmDialog.kind === 'delete_account') {
        await api.deleteAccount(confirmDialog.alias, {
          blacklist: Boolean(opts.blacklist),
          reason: opts.reason,
        });
        notify(
          'success',
          `Аккаунт ${confirmDialog.alias} удалён`,
          opts.blacklist ? 'Email добавлен в чёрный список' : undefined
        );
        await refreshAll(true);
      }
      setConfirmDialog(null);
    } catch (err) {
      notify(
        'error',
        'Операция не выполнена',
        err instanceof Error ? err.message : undefined
      );
    } finally {
      setConfirmBusy(false);
    }
  };

  const activeJobsCount = useMemo(
    () => jobs.filter((j) => j.status === 'queued' || j.status === 'running').length,
    [jobs]
  );

  const needsHumanCount = useMemo(
    () => jobs.filter((j) => j.status === 'needs_human').length,
    [jobs]
  );

  const activeScanJob = useMemo(
    () =>
      jobs.find(
        (j) => j.kind === 'proxy-scan' && (j.status === 'queued' || j.status === 'running')
      ) ?? null,
    [jobs]
  );

  const activeUpdateJob = useMemo(
    () => jobs.find((j) => j.kind === 'app_update') ?? null,
    [jobs]
  );

  const bulkQuotaRunning = useMemo(
    () =>
      jobs.some(
        (j) =>
          j.kind === 'check-all-quotas' && (j.status === 'queued' || j.status === 'running')
      ),
    [jobs]
  );

  const bulkWarmupRunning = useMemo(
    () =>
      jobs.some(
        (j) => j.kind === 'warmup-all' && (j.status === 'queued' || j.status === 'running')
      ),
    [jobs]
  );

  const bulkJailRunning = useMemo(
    () =>
      jobs.some(
        (j) => j.kind === 'probe-jail-all' && (j.status === 'queued' || j.status === 'running')
      ),
    [jobs]
  );

  const bulkRecoverRunning = useMemo(
    () =>
      jobs.some(
        (j) => j.kind === 'recover-expired' && (j.status === 'queued' || j.status === 'running')
      ),
    [jobs]
  );

  const handleToggleAutoSwitch = useCallback(
    async (acc: AccountItem) => {
      const next = acc.auto_switch_enabled === false;
      setOverview((prev) => {
        if (!prev) return prev;
        return {
          ...prev,
          accounts: prev.accounts.map((a) =>
            a.alias === acc.alias ? { ...a, auto_switch_enabled: next } : a
          ),
        };
      });
      try {
        const res = await api.updateAccount(acc.alias, { auto_switch_enabled: next });
        setOverview((prev) => {
          if (!prev) return prev;
          return {
            ...prev,
            accounts: prev.accounts.map((a) => (a.alias === acc.alias ? res.account : a)),
            gateway: res.gateway !== undefined ? res.gateway : prev.gateway,
          };
        });
      } catch (err) {
        setOverview((prev) => {
          if (!prev) return prev;
          return {
            ...prev,
            accounts: prev.accounts.map((a) =>
              a.alias === acc.alias ? { ...a, auto_switch_enabled: !next } : a
            ),
          };
        });
        notify(
          'error',
          'Не удалось обновить пул автопереключения',
          err instanceof Error ? err.message : undefined
        );
      }
    },
    [notify]
  );

  const handleSetAutoSwitchPool = useCallback(
    async (enabled: boolean) => {
      setPoolBulkBusy(true);
      try {
        const res = await api.setAutoSwitchPool({ enabled });
        setOverview((prev) => {
          if (!prev) return prev;
          return {
            ...prev,
            accounts: prev.accounts.map((a) =>
              enabled && (a.post_jail || a.status === 'jailed_403' || a.status === 'deactivated')
                ? a
                : { ...a, auto_switch_enabled: enabled }
            ),
            gateway: res.gateway !== undefined ? res.gateway : prev.gateway,
          };
        });
        notify(
          'info',
          enabled
            ? 'Здоровые аккаунты добавлены в авто-пул'
            : 'Все аккаунты сняты с авто-пула',
          enabled ? 'Аккаунты в Jail, удалённые и с меткой «После джейла» пропущены' : undefined
        );
      } catch (err) {
        notify(
          'error',
          'Ошибка массового обновления пула',
          err instanceof Error ? err.message : undefined
        );
      } finally {
        setPoolBulkBusy(false);
      }
    },
    [notify]
  );

  const showSearch = section === 'accounts' || section === 'proxies';

  return (
    <div className="h-full w-full flex bg-[#0b0c0f] text-[#e6e8ec] overflow-hidden">
      <Sidebar
        activeSection={section}
        onSelectSection={(next) => {
          setSection(next);
          setSearchQuery('');
        }}
        overview={
          overview
            ? { ...overview, active_jobs: activeJobsCount }
            : null
        }
        updateInfo={updateInfo}
        sseConnected={sseConnected}
        launchingAlias={launchingAlias}
        onLaunchActiveCodex={() => {
          const active = overview?.accounts.find((a) => a.is_active);
          if (active) void handleLaunchCodex(active, false);
        }}
        onOpenAddModal={() => setAddModalOpen(true)}
        onNotify={notify}
      />

      {/* Main Content Area */}
      <div className="flex-1 min-w-0 h-full flex flex-col bg-[#0e1015]">
        {/* Compact Top Header */}
        <header className="h-[52px] shrink-0 px-5 border-b border-white/[0.07] bg-[#0b0c0f]/80 backdrop-blur-md flex items-center justify-between gap-4">
          <div className="flex items-center gap-3 min-w-0">
            <h1 className="text-[15px] font-semibold tracking-[-0.02em] text-[#f0f2f6] truncate">
              {SECTION_TITLES[section]}
            </h1>
          </div>

          <div className="flex items-center gap-2">
            {showSearch && (
              <div className="relative w-[220px] sm:w-[250px]">
                <Search className="w-3.5 h-3.5 text-[#626b7a] absolute left-2.5 top-1/2 -translate-y-1/2 pointer-events-none" />
                <input
                  type="text"
                  value={searchQuery}
                  onChange={(e) => setSearchQuery(e.target.value)}
                  placeholder={
                    section === 'accounts'
                      ? 'Поиск: alias, email, цена, заметка...'
                      : 'Поиск по IP, хосту, стране...'
                  }
                  className="w-full h-8 pl-8 pr-7 rounded-lg bg-[#111318] border border-white/[0.08] text-[12px] text-[#e6e8ec] placeholder:text-[#5c6574] focus:border-[#6e8eb2]/50"
                />
                {searchQuery && (
                  <button
                    type="button"
                    onClick={() => setSearchQuery('')}
                    className="absolute right-2 top-1/2 -translate-y-1/2 text-[#626b7a] hover:text-[#e6e8ec]"
                    aria-label="Очистить поиск"
                  >
                    <X className="w-3 h-3" />
                  </button>
                )}
              </div>
            )}

            {/* Live Jobs Status Button */}
            <button
              type="button"
              onClick={() => {
                setSection('operations');
                setOpsTab('jobs');
              }}
              className={`h-8 px-2.5 rounded-lg border text-[12px] font-medium flex items-center gap-1.5 transition-colors ${
                needsHumanCount > 0
                  ? 'bg-[#e5a03b]/15 border-[#e5a03b]/40 text-[#f4c06c]'
                  : activeJobsCount > 0
                    ? 'bg-[#1a2230] border-[#6e8eb2]/40 text-[#c9def5]'
                    : 'bg-[#111318] hover:bg-[#171a21] border-white/[0.08] text-[#98a0ae] hover:text-[#e6e8ec]'
              }`}
              title="Открыть ленту фоновых задач"
            >
              {activeJobsCount > 0 ? (
                <Loader2 className="w-3.5 h-3.5 animate-spin text-[#8aa8c9]" />
              ) : needsHumanCount > 0 ? (
                <AlertTriangle className="w-3.5 h-3.5 text-[#e5a03b]" />
              ) : (
                <Activity className="w-3.5 h-3.5" />
              )}
              <span className="font-mono-num">
                {activeJobsCount > 0
                  ? `Задачи: ${activeJobsCount}`
                  : needsHumanCount > 0
                    ? `Внимание: ${needsHumanCount}`
                    : 'Задачи'}
              </span>
            </button>

            <button
              type="button"
              disabled={refreshing}
              onClick={() => void refreshAll(false)}
              title="Обновить данные"
              className="h-8 w-8 rounded-lg bg-[#111318] hover:bg-[#171a21] border border-white/[0.08] flex items-center justify-center text-[#98a0ae] hover:text-[#e6e8ec] transition-colors"
            >
              <RefreshCw className={`w-3.5 h-3.5 ${refreshing ? 'animate-spin' : ''}`} />
            </button>
          </div>
        </header>

        {/* Scrollable Workspace */}
        <main className="flex-1 overflow-y-auto px-5 py-4">
          {loading && !overview ? (
            <div className="h-full flex flex-col items-center justify-center gap-2.5 text-[#7c8594]">
              <Loader2 className="w-5 h-5 animate-spin text-[#8aa8c9]" />
              <span className="text-[12.5px]">Подключение к локальному серверу CodexManager...</span>
            </div>
          ) : (
            <>
              {section === 'accounts' && (
                <AccountsView
                  overview={overview}
                  searchQuery={searchQuery}
                  filter={accountFilter}
                  onFilterChange={setAccountFilter}
                  switchingAlias={switchingAlias}
                  launchingAlias={launchingAlias}
                  refreshingBalance={refreshingBalance}
                  onRefreshBalance={() => void handleRefreshBalance()}
                  bulkQuotaRunning={bulkQuotaRunning}
                  bulkWarmupRunning={bulkWarmupRunning}
                  bulkJailRunning={bulkJailRunning}
                  bulkRecoverRunning={bulkRecoverRunning}
                  onCheckAllQuotas={() => void handleCheckAllQuotas()}
                  onWarmupAllAccounts={() => void handleWarmupAllAccounts()}
                  onProbeJailAllAccounts={() => void handleProbeJailAllAccounts()}
                  onRecoverExpiredAccounts={() => void handleRecoverExpiredAccounts()}
                  onToggleAutoCheck={() => void handleToggleAutoCheck()}
                  onToggleAutoSwapProxy={() => void handleToggleAutoSwapProxy()}
                  onSwitch={(acc) => void handleSwitch(acc, false)}
                  onLaunchCodex={(acc) => void handleLaunchCodex(acc, false)}
                  onRunAction={(alias, action, payload) =>
                    void handleRunAction(alias, action, payload)
                  }
                  onOpen2FA={(alias) => setTwoFAlias(alias)}
                  onOpenProxyPicker={(acc) =>
                    setProxyModalMode({ kind: 'for_account', account: acc })
                  }
                  onEditMeta={(acc) => setEditMetaAccount(acc)}
                  onToggleAutoSwitch={(acc) => void handleToggleAutoSwitch(acc)}
                  onSetAutoSwitchPool={(enabled) => void handleSetAutoSwitchPool(enabled)}
                  poolBulkBusy={poolBulkBusy}
                  onRequestDelete={(acc, defaultBlacklist) =>
                    setConfirmDialog({
                      kind: 'delete_account',
                      alias: acc.alias,
                      email: acc.email,
                      title: defaultBlacklist
                        ? 'Удалить и добавить в ЧС?'
                        : 'Удалить аккаунт?',
                      description:
                        'Аккаунт будет удалён из базы, его прокси освободится, а локальные файлы аккаунта будут удалены. Если аккаунт активен, роутер немедленно перейдёт в fail-closed.',
                      confirmLabel: 'Удалить аккаунт',
                      tone: 'danger',
                      defaultBlacklist,
                    })
                  }
                  onOpenAddModal={() => setAddModalOpen(true)}
                  onNotify={notify}
                />
              )}

              {section === 'proxies' && (
                <ProxiesView
                  proxies={proxies}
                  searchQuery={searchQuery}
                  activeScanJob={activeScanJob}
                  onRefresh={() => void refreshAll(true)}
                  onAssignProxy={(proxy) => setProxyModalMode({ kind: 'for_proxy', proxy })}
                  onJobStarted={(job) =>
                    setJobs((prev) => [job, ...prev.filter((j) => j.id !== job.id)].slice(0, 50))
                  }
                  onNotify={notify}
                />
              )}

              {section === 'operations' && (
                <JobsAndBlacklistView
                  activeTab={opsTab}
                  onTabChange={setOpsTab}
                  jobs={jobs}
                  blacklist={blacklist}
                  events={events}
                  accounts={overview?.accounts ?? []}
                  eventsAliasFilter={eventsAliasFilter}
                  onEventsAliasFilterChange={setEventsAliasFilter}
                  onRefreshAll={() => void refreshAll(false)}
                  onNotify={notify}
                />
              )}

              {section === 'settings' && (
                <SettingsView
                  settings={overview?.settings ?? null}
                  router={overview?.router ?? null}
                  gateway={overview?.gateway ?? null}
                  herosms={overview?.herosms ?? null}
                  aliasmode={overview?.aliasmode ?? null}
                  updateInfo={updateInfo}
                  activeUpdateJob={activeUpdateJob}
                  checkingUpdates={checkingUpdates}
                  onCheckUpdates={(force) => void handleCheckUpdates(force)}
                  onUpdateJobStarted={(job) =>
                    setJobs((prev) => [job, ...prev.filter((j) => j.id !== job.id)].slice(0, 50))
                  }
                  refreshingBalance={refreshingBalance}
                  onRefreshBalance={() => void handleRefreshBalance()}
                  onSettingsUpdated={() => void refreshAll(true)}
                  onNotify={notify}
                />
              )}
            </>
          )}
        </main>
      </div>

      {/* Modals */}
      <AddAccountsModal
        open={addModalOpen}
        onClose={() => setAddModalOpen(false)}
        onSuccess={() => void refreshAll(true)}
        onNotify={notify}
      />

      <AccountMetaModal
        account={editMetaAccount}
        onClose={() => setEditMetaAccount(null)}
        onSaved={(updated) => {
          setOverview((prev) =>
            prev
              ? {
                  ...prev,
                  accounts: prev.accounts.map((a) => (a.alias === updated.alias ? updated : a)),
                }
              : prev
          );
          void refreshAll(true);
        }}
        onNotify={notify}
      />

      <TwoFAModal
        alias={twoFAlias}
        onClose={() => setTwoFAlias(null)}
        onNotify={notify}
      />

      <AssignProxyModal
        mode={proxyModalMode}
        accounts={overview?.accounts ?? []}
        proxies={proxies}
        onClose={() => setProxyModalMode(null)}
        onSuccess={() => void refreshAll(true)}
        onNotify={notify}
      />

      <ConfirmModal
        dialog={confirmDialog}
        busy={confirmBusy}
        onClose={() => setConfirmDialog(null)}
        onConfirm={(opts) => void handleConfirmSubmit(opts)}
      />

      <ToastContainer toasts={toasts} onDismiss={dismissToast} />
    </div>
  );
}
export default App;
