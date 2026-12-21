import { useEffect, useRef, useState } from 'react';
import {
  AlertTriangle,
  ArrowRightLeft,
  ArrowUpCircle,
  CheckCircle2,
  Download,
  ExternalLink,
  Globe,
  HardDriveDownload,
  Network,
  RefreshCw,
  Shield,
  Smartphone,
  Upload,
} from 'lucide-react';
import { api, countryToFlag, formatBytes, formatDateTimeShort } from '../api';
import type {
  AliasModeInfo,
  AppSettings,
  BackupImportResult,
  GatewayStatus,
  HeroSmsInfo,
  JobRecord,
  RouterStatus,
  SetupStatusResponse,
  UpdateCheckResponse,
} from '../types';

interface Props {
  settings: AppSettings | null;
  router: RouterStatus | null;
  gateway: GatewayStatus | null;
  herosms: HeroSmsInfo | null;
  aliasmode: AliasModeInfo | null;
  updateInfo: UpdateCheckResponse | null;
  activeUpdateJob: JobRecord | null;
  checkingUpdates: boolean;
  onCheckUpdates: (force: boolean) => void;
  onUpdateJobStarted: (job: JobRecord) => void;
  refreshingBalance: boolean;
  onRefreshBalance: () => void;
  onSettingsUpdated: () => void;
  onNotify: (tone: 'success' | 'info' | 'warning' | 'error', title: string, description?: string) => void;
}

export function SettingsView({
  settings,
  router,
  gateway,
  herosms,
  aliasmode,
  updateInfo,
  activeUpdateJob,
  checkingUpdates,
  onCheckUpdates,
  onUpdateJobStarted,
  refreshingBalance,
  onRefreshBalance,
  onSettingsUpdated,
  onNotify,
}: Props) {
  const [selectedPort, setSelectedPort] = useState<number>(settings?.router_port ?? 18088);
  const [intervalMin, setIntervalMin] = useState<number>(settings?.auto_check_interval_min ?? 3);
  const [gwPort, setGwPort] = useState<number>(settings?.gateway_port ?? 18089);
  const [gwNewPct, setGwNewPct] = useState<number>(settings?.gateway_new_chat_threshold_pct ?? 85);
  const [gwFailPct, setGwFailPct] = useState<number>(settings?.gateway_failover_threshold_pct ?? 98);
  const [jailStepsInput, setJailStepsInput] = useState<string>(
    (settings?.jail_cooldown_steps_hours ?? [12, 24, 48, 96]).join(', ')
  );
  const [gwBusy, setGwBusy] = useState<boolean>(false);
  const [savingKey, setSavingKey] = useState<string | null>(null);

  // Backup state
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const [backupIncludeEnv, setBackupIncludeEnv] = useState<boolean>(true);
  const [importMode, setImportMode] = useState<'merge' | 'replace'>('merge');
  const [resetProfiles, setResetProfiles] = useState<boolean>(true);
  const [importing, setImporting] = useState<boolean>(false);
  const [lastImport, setLastImport] = useState<BackupImportResult | null>(null);

  // Setup / updates state
  const [setupStatus, setSetupStatus] = useState<SetupStatusResponse | null>(null);
  const [applyingUpdate, setApplyingUpdate] = useState<boolean>(false);
  const [checkingAliasMode, setCheckingAliasMode] = useState<boolean>(false);

  useEffect(() => {
    if (settings) {
      setSelectedPort(settings.router_port);
      setIntervalMin(settings.auto_check_interval_min);
      if (settings.gateway_port != null) setGwPort(settings.gateway_port);
      if (settings.gateway_new_chat_threshold_pct != null) {
        setGwNewPct(settings.gateway_new_chat_threshold_pct);
      }
      if (settings.gateway_failover_threshold_pct != null) {
        setGwFailPct(settings.gateway_failover_threshold_pct);
      }
      if (settings.jail_cooldown_steps_hours && settings.jail_cooldown_steps_hours.length > 0) {
        setJailStepsInput(settings.jail_cooldown_steps_hours.join(', '));
      }
    }
  }, [settings]);

  const handleApplyGateway = async () => {
    setGwBusy(true);
    try {
      const res = await api.applyGatewayConfig();
      onNotify('success', 'Авто-диспетчер включён', res.message);
      onSettingsUpdated();
    } catch (err) {
      onNotify(
        'error',
        'Не удалось включить Авто-диспетчер',
        err instanceof Error ? err.message : undefined
      );
    } finally {
      setGwBusy(false);
    }
  };

  const handleRevertGateway = async () => {
    setGwBusy(true);
    try {
      const res = await api.revertGatewayConfig(true);
      onNotify('info', 'Авто-диспетчер отключён', res.message);
      onSettingsUpdated();
    } catch (err) {
      onNotify(
        'error',
        'Не удалось отключить Авто-диспетчер',
        err instanceof Error ? err.message : undefined
      );
    } finally {
      setGwBusy(false);
    }
  };

  const loadSetupStatus = async (refreshAliasMode = false) => {
    if (refreshAliasMode) setCheckingAliasMode(true);
    try {
      const res = await api.getSetupStatus(refreshAliasMode);
      setSetupStatus(res);
    } catch {
      // ignore initial status fetch errors
    } finally {
      if (refreshAliasMode) setCheckingAliasMode(false);
    }
  };

  useEffect(() => {
    void loadSetupStatus(false);
  }, []);

  const handleExportJson = () => {
    const url = api.getBackupExportUrl({
      include_env: backupIncludeEnv,
      include_sessions: true,
    });
    const a = document.createElement('a');
    a.href = url;
    a.download = `codex-mgr-backup-${new Date().toISOString().slice(0, 10)}.json`;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    onNotify(
      'info',
      'Экспорт JSON запущен',
      backupIncludeEnv
        ? 'Файл содержит аккаунты, прокси, сессии, настройки и .env — не публикуйте его в git'
        : 'Файл содержит аккаунты, прокси, сессии и настройки (без .env)'
    );
  };

  const handleImportFileChange = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    e.target.value = '';
    if (!file) return;

    if (importMode === 'replace') {
      const confirmed = window.confirm(
        'Режим Replace полностью заменит текущие аккаунты, прокси и сессии данными из файла. Продолжить?'
      );
      if (!confirmed) return;
    }

    setImporting(true);
    try {
      const rawText = await file.text();
      const parsed = JSON.parse(rawText);
      if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
        throw new Error('Файл не похож на JSON-бэкап CodexManager');
      }
      const res = await api.importBackup({
        payload: parsed as Record<string, unknown>,
        mode: importMode,
        reset_aliasmode_profiles: resetProfiles,
        include_env: backupIncludeEnv,
        include_sessions: true,
      });
      setLastImport(res);
      onNotify(
        'success',
        `Импорт завершён (${res.mode})`,
        `Прокси: ${res.proxies_imported}, новых акков: ${res.accounts_created}, обновлено: ${res.accounts_updated}, файлов сессий: ${res.files_restored}`
      );
      onSettingsUpdated();
    } catch (err) {
      onNotify(
        'error',
        'Ошибка импорта бэкапа',
        err instanceof Error ? err.message : 'Некорректный JSON-файл'
      );
    } finally {
      setImporting(false);
    }
  };

  const handleApplyAppUpdate = async () => {
    if (!updateInfo?.dmg_url) {
      onNotify('warning', 'Нет ссылки на CodexManager.dmg в релизе');
      return;
    }
    const ver = updateInfo.latest_version ?? 'latest';
    const confirmed = window.confirm(
      `Установить CodexManager v${ver} в /Applications и перезапустить приложение? Все аккаунты, прокси, токены и .env сохранятся.`
    );
    if (!confirmed) return;

    setApplyingUpdate(true);
    try {
      const res = await api.applyUpdate({ dmg_url: updateInfo.dmg_url, relaunch: true });
      onUpdateJobStarted(res.job);
      onNotify('info', `Обновление до v${ver} запущено`, 'Приложение автоматически перезапустится после установки');
    } catch (err) {
      onNotify(
        'error',
        'Не удалось запустить обновление',
        err instanceof Error ? err.message : undefined
      );
    } finally {
      setApplyingUpdate(false);
    }
  };

  const patchSetting = async (
    key: string,
    payload: Partial<AppSettings>,
    successTitle: string
  ) => {
    setSavingKey(key);
    try {
      await api.patchSettings(payload);
      onNotify('success', successTitle);
      onSettingsUpdated();
    } catch (err) {
      onNotify(
        'error',
        'Не удалось сохранить настройку',
        err instanceof Error ? err.message : undefined
      );
      if (settings) {
        setSelectedPort(settings.router_port);
        setIntervalMin(settings.auto_check_interval_min);
      }
    } finally {
      setSavingKey(null);
    }
  };

  const stats = router?.stats ?? {};
  const isLive = Boolean(router && router.running && !router.fail_closed && router.active_alias);
  const effectiveAliasMode = setupStatus?.aliasmode ?? aliasmode;
  const updateRunning = Boolean(
    applyingUpdate || (activeUpdateJob && (activeUpdateJob.status === 'queued' || activeUpdateJob.status === 'running'))
  );

  return (
    <div className="space-y-4">
      {/* Section -1: Updates (GitHub Releases) */}
      <section className="rounded-xl bg-[#111318] border border-white/[0.07] overflow-hidden">
        <div className="px-5 py-3.5 border-b border-white/[0.07] flex items-center justify-between gap-3 flex-wrap">
          <div className="flex items-center gap-2.5">
            <div className="w-7 h-7 rounded-lg bg-[#171a21] border border-white/[0.08] flex items-center justify-center">
              <ArrowUpCircle
                className={`w-3.5 h-3.5 ${
                  updateInfo?.update_available ? 'text-[#34d399]' : 'text-[#8aa8c9]'
                }`}
              />
            </div>
            <div>
              <div className="flex items-center gap-2 flex-wrap">
                <h3 className="text-[13.5px] font-semibold text-[#edf0f4]">
                  Обновления (GitHub)
                </h3>
                <span className="px-1.5 py-0.5 rounded text-[10.5px] font-mono-num bg-white/[0.05] text-[#c7ceda] border border-white/[0.08]">
                  v{updateInfo?.current_version ?? '2.2.0'}
                </span>
                {updateInfo?.update_available && updateInfo.latest_version ? (
                  <span className="px-1.5 py-0.5 rounded text-[10.5px] font-medium bg-[#22c58b]/15 text-[#34d399] border border-[#22c58b]/30">
                    Доступна v{updateInfo.latest_version}
                  </span>
                ) : updateInfo?.ok ? (
                  <span className="px-1.5 py-0.5 rounded text-[10.5px] font-medium bg-white/[0.04] text-[#8a93a2] border border-white/[0.08]">
                    Актуальная версия
                  </span>
                ) : null}
              </div>
              <p className="text-[11.5px] text-[#7c8594]">
                Обновление CodexManager.app в 1 клик с сохранением базы, проксей, токенов и .env
              </p>
            </div>
          </div>

          <div className="flex items-center gap-2 flex-wrap">
            <button
              type="button"
              disabled={checkingUpdates || updateRunning}
              onClick={() => onCheckUpdates(true)}
              className="h-8 px-3 rounded-lg bg-[#171a21] hover:bg-[#1f242e] border border-white/[0.09] text-[12px] text-[#d6dce6] flex items-center gap-1.5 disabled:opacity-40 transition-colors"
            >
              <RefreshCw className={`w-3.5 h-3.5 ${checkingUpdates ? 'animate-spin' : ''}`} />
              <span>Проверить</span>
            </button>

            {updateInfo?.can_self_update && updateInfo.dmg_url && (
              <button
                type="button"
                disabled={updateRunning}
                onClick={() => void handleApplyAppUpdate()}
                className={`h-8 px-3.5 rounded-lg text-[12px] font-medium flex items-center gap-1.5 disabled:opacity-45 transition-colors border ${
                  updateInfo.update_available
                    ? 'bg-[#22c58b]/18 hover:bg-[#22c58b]/28 border-[#22c58b]/40 text-[#34d399]'
                    : 'bg-[#171a21] hover:bg-[#1f242e] border-white/[0.1] text-[#c7ceda]'
                }`}
              >
                <Download className="w-3.5 h-3.5" />
                <span>
                  {updateRunning
                    ? 'Установка...'
                    : updateInfo.update_available
                      ? `Установить v${updateInfo.latest_version}`
                      : `Переустановить v${updateInfo.latest_version}`}
                </span>
              </button>
            )}
          </div>
        </div>

        {(activeUpdateJob || updateInfo?.update_available || updateInfo?.error) && (
          <div className="px-5 py-3.5 space-y-2.5 text-[12px]">
            {activeUpdateJob && (
              <div className="rounded-lg bg-[#0b0c0f] border border-white/[0.08] px-3.5 py-2.5 space-y-1.5">
                <div className="flex items-center justify-between gap-2">
                  <span className="text-[#dce0e8] font-medium">{activeUpdateJob.message}</span>
                  <span className="font-mono-num text-[11px] text-[#8a93a2]">
                    {activeUpdateJob.progress != null ? `${activeUpdateJob.progress}%` : activeUpdateJob.status}
                  </span>
                </div>
                {activeUpdateJob.progress != null && (
                  <div className="h-1.5 w-full rounded-full bg-white/[0.06] overflow-hidden">
                    <div
                      className="h-full bg-[#22c58b] transition-all duration-300"
                      style={{ width: `${Math.max(4, Math.min(100, activeUpdateJob.progress))}%` }}
                    />
                  </div>
                )}
              </div>
            )}

            {updateInfo?.error && (
              <div className="text-[11.5px] text-[#f0b454]">{updateInfo.error}</div>
            )}

            {updateInfo?.update_available && (
              <div className="rounded-lg bg-[#0b0c0f] border border-white/[0.07] px-3.5 py-2.5 space-y-1.5">
                <div className="flex items-center justify-between gap-2 text-[11.5px] text-[#8a93a2]">
                  <span>
                    Релиз <strong className="text-[#e6e8ec]">{updateInfo.tag_name || `v${updateInfo.latest_version}`}</strong>
                    {updateInfo.published_at ? ` · ${formatDateTimeShort(updateInfo.published_at)}` : ''}
                    {updateInfo.dmg_size ? ` · ${formatBytes(updateInfo.dmg_size)}` : ''}
                  </span>
                  <a
                    href={updateInfo.release_url}
                    target="_blank"
                    rel="noreferrer"
                    className="inline-flex items-center gap-1 text-[#8aa8c9] hover:text-[#b5d0ee]"
                  >
                    <span>GitHub</span>
                    <ExternalLink className="w-3 h-3" />
                  </a>
                </div>
                {updateInfo.release_notes && (
                  <pre className="whitespace-pre-wrap font-sans text-[11.5px] text-[#c7ceda] leading-relaxed max-h-32 overflow-y-auto">
                    {updateInfo.release_notes}
                  </pre>
                )}
              </div>
            )}
          </div>
        )}
      </section>

      {/* Section 0A: Seamless Auto-Switch L7 Gateway */}
      <section className="rounded-xl bg-[#111318] border border-white/[0.07] overflow-hidden">
        <div className="px-5 py-3.5 border-b border-white/[0.07] flex items-center justify-between gap-3 flex-wrap">
          <div className="flex items-center gap-2.5">
            <div className="w-7 h-7 rounded-lg bg-[#171a21] border border-white/[0.08] flex items-center justify-center">
              <ArrowRightLeft
                className={`w-3.5 h-3.5 ${
                  gateway?.running ? 'text-[#34d399]' : 'text-[#8aa8c9]'
                }`}
              />
            </div>
            <div>
              <div className="flex items-center gap-2 flex-wrap">
                <h3 className="text-[13.5px] font-semibold text-[#edf0f4]">
                  Авто-диспетчер Codex (L7 Gateway)
                </h3>
                <span
                  className={`inline-flex items-center gap-1.5 px-2 py-0.5 rounded-full text-[10.5px] font-medium border ${
                    gateway?.running && gateway?.codex_config?.applied
                      ? 'bg-[#22c58b]/12 text-[#34d399] border-[#22c58b]/30'
                      : gateway?.running
                        ? 'bg-[#e5a03b]/12 text-[#f0b454] border-[#e5a03b]/30'
                        : 'bg-white/[0.05] text-[#8a93a2] border-white/[0.08]'
                  }`}
                >
                  <span
                    className={`w-1.5 h-1.5 rounded-full ${
                      gateway?.running && gateway?.codex_config?.applied
                        ? 'bg-[#22c58b] animate-pulse'
                        : gateway?.running
                          ? 'bg-[#e5a03b]'
                          : 'bg-[#626b7a]'
                    }`}
                  />
                  {gateway?.running && gateway?.codex_config?.applied
                    ? `Активен · :${gateway.bound_port ?? gateway.port}`
                    : gateway?.running
                      ? `Запущен :${gateway.bound_port ?? gateway.port} (не в config.toml)`
                      : 'Выключен'}
                </span>
              </div>
              <p className="text-[11.5px] text-[#7c8594]">
                Бесшовное переключение аккаунтов при 429/лимитах без перезапуска Codex · строгие прокси 1:1:1 + авто-чистка encrypted_content и installation_id
              </p>
            </div>
          </div>

          <div className="flex items-center gap-2">
            {gateway?.codex_config?.applied ? (
              <button
                type="button"
                disabled={gwBusy}
                onClick={() => void handleRevertGateway()}
                className="h-8 px-3.5 rounded-lg bg-[#e55b5b]/14 hover:bg-[#e55b5b]/22 border border-[#e55b5b]/35 text-[12px] font-medium text-[#f07575] flex items-center gap-1.5 disabled:opacity-40 transition-colors"
              >
                <span>{gwBusy ? 'Отключаю...' : 'Отключить и вернуть config.toml'}</span>
              </button>
            ) : (
              <button
                type="button"
                disabled={gwBusy}
                onClick={() => void handleApplyGateway()}
                className="h-8 px-3.5 rounded-lg bg-[#22c58b]/15 hover:bg-[#22c58b]/25 border border-[#22c58b]/35 text-[12px] font-medium text-[#34d399] flex items-center gap-1.5 disabled:opacity-40 transition-colors"
              >
                <ArrowRightLeft className="w-3.5 h-3.5" />
                <span>
                  {gwBusy
                    ? 'Подключаю...'
                    : gateway?.running
                      ? 'Подключить к config.toml'
                      : 'Включить и подключить к Codex'}
                </span>
              </button>
            )}
          </div>
        </div>

        <div className="p-5 space-y-4">
          <div className="grid grid-cols-2 sm:grid-cols-4 gap-2.5">
            <div className="rounded-lg bg-[#0b0c0f] border border-white/[0.06] px-3 py-2">
              <div className="text-[10px] uppercase tracking-[0.06em] text-[#7c8594]">
                Готовых в пуле
              </div>
              <div className="mt-1 text-[14px] font-mono-num font-semibold text-[#edf0f4] flex items-baseline gap-1.5">
                <span>{gateway?.healthy_candidates ?? 0}</span>
                {gateway?.pool_selected_count != null && gateway?.pool_total_count != null && (
                  <span
                    className="text-[10.5px] font-normal text-[#7c8594]"
                    title="Аккаунты, отмеченные квадратной галочкой на вкладке «Аккаунты»"
                  >
                    (отмечено {gateway.pool_selected_count}/{gateway.pool_total_count})
                  </span>
                )}
              </div>
            </div>
            <div className="rounded-lg bg-[#0b0c0f] border border-white/[0.06] px-3 py-2">
              <div className="text-[10px] uppercase tracking-[0.06em] text-[#7c8594]">
                Привязано чатов
              </div>
              <div className="mt-1 text-[14px] font-mono-num font-semibold text-[#edf0f4]">
                {gateway?.sticky_sessions?.length ?? 0}
              </div>
            </div>
            <div className="rounded-lg bg-[#0b0c0f] border border-white/[0.06] px-3 py-2">
              <div className="text-[10px] uppercase tracking-[0.06em] text-[#7c8594]">
                Автопереключений
              </div>
              <div className="mt-1 text-[14px] font-mono-num font-semibold text-[#34d399]">
                {gateway?.stats?.failovers ?? 0}
              </div>
            </div>
            <div className="rounded-lg bg-[#0b0c0f] border border-white/[0.06] px-3 py-2">
              <div className="text-[10px] uppercase tracking-[0.06em] text-[#7c8594]">
                Запросов / Блок 403
              </div>
              <div className="mt-1 text-[14px] font-mono-num font-semibold text-[#edf0f4]">
                {gateway?.stats?.responses_requests ?? 0}{' '}
                <span className="text-[11px] text-[#7c8594]">
                  / {gateway?.stats?.circuit_breaks ?? 0}
                </span>
              </div>
            </div>
          </div>

          {gateway?.cache_stats && (
            <div className="rounded-lg bg-[#0b0c0f] border border-white/[0.06] px-3.5 py-2.5 flex items-center justify-between gap-3 flex-wrap">
              <div className="flex items-center gap-3 flex-wrap">
                <span className="text-[10.5px] uppercase tracking-[0.06em] text-[#7c8594]">
                  Prompt Cache
                </span>
                <span
                  className={`text-[13px] font-mono-num font-semibold ${
                    gateway.cache_stats.cache_hit_pct == null
                      ? 'text-[#7c8594]'
                      : gateway.cache_stats.cache_hit_pct >= 70
                        ? 'text-[#34d399]'
                        : gateway.cache_stats.cache_hit_pct >= 40
                          ? 'text-[#f4b740]'
                          : 'text-[#f87171]'
                  }`}
                >
                  {gateway.cache_stats.cache_hit_pct != null
                    ? `${gateway.cache_stats.cache_hit_pct.toFixed(1)}% hit`
                    : 'нет данных'}
                </span>
                {gateway.cache_stats.input_tokens > 0 && (
                  <span className="text-[11px] font-mono-num text-[#8e97a8]">
                    cached {(gateway.cache_stats.cached_input_tokens / 1000).toFixed(1)}k / in{' '}
                    {(gateway.cache_stats.input_tokens / 1000).toFixed(1)}k · out{' '}
                    {(gateway.cache_stats.output_tokens / 1000).toFixed(1)}k
                  </span>
                )}
              </div>
              <div className="text-[11px] font-mono-num text-[#8e97a8]">
                WS native:{' '}
                <span className="text-[#dce0e8]">{gateway.cache_stats.ws_native_turns}</span>
                {gateway.cache_stats.ws_fallback_turns > 0 && (
                  <span>
                    {' '}
                    · HTTP fallback:{' '}
                    <span className="text-[#f4b740]">{gateway.cache_stats.ws_fallback_turns}</span>
                  </span>
                )}
              </div>
            </div>
          )}

          <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
            <div className="rounded-lg bg-[#0b0c0f]/70 border border-white/[0.06] p-3">
              <div className="text-[11.5px] font-medium text-[#dce0e8]">Порт Диспетчера</div>
              <div className="text-[10.5px] text-[#7c8594] mt-0.5">
                Локальный адрес `127.0.0.1`
              </div>
              <div className="mt-2 flex items-center gap-2">
                <input
                  type="number"
                  min={1024}
                  max={65535}
                  value={gwPort}
                  onChange={(e) => setGwPort(Number(e.target.value))}
                  className="w-24 h-7 px-2 rounded bg-[#14171f] border border-white/[0.1] text-[12px] font-mono-num text-[#edf0f4]"
                />
                <button
                  type="button"
                  disabled={savingKey === 'gateway_port' || gwPort === settings?.gateway_port}
                  onClick={() =>
                    void patchSetting(
                      'gateway_port',
                      { gateway_port: gwPort },
                      `Порт Диспетчера: ${gwPort}`
                    )
                  }
                  className="h-7 px-2.5 rounded bg-[#1b202b] hover:bg-[#232938] border border-white/[0.1] text-[11px] text-[#dce0e8] disabled:opacity-40"
                >
                  Сохранить
                </button>
              </div>
            </div>

            <div className="rounded-lg bg-[#0b0c0f]/70 border border-white/[0.06] p-3">
              <div className="text-[11.5px] font-medium text-[#dce0e8]">Порог новых чатов (%)</div>
              <div className="text-[10.5px] text-[#7c8594] mt-0.5">
                Новые чаты уходят на более свежий акк
              </div>
              <div className="mt-2 flex items-center gap-2">
                <input
                  type="number"
                  min={50}
                  max={100}
                  value={gwNewPct}
                  onChange={(e) => setGwNewPct(Number(e.target.value))}
                  className="w-20 h-7 px-2 rounded bg-[#14171f] border border-white/[0.1] text-[12px] font-mono-num text-[#edf0f4]"
                />
                <button
                  type="button"
                  disabled={
                    savingKey === 'gateway_new_chat_threshold_pct' ||
                    gwNewPct === settings?.gateway_new_chat_threshold_pct
                  }
                  onClick={() =>
                    void patchSetting(
                      'gateway_new_chat_threshold_pct',
                      { gateway_new_chat_threshold_pct: gwNewPct },
                      `Порог новых чатов: ${gwNewPct}%`
                    )
                  }
                  className="h-7 px-2.5 rounded bg-[#1b202b] hover:bg-[#232938] border border-white/[0.1] text-[11px] text-[#dce0e8] disabled:opacity-40"
                >
                  Сохранить
                </button>
              </div>
            </div>

            <div className="rounded-lg bg-[#0b0c0f]/70 border border-white/[0.06] p-3">
              <div className="text-[11.5px] font-medium text-[#dce0e8]">Порог живого чата (%)</div>
              <div className="text-[10.5px] text-[#7c8594] mt-0.5">
                Автоперевод чата до удара в 100%
              </div>
              <div className="mt-2 flex items-center gap-2">
                <input
                  type="number"
                  min={60}
                  max={100}
                  value={gwFailPct}
                  onChange={(e) => setGwFailPct(Number(e.target.value))}
                  className="w-20 h-7 px-2 rounded bg-[#14171f] border border-white/[0.1] text-[12px] font-mono-num text-[#edf0f4]"
                />
                <button
                  type="button"
                  disabled={
                    savingKey === 'gateway_failover_threshold_pct' ||
                    gwFailPct === settings?.gateway_failover_threshold_pct
                  }
                  onClick={() =>
                    void patchSetting(
                      'gateway_failover_threshold_pct',
                      { gateway_failover_threshold_pct: gwFailPct },
                      `Порог живого чата: ${gwFailPct}%`
                    )
                  }
                  className="h-7 px-2.5 rounded bg-[#1b202b] hover:bg-[#232938] border border-white/[0.1] text-[11px] text-[#dce0e8] disabled:opacity-40"
                >
                  Сохранить
                </button>
              </div>
            </div>
          </div>

          <div className="text-[11px] text-[#7c8594] flex items-center justify-between gap-2 flex-wrap">
            <span>
              Конфиг Codex:{' '}
              <span className="font-mono-num text-[#aeb6c4]">
                {gateway?.codex_config?.config_path ?? '~/.codex/config.toml'}
              </span>{' '}
              ({gateway?.codex_config?.applied ? 'подключён' : 'оригинал'}
              {gateway?.codex_config?.backup_exists ? ' · бэкап сохранён' : ''})
            </span>
            {gateway?.window_account?.alias && (
              <span
                className={
                  gateway.window_account.locked_by_quota
                    ? 'text-[#f4b740] font-medium'
                    : 'text-[#34d399]'
                }
              >
                {gateway.window_account.locked_by_quota
                  ? `Оконный ${gateway.window_account.alias} на 100% — переключите окно на ${gateway.window_account.suggested_alias ?? 'свободный акк'}`
                  : `Защита окна: ${gateway.window_account.alias} в резерве (стоп ≤ ${gateway.window_account.reserve_pct}%)`}
              </span>
            )}
            {gateway?.codex_config?.applied && !gateway?.window_account?.alias && (
              <span className="text-[#93c5fd]">
                После первого включения перезапустите Codex / T3 Code один раз
              </span>
            )}
          </div>

          {gateway?.recent_failovers && gateway.recent_failovers.length > 0 && (
            <div className="rounded-lg bg-[#0b0c0f] border border-white/[0.06] p-3 space-y-1.5">
              <div className="text-[10.5px] font-medium uppercase tracking-[0.06em] text-[#7c8594]">
                Последние автопереключения
              </div>
              <div className="space-y-1 max-h-28 overflow-y-auto">
                {gateway.recent_failovers.slice(0, 6).map((item, idx) => (
                  <div
                    key={`${item.timestamp}-${idx}`}
                    className="flex items-center justify-between gap-2 text-[11px] font-mono-num"
                  >
                    <span className="text-[#dce0e8]">
                      {item.from_alias ?? '—'} → <span className="text-[#34d399]">{item.to_alias}</span>
                    </span>
                    <span className="text-[#7c8594] truncate">{item.reason}</span>
                    <span className="text-[#626b7a] shrink-0">
                      {formatDateTimeShort(item.timestamp)}
                    </span>
                  </div>
                ))}
              </div>
            </div>
          )}

          {gateway?.recent_requests && gateway.recent_requests.length > 0 && (
            <div className="rounded-lg bg-[#0b0c0f] border border-white/[0.06] p-3 space-y-1.5">
              <div className="text-[10.5px] font-medium uppercase tracking-[0.06em] text-[#7c8594]">
                Последние запросы через Диспетчер
              </div>
              <div className="space-y-1 max-h-28 overflow-y-auto">
                {gateway.recent_requests.slice(0, 6).map((req, idx) => {
                  const isModel = req.kind.startsWith('responses');
                  const tag =
                    req.kind === 'responses_ws'
                      ? 'WS'
                      : req.kind === 'responses_sse'
                        ? 'SSE'
                        : req.kind === 'responses_json'
                          ? 'HTTP'
                          : req.kind;
                  return (
                    <div
                      key={`${req.timestamp}-${idx}`}
                      className="flex items-center justify-between gap-2 text-[11px] font-mono-num"
                    >
                      <div className="flex items-center gap-2 min-w-0">
                        <span
                          className={`px-1.5 py-0.2 rounded text-[10px] border ${
                            isModel
                              ? 'bg-[#22c58b]/12 text-[#34d399] border-[#22c58b]/25'
                              : 'bg-white/[0.04] text-[#8a93a2] border-white/[0.08]'
                          }`}
                        >
                          {tag}
                        </span>
                        <span className={isModel ? 'text-[#edf0f4] font-medium' : 'text-[#9aa3b2]'}>
                          {req.alias ?? '—'}
                        </span>
                        <span className="text-[#626b7a] truncate">{req.path}</span>
                      </div>
                      <div className="flex items-center gap-2 shrink-0">
                        <span className={req.status < 400 ? 'text-[#34d399]' : 'text-[#f07575]'}>
                          {req.status}
                        </span>
                        <span className="text-[#7c8594]">{req.latency_ms}ms</span>
                        <span className="text-[#626b7a]">{formatDateTimeShort(req.timestamp)}</span>
                      </div>
                    </div>
                  );
                })}
              </div>
            </div>
          )}
        </div>
      </section>

      {/* Section 0: Backup & Migration (JSON) */}
      <section className="rounded-xl bg-[#111318] border border-white/[0.07] overflow-hidden">
        <div className="px-5 py-3.5 border-b border-white/[0.07] flex items-center justify-between gap-3 flex-wrap">
          <div className="flex items-center gap-2.5">
            <div className="w-7 h-7 rounded-lg bg-[#171a21] border border-white/[0.08] flex items-center justify-center">
              <HardDriveDownload className="w-3.5 h-3.5 text-[#34d399]" />
            </div>
            <div>
              <h3 className="text-[13.5px] font-semibold text-[#edf0f4]">
                Перенос и бэкап (JSON)
              </h3>
              <p className="text-[11.5px] text-[#7c8594]">
                Полный перенос аккаунтов, проксей, токенов (codex_auth + codex_home), чёрного списка и настроек в один файл
              </p>
            </div>
          </div>

          <div className="flex items-center gap-2">
            <button
              type="button"
              onClick={handleExportJson}
              className="h-8 px-3.5 rounded-lg bg-[#22c58b]/15 hover:bg-[#22c58b]/25 border border-[#22c58b]/35 text-[12px] font-medium text-[#34d399] flex items-center gap-1.5 transition-colors"
            >
              <Download className="w-3.5 h-3.5" />
              <span>Экспорт JSON</span>
            </button>

            <input
              ref={fileInputRef}
              type="file"
              accept=".json,application/json"
              className="hidden"
              onChange={(e) => void handleImportFileChange(e)}
            />
            <button
              type="button"
              disabled={importing}
              onClick={() => fileInputRef.current?.click()}
              className="h-8 px-3.5 rounded-lg bg-[#171a21] hover:bg-[#1f242e] border border-white/[0.12] text-[12px] font-medium text-[#e6e8ec] flex items-center gap-1.5 disabled:opacity-40 transition-colors"
            >
              <Upload className="w-3.5 h-3.5" />
              <span>{importing ? 'Импорт...' : 'Импорт JSON'}</span>
            </button>
          </div>
        </div>

        <div className="p-5 space-y-3.5">
          <div className="flex items-center justify-between gap-4 flex-wrap">
            <div className="flex items-center gap-2 text-[12px]">
              <span className="text-[#8a93a2]">Режим импорта:</span>
              <div className="inline-flex rounded-lg bg-[#0b0c0f] border border-white/[0.08] p-0.5">
                <button
                  type="button"
                  onClick={() => setImportMode('merge')}
                  className={`px-2.5 py-1 rounded-md text-[11.5px] font-medium transition-colors ${
                    importMode === 'merge'
                      ? 'bg-[#1c212c] text-[#edf0f4]'
                      : 'text-[#7c8594] hover:text-[#c7ceda]'
                  }`}
                >
                  Merge (добавить / обновить)
                </button>
                <button
                  type="button"
                  onClick={() => setImportMode('replace')}
                  className={`px-2.5 py-1 rounded-md text-[11.5px] font-medium transition-colors ${
                    importMode === 'replace'
                      ? 'bg-[#e55b5b]/20 text-[#f07575]'
                      : 'text-[#7c8594] hover:text-[#c7ceda]'
                  }`}
                >
                  Replace (заменить всё)
                </button>
              </div>
            </div>

            <div className="flex items-center gap-4 flex-wrap text-[12px] text-[#c7ceda]">
              <label className="inline-flex items-center gap-2 cursor-pointer select-none">
                <input
                  type="checkbox"
                  checked={backupIncludeEnv}
                  onChange={(e) => setBackupIncludeEnv(e.target.checked)}
                  className="rounded border-white/20 bg-[#0b0c0f] accent-[#22c58b]"
                />
                <span>Включать / восстанавливать .env (Hero-SMS)</span>
              </label>
              <label className="inline-flex items-center gap-2 cursor-pointer select-none">
                <input
                  type="checkbox"
                  checked={resetProfiles}
                  onChange={(e) => setResetProfiles(e.target.checked)}
                  className="rounded border-white/20 bg-[#0b0c0f] accent-[#22c58b]"
                />
                <span>Сбросить ID профилей AliasMode (для нового Mac)</span>
              </label>
            </div>
          </div>

          {lastImport && (
            <div className="rounded-lg bg-[#22c58b]/10 border border-[#22c58b]/25 px-3.5 py-2.5 text-[12px] text-[#c9f3e2] flex items-start gap-2.5">
              <CheckCircle2 className="w-4 h-4 text-[#34d399] shrink-0 mt-0.5" />
              <div className="space-y-0.5">
                <div className="font-medium text-[#34d399]">
                  Последний импорт ({lastImport.mode}): прокси {lastImport.proxies_imported} · новых акков{' '}
                  {lastImport.accounts_created} · обновлено {lastImport.accounts_updated} · файлов сессий{' '}
                  {lastImport.files_restored} · ЧС {lastImport.blacklist_imported}
                </div>
                {lastImport.warnings.length > 0 && (
                  <div className="text-[11px] text-[#f4d18c]">
                    {lastImport.warnings.join(' · ')}
                  </div>
                )}
              </div>
            </div>
          )}
        </div>
      </section>

      {/* Section 1: Embedded Proxy Router */}
      <section className="rounded-xl bg-[#111318] border border-white/[0.07] overflow-hidden">
        <div className="px-5 py-3.5 border-b border-white/[0.07] flex items-center justify-between gap-3">
          <div className="flex items-center gap-2.5">
            <div className="w-7 h-7 rounded-lg bg-[#171a21] border border-white/[0.08] flex items-center justify-center">
              <Network className="w-3.5 h-3.5 text-[#8aa8c9]" />
            </div>
            <div>
              <h3 className="text-[13.5px] font-semibold text-[#edf0f4]">
                Встроенный Proxy Router
              </h3>
              <p className="text-[11.5px] text-[#7c8594]">
                Локальный HTTP/CONNECT роутер с мгновенным горячим переключением upstream и fail-closed защитой
              </p>
            </div>
          </div>

          <span
            className={`inline-flex items-center gap-1.5 px-2.5 py-1 rounded-md text-[11px] font-medium border ${
              isLive
                ? 'bg-[#22c58b]/12 text-[#34d399] border-[#22c58b]/25'
                : 'bg-[#e55b5b]/14 text-[#f07575] border-[#e55b5b]/30'
            }`}
          >
            <span
              className={`w-1.5 h-1.5 rounded-full ${isLive ? 'bg-[#22c58b]' : 'bg-[#e55b5b]'}`}
            />
            {isLive
              ? `Активен (${router?.host}:${router?.port})`
              : router?.running
                ? `Fail-closed (:${router.port})`
                : 'Остановлен'}
          </span>
        </div>

        <div className="p-5 space-y-4">
          {/* Active Upstream info */}
          <div className="rounded-lg bg-[#0b0c0f] border border-white/[0.07] px-3.5 py-2.5 flex items-center justify-between gap-3 flex-wrap">
            <div className="text-[12px]">
              <span className="text-[#7c8594]">Текущий upstream: </span>
              {router?.active_alias ? (
                <span className="font-medium text-[#e6e8ec]">
                  {countryToFlag(router.upstream_country)} {router.active_alias}{' '}
                  <span className="font-mono-num text-[#98a0ae]">
                    ({router.upstream_masked || '—'})
                  </span>
                </span>
              ) : (
                <span className="text-[#f07575] font-medium">
                  Не назначен — все соединения отклоняются (fail-closed)
                </span>
              )}
            </div>
            {router?.upstream_exit_ip && (
              <span className="font-mono-num text-[11.5px] text-[#8a93a2]">
                Exit IP: {router.upstream_exit_ip}
              </span>
            )}
          </div>

          {/* Telemetry grid */}
          <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-6 gap-2.5">
            <StatCell label="Всего запросов" value={String(stats.total_requests ?? 0)} />
            <StatCell label="CONNECT" value={String(stats.connect_requests ?? 0)} />
            <StatCell label="HTTP" value={String(stats.http_requests ?? 0)} />
            <StatCell
              label="Fail-closed"
              value={String(stats.blocked_requests ?? 0)}
              tone={(stats.blocked_requests ?? 0) > 0 ? 'coral' : 'neutral'}
            />
            <StatCell label="Отправлено (TX)" value={formatBytes(stats.bytes_tx)} />
            <StatCell label="Получено (RX)" value={formatBytes(stats.bytes_rx)} />
          </div>

          {/* Port selection */}
          <div className="pt-2 border-t border-white/[0.06] space-y-2.5">
            <div className="flex items-center justify-between gap-2 flex-wrap">
              <div className="flex items-center gap-2">
                <span className="text-[12px] font-medium text-[#dce0e8]">Порт прокси-роутера</span>
                {settings?.router_port != null &&
                  settings.router_port !== 18088 &&
                  settings.router_port !== 18080 && (
                    <span className="px-1.5 py-0.5 rounded text-[10.5px] font-mono-num bg-white/[0.06] text-[#9fb7d3] border border-white/[0.09]">
                      Текущий: :{settings.router_port} (кастомный)
                    </span>
                  )}
              </div>
              <button
                type="button"
                disabled={savingKey === 'router_port' || selectedPort === settings?.router_port}
                onClick={() =>
                  void patchSetting(
                    'router_port',
                    { router_port: selectedPort },
                    `Порт роутера переключён на :${selectedPort}`
                  )
                }
                className="h-7 px-3.5 rounded-lg bg-[#1c2632] hover:bg-[#243140] border border-[#6e8eb2]/40 text-[12px] font-medium text-[#edf2f8] disabled:opacity-40 transition-colors"
              >
                {savingKey === 'router_port' ? 'Переключение...' : 'Применить порт'}
              </button>
            </div>
            <div className="grid grid-cols-1 sm:grid-cols-2 gap-2.5">
              <button
                type="button"
                onClick={() => setSelectedPort(18088)}
                className={`text-left px-3.5 py-2.5 rounded-lg border transition-colors ${
                  selectedPort === 18088
                    ? 'bg-[#171a21] border-[#6e8eb2]/50 text-[#edf0f4]'
                    : 'bg-[#0b0c0f]/70 border-white/[0.07] text-[#98a0ae] hover:border-white/[0.14]'
                }`}
              >
                <div className="flex items-center justify-between">
                  <span className="font-mono-num text-[13px] font-semibold">18088</span>
                  <span className="px-1.5 py-0.5 rounded text-[10px] bg-[#22c58b]/12 text-[#34d399]">
                    безопасный
                  </span>
                </div>
                <div className="mt-0.5 text-[11px] text-[#7c8594]">
                  Не конфликтует с внешними локальными прокси
                </div>
              </button>

              <button
                type="button"
                onClick={() => setSelectedPort(18080)}
                className={`text-left px-3.5 py-2.5 rounded-lg border transition-colors ${
                  selectedPort === 18080
                    ? 'bg-[#171a21] border-[#e5a03b]/50 text-[#edf0f4]'
                    : 'bg-[#0b0c0f]/70 border-white/[0.07] text-[#98a0ae] hover:border-white/[0.14]'
                }`}
              >
                <div className="flex items-center justify-between">
                  <span className="font-mono-num text-[13px] font-semibold">18080</span>
                  <span className="px-1.5 py-0.5 rounded text-[10px] bg-[#e5a03b]/14 text-[#f0b454]">
                    основной
                  </span>
                </div>
                <div className="mt-0.5 text-[11px] text-[#7c8594]">
                  Стандартный порт (проверьте, что CodexProxyBridge остановлен)
                </div>
              </button>
            </div>

            {selectedPort === 18080 && (
              <div className="rounded-lg bg-[#e5a03b]/10 border border-[#e5a03b]/25 px-3 py-2 flex items-center gap-2 text-[11.5px] text-[#f0be6d]">
                <AlertTriangle className="w-3.5 h-3.5 shrink-0 text-[#e5a03b]" />
                <span>
                  При переключении на порт 18080 убедитесь, что сторонние процессы не занимают этот порт, иначе роутер откатится.
                </span>
              </div>
            )}
          </div>
        </div>
      </section>

      {/* Section 2: Behavior & Antifraud */}
      <section className="rounded-xl bg-[#111318] border border-white/[0.07] overflow-hidden">
        <div className="px-5 py-3.5 border-b border-white/[0.07] flex items-center gap-2.5">
          <div className="w-7 h-7 rounded-lg bg-[#171a21] border border-white/[0.08] flex items-center justify-center">
            <Shield className="w-3.5 h-3.5 text-[#8aa8c9]" />
          </div>
          <div>
            <h3 className="text-[13.5px] font-semibold text-[#edf0f4]">Поведение и антифрод</h3>
            <p className="text-[11.5px] text-[#7c8594]">
              Изоляция отпечатков, режим запуска браузера AliasMode и фоновый мониторинг
            </p>
          </div>
        </div>

        <div className="divide-y divide-white/[0.06]">
          <ToggleRow
            title="Изоляция installation_id при переключении"
            description="Хранит отдельный installation_id в codex_home каждого аккаунта и подменяет его атомарно при свитче."
            checked={Boolean(settings?.isolate_installation_id ?? true)}
            busy={savingKey === 'isolate_installation_id'}
            onChange={(val) =>
              void patchSetting(
                'isolate_installation_id',
                { isolate_installation_id: val },
                val ? 'Изоляция installation_id включена' : 'Изоляция installation_id отключена'
              )
            }
          />

          <ToggleRow
            title="Теневой режим браузера (headless)"
            description="Фоновые действия (Login, OAuth, 2FA) запускаются без окна. При появлении CAPTCHA / проверки окно автоматически переоткроется видимым (needs_human). Кнопка «Браузер» всегда открывает видимое окно."
            checked={Boolean(settings?.headless_default ?? false)}
            busy={savingKey === 'headless_default'}
            onChange={(val) =>
              void patchSetting(
                'headless_default',
                { headless_default: val },
                val ? 'Теневой режим (headless) включён' : 'Видимый режим браузера по умолчанию'
              )
            }
          />

          <div className="px-5 py-3.5 space-y-3">
            <div className="flex items-start justify-between gap-4">
              <div className="space-y-0.5">
                <div className="text-[12.5px] font-medium text-[#e6e8ec]">
                  Фоновый read-only опрос квот (wham/usage)
                </div>
                <p className="text-[11.5px] text-[#7c8594] leading-relaxed">
                  Периодически обновляет 5h/Weekly квоты для активных аккаунтов без рефреша токенов и без дёргания cooldown-аккаунтов.
                </p>
              </div>
              <SwitchControl
                checked={Boolean(settings?.auto_check_enabled ?? true)}
                disabled={savingKey === 'auto_check_enabled'}
                onChange={(val) =>
                  void patchSetting(
                    'auto_check_enabled',
                    { auto_check_enabled: val },
                    val ? 'Фоновый опрос квот включён' : 'Фоновый опрос квот отключён'
                  )
                }
              />
            </div>

            <div
              className={`flex items-center gap-2 flex-wrap transition-opacity ${
                settings?.auto_check_enabled ? '' : 'opacity-45 pointer-events-none'
              }`}
            >
              <div className="inline-flex items-center gap-1">
                {[1, 2, 3, 5, 15, 30].map((preset) => {
                  const active = settings?.auto_check_interval_min === preset;
                  return (
                    <button
                      key={preset}
                      type="button"
                      disabled={!settings?.auto_check_enabled || savingKey === 'auto_check_interval_min'}
                      onClick={() => {
                        setIntervalMin(preset);
                        void patchSetting(
                          'auto_check_interval_min',
                          { auto_check_interval_min: preset },
                          `Интервал опроса: ${preset} мин`
                        );
                      }}
                      className={`h-8 px-2.5 rounded-lg border font-mono-num text-[11.5px] transition-colors ${
                        active
                          ? 'bg-[#22c58b]/16 border-[#22c58b]/40 text-[#34d399]'
                          : 'bg-[#0b0c0f] hover:bg-[#171a21] border-white/[0.09] text-[#98a0ae] hover:text-[#e6e8ec]'
                      }`}
                    >
                      {preset}м
                    </button>
                  );
                })}
              </div>

              <label className="text-[12px] text-[#98a0ae] ml-1">Свой (1–1440 мин):</label>
              <input
                type="number"
                min={1}
                max={1440}
                disabled={!settings?.auto_check_enabled}
                value={intervalMin}
                onChange={(e) => setIntervalMin(Number(e.target.value))}
                className="w-20 h-8 px-2.5 rounded-lg bg-[#0b0c0f] border border-white/[0.1] font-mono-num text-[12px] text-[#e6e8ec]"
              />
              <button
                type="button"
                disabled={
                  !settings?.auto_check_enabled ||
                  savingKey === 'auto_check_interval_min' ||
                  intervalMin === settings?.auto_check_interval_min ||
                  intervalMin < 1 ||
                  intervalMin > 1440
                }
                onClick={() =>
                  void patchSetting(
                    'auto_check_interval_min',
                    { auto_check_interval_min: intervalMin },
                    `Интервал опроса: ${intervalMin} мин`
                  )
                }
                className="h-8 px-3 rounded-lg bg-[#171a21] hover:bg-[#1f242e] border border-white/[0.09] text-[12px] text-[#d6dce6] disabled:opacity-40 transition-colors"
              >
                Сохранить
              </button>
            </div>
          </div>

          <div className="px-5 py-3.5 space-y-3">
            <div className="flex items-start justify-between gap-4">
              <div className="space-y-0.5">
                <div className="text-[12.5px] font-medium text-[#e6e8ec]">
                  Периодическая проверка на Capacity Jail
                </div>
                <p className="text-[11.5px] text-[#7c8594] leading-relaxed">
                  Раз в несколько часов проверяет готовые аккаунты (пропуская отлёгу/jail и 100% лимиты) с базлайн-сравнением против 2 здоровых акков пула.
                </p>
              </div>
              <SwitchControl
                checked={Boolean(settings?.auto_jail_check_enabled ?? true)}
                disabled={savingKey === 'auto_jail_check_enabled'}
                onChange={(val) =>
                  void patchSetting(
                    'auto_jail_check_enabled',
                    { auto_jail_check_enabled: val },
                    val ? 'Периодическая проверка Jail включена' : 'Периодическая проверка Jail выключена'
                  )
                }
              />
            </div>

            <div
              className={`flex items-center gap-2 flex-wrap transition-opacity ${
                settings?.auto_jail_check_enabled ? '' : 'opacity-45 pointer-events-none'
              }`}
            >
              <span className="text-[12px] text-[#98a0ae]">Интервал:</span>
              <div className="inline-flex items-center gap-1">
                {[4, 6, 12, 24].map((hrs) => {
                  const active = (settings?.auto_jail_check_interval_hours ?? 6) === hrs;
                  return (
                    <button
                      key={hrs}
                      type="button"
                      disabled={
                        !settings?.auto_jail_check_enabled ||
                        savingKey === 'auto_jail_check_interval_hours'
                      }
                      onClick={() =>
                        void patchSetting(
                          'auto_jail_check_interval_hours',
                          { auto_jail_check_interval_hours: hrs },
                          `Автопроверка Jail: раз в ${hrs} ч`
                        )
                      }
                      className={`h-8 px-2.5 rounded-lg border font-mono-num text-[11.5px] transition-colors ${
                        active
                          ? 'bg-[#22c58b]/16 border-[#22c58b]/40 text-[#34d399]'
                          : 'bg-[#0b0c0f] hover:bg-[#171a21] border-white/[0.09] text-[#98a0ae] hover:text-[#e6e8ec]'
                      }`}
                    >
                      раз в {hrs}ч
                    </button>
                  );
                })}
              </div>
            </div>

            <div className="pt-2 border-t border-white/[0.06] space-y-2">
              <div className="space-y-0.5">
                <div className="text-[12px] font-medium text-[#dce0e8]">
                  Шаги отлёги при подтверждённом Jail (часы)
                </div>
                <p className="text-[11px] text-[#7c8594] leading-relaxed">
                  Общий лаг OpenAI (по базлайну пула) даёт паузу 30 мин без джейла; мягкий троттлинг (200 OK) — 6ч без эскалации. При подтверждённом джейле шаги растут по списку ниже:
                </p>
              </div>
              <div className="flex items-center gap-2 flex-wrap">
                {[
                  { label: '6 → 12 → 24 → 48ч', steps: [6, 12, 24, 48] },
                  { label: '12 → 24 → 48 → 96ч', steps: [12, 24, 48, 96] },
                  { label: '24 → 48 → 96 → 168ч', steps: [24, 48, 96, 168] },
                ].map((preset) => {
                  const cur = (settings?.jail_cooldown_steps_hours ?? [12, 24, 48, 96]).join(',');
                  const active = cur === preset.steps.join(',');
                  return (
                    <button
                      key={preset.label}
                      type="button"
                      disabled={savingKey === 'jail_cooldown_steps_hours'}
                      onClick={() => {
                        setJailStepsInput(preset.steps.join(', '));
                        void patchSetting(
                          'jail_cooldown_steps_hours',
                          { jail_cooldown_steps_hours: preset.steps },
                          `Шаги отлёги Jail: ${preset.label}`
                        );
                      }}
                      className={`h-8 px-2.5 rounded-lg border font-mono-num text-[11px] transition-colors ${
                        active
                          ? 'bg-[#22c58b]/16 border-[#22c58b]/40 text-[#34d399]'
                          : 'bg-[#0b0c0f] hover:bg-[#171a21] border-white/[0.09] text-[#98a0ae] hover:text-[#e6e8ec]'
                      }`}
                    >
                      {preset.label}
                    </button>
                  );
                })}
                <div className="flex items-center gap-1.5">
                  <input
                    type="text"
                    value={jailStepsInput}
                    onChange={(e) => setJailStepsInput(e.target.value)}
                    placeholder="12, 24, 48, 96"
                    className="h-8 w-[140px] px-2.5 rounded-lg bg-[#0b0c0f] border border-white/[0.1] font-mono-num text-[11.5px] text-[#e6e8ec]"
                  />
                  <button
                    type="button"
                    disabled={savingKey === 'jail_cooldown_steps_hours'}
                    onClick={() => {
                      const parsed = jailStepsInput
                        .split(/[,\s;]+/)
                        .map((s) => Number(s.trim()))
                        .filter((n) => Number.isFinite(n) && n >= 1 && n <= 720)
                        .map((n) => Math.round(n));
                      if (parsed.length === 0) {
                        onNotify('error', 'Укажите от 1 до 6 чисел от 1 до 720 через запятую');
                        return;
                      }
                      void patchSetting(
                        'jail_cooldown_steps_hours',
                        { jail_cooldown_steps_hours: parsed },
                        `Шаги отлёги Jail: ${parsed.join(' → ')}ч`
                      );
                    }}
                    className="h-8 px-2.5 rounded-lg bg-[#171a21] hover:bg-[#1f242e] border border-white/[0.1] text-[11.5px] text-[#dce0e8] transition-colors disabled:opacity-45"
                  >
                    Применить
                  </button>
                </div>
              </div>
            </div>
          </div>
        </div>
      </section>

      {/* Section 3: Hero-SMS */}
      <section className="rounded-xl bg-[#111318] border border-white/[0.07] px-5 py-4 flex items-center justify-between gap-4 flex-wrap">
        <div className="flex items-center gap-3">
          <div className="w-8 h-8 rounded-lg bg-[#171a21] border border-white/[0.08] flex items-center justify-center">
            <Smartphone className="w-4 h-4 text-[#8aa8c9]" />
          </div>
          <div>
            <div className="flex items-center gap-2">
              <h3 className="text-[13.5px] font-semibold text-[#edf0f4]">Hero-SMS</h3>
              <span
                className={`px-1.5 py-0.5 rounded text-[10.5px] font-medium border ${
                  herosms?.configured
                    ? 'bg-[#22c58b]/12 text-[#34d399] border-[#22c58b]/25'
                    : 'bg-white/[0.05] text-[#8a93a2] border-white/[0.08]'
                }`}
              >
                {herosms?.configured ? 'API ключ задан' : 'Ключ не задан (.env)'}
              </span>
            </div>
            <div className="mt-0.5 text-[11.5px] text-[#7c8594]">
              {herosms?.error
                ? `Ошибка запроса: ${herosms.error}`
                : 'Используется для автоматической привязки номеров OpenAI (сервис dr)'}
            </div>
          </div>
        </div>

        <div className="flex items-center gap-3">
          <div className="text-right">
            <div className="text-[10.5px] uppercase tracking-[0.05em] text-[#7c8594]">Баланс</div>
            <div className="font-mono-num text-[17px] font-semibold text-[#edf0f4]">
              {herosms?.configured && herosms.balance !== null
                ? `$${herosms.balance.toFixed(2)}`
                : '—'}
            </div>
          </div>
          <button
            type="button"
            disabled={refreshingBalance || !herosms?.configured}
            onClick={onRefreshBalance}
            className="h-8 px-3 rounded-lg bg-[#171a21] hover:bg-[#1f242e] border border-white/[0.09] text-[12px] text-[#d6dce6] flex items-center gap-1.5 disabled:opacity-40 transition-colors"
          >
            <RefreshCw className={`w-3.5 h-3.5 ${refreshingBalance ? 'animate-spin' : ''}`} />
            <span>Обновить баланс</span>
          </button>
        </div>
      </section>

      {/* Section 4: AliasMode status */}
      <section className="rounded-xl bg-[#111318] border border-white/[0.07] px-5 py-4 flex items-center justify-between gap-4 flex-wrap">
        <div className="flex items-center gap-3">
          <div className="w-8 h-8 rounded-lg bg-[#171a21] border border-white/[0.08] flex items-center justify-center">
            <Globe className="w-4 h-4 text-[#8aa8c9]" />
          </div>
          <div>
            <div className="flex items-center gap-2">
              <h3 className="text-[13.5px] font-semibold text-[#edf0f4]">AliasMode (браузер)</h3>
              <span
                className={`px-1.5 py-0.5 rounded text-[10.5px] font-medium border ${
                  effectiveAliasMode?.available
                    ? 'bg-[#22c58b]/12 text-[#34d399] border-[#22c58b]/25'
                    : 'bg-white/[0.05] text-[#8a93a2] border-white/[0.08]'
                }`}
              >
                {effectiveAliasMode?.available ? 'Подключён' : 'Не запущен / не установлен'}
              </span>
            </div>
            <div className="mt-0.5 text-[11.5px] text-[#7c8594]">
              Не обязателен для переключения аккаунтов Codex, роутера и проверки квот; нужен только для браузерного входа, 2FA и смены кредов.
            </div>
          </div>
        </div>

        <button
          type="button"
          disabled={checkingAliasMode}
          onClick={() => void loadSetupStatus(true)}
          className="h-8 px-3 rounded-lg bg-[#171a21] hover:bg-[#1f242e] border border-white/[0.09] text-[12px] text-[#d6dce6] flex items-center gap-1.5 disabled:opacity-40 transition-colors"
        >
          <RefreshCw className={`w-3.5 h-3.5 ${checkingAliasMode ? 'animate-spin' : ''}`} />
          <span>Проверить</span>
        </button>
      </section>
    </div>
  );
}

function StatCell({
  label,
  value,
  tone = 'neutral',
}: {
  label: string;
  value: string;
  tone?: 'neutral' | 'coral';
}) {
  return (
    <div className="rounded-lg bg-[#0b0c0f] border border-white/[0.06] px-3 py-2">
      <div className="text-[10px] uppercase tracking-[0.05em] text-[#7c8594] truncate">{label}</div>
      <div
        className={`mt-1 font-mono-num text-[14px] font-semibold ${
          tone === 'coral' ? 'text-[#f07575]' : 'text-[#e6e8ec]'
        }`}
      >
        {value}
      </div>
    </div>
  );
}

function SwitchControl({
  checked,
  disabled,
  onChange,
}: {
  checked: boolean;
  disabled?: boolean;
  onChange: (val: boolean) => void;
}) {
  return (
    <button
      type="button"
      role="switch"
      aria-checked={checked}
      disabled={disabled}
      onClick={() => onChange(!checked)}
      className={`relative inline-flex h-5 w-9 shrink-0 rounded-full border transition-colors ${
        checked
          ? 'bg-[#22c58b]/85 border-[#22c58b]'
          : 'bg-[#1d212b] border-white/[0.12]'
      } disabled:opacity-50`}
    >
      <span
        className={`pointer-events-none inline-block h-4 w-4 rounded-full bg-white shadow transform transition-transform mt-[1px] ${
          checked ? 'translate-x-[17px]' : 'translate-x-[1px]'
        }`}
      />
    </button>
  );
}

function ToggleRow({
  title,
  description,
  checked,
  busy,
  onChange,
}: {
  title: string;
  description: string;
  checked: boolean;
  busy?: boolean;
  onChange: (val: boolean) => void;
}) {
  return (
    <div className="px-5 py-3.5 flex items-start justify-between gap-4">
      <div className="space-y-0.5">
        <div className="text-[12.5px] font-medium text-[#e6e8ec]">{title}</div>
        <p className="text-[11.5px] text-[#7c8594] leading-relaxed">{description}</p>
      </div>
      <SwitchControl checked={checked} disabled={busy} onChange={onChange} />
    </div>
  );
}
