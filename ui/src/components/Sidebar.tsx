import {
  Activity,
  Copy,
  Globe,
  Play,
  Plus,
  Settings,
  ShieldAlert,
  Terminal,
  Users,
} from 'lucide-react';
import { copyToClipboard, countryToFlag } from '../api';
import type { NavSection, OverviewResponse, UpdateCheckResponse } from '../types';

interface Props {
  activeSection: NavSection;
  onSelectSection: (section: NavSection) => void;
  overview: OverviewResponse | null;
  updateInfo: UpdateCheckResponse | null;
  sseConnected: boolean;
  launchingAlias: string | null;
  onLaunchActiveCodex: () => void;
  onOpenAddModal: () => void;
  onNotify: (tone: 'success' | 'info' | 'warning' | 'error', title: string, description?: string) => void;
}

export function Sidebar({
  activeSection,
  onSelectSection,
  overview,
  updateInfo,
  sseConnected,
  launchingAlias,
  onLaunchActiveCodex,
  onOpenAddModal,
  onNotify,
}: Props) {
  const accounts = overview?.accounts ?? [];
  const readyCount = accounts.filter((a) => a.status === 'codex_ready').length;
  const proxySummary = overview?.proxy_summary;
  const activeJobs = overview?.active_jobs ?? 0;
  const blacklistCount = overview?.blacklist_count ?? 0;
  const router = overview?.router;

  const isRouterLive = Boolean(router && router.running && !router.fail_closed && router.active_alias);
  const routerAddr = router ? `${router.host}:${router.port}` : '127.0.0.1:18088';
  const totalRequests = router?.stats?.total_requests ?? 0;

  const navItems: Array<{
    id: NavSection;
    label: string;
    icon: typeof Users;
    badge?: string;
    badgeTone?: 'live' | 'amber' | 'neutral';
  }> = [
    {
      id: 'accounts',
      label: 'Аккаунты',
      icon: Users,
      badge: accounts.length > 0 ? `${readyCount}/${accounts.length}` : '0',
      badgeTone: readyCount > 0 ? 'live' : 'neutral',
    },
    {
      id: 'proxies',
      label: 'Прокси-пул',
      icon: Globe,
      badge: proxySummary ? `${proxySummary.free}/${proxySummary.total}` : '0',
      badgeTone: 'neutral',
    },
    {
      id: 'operations',
      label: 'Задачи и ЧС',
      icon: Activity,
      badge: activeJobs > 0 ? `${activeJobs} акт.` : blacklistCount > 0 ? String(blacklistCount) : undefined,
      badgeTone: activeJobs > 0 ? 'amber' : 'neutral',
    },
    {
      id: 'settings',
      label: 'Настройки',
      icon: Settings,
      badge: updateInfo?.update_available && updateInfo.latest_version ? `v${updateInfo.latest_version}` : undefined,
      badgeTone: updateInfo?.update_available ? 'live' : 'neutral',
    },
  ];

  const handleCopyRouter = async () => {
    const ok = await copyToClipboard(`http://${routerAddr}`);
    if (ok) {
      onNotify('info', 'Адрес роутера скопирован', `http://${routerAddr}`);
    }
  };

  return (
    <aside className="w-[220px] shrink-0 h-full bg-[#0b0c0f] border-r border-white/[0.07] flex flex-col select-none">
      {/* Brand header */}
      <div className="h-[52px] px-4 flex items-center justify-between border-b border-white/[0.06]">
        <div className="flex items-center gap-2.5 min-w-0">
          <div className="w-7 h-7 rounded-lg bg-[#171a21] border border-white/[0.1] flex items-center justify-center shadow-[inset_0_1px_0_rgba(255,255,255,0.06)]">
            <Terminal className="w-3.5 h-3.5 text-[#8aa8c9]" />
          </div>
          <div className="min-w-0">
            <div className="text-[13.5px] font-semibold tracking-[-0.02em] text-[#edf0f4] leading-none">
              CodexManager
            </div>
            <div className="mt-1 flex items-center gap-1.5 text-[10.5px] text-[#626b7a]">
              <span
                className={`w-1.5 h-1.5 rounded-full ${
                  sseConnected ? 'bg-[#22c58b]' : 'bg-[#e5a03b]'
                }`}
              />
              <span>
                {sseConnected
                  ? `API · v${overview?.app_version || updateInfo?.current_version || '2.2.0'}`
                  : 'Переподключение...'}
              </span>
            </div>
          </div>
        </div>
      </div>

      {/* Navigation */}
      <nav className="flex-1 px-2.5 py-3 space-y-0.5 overflow-y-auto" aria-label="Разделы">
        <div className="px-2 pb-1.5 text-[10px] font-medium uppercase tracking-[0.07em] text-[#626b7a]">
          Управление
        </div>
        {navItems.map((item) => {
          const Icon = item.icon;
          const active = activeSection === item.id;
          return (
            <button
              key={item.id}
              type="button"
              onClick={() => onSelectSection(item.id)}
              className={`w-full flex items-center justify-between gap-2 px-2.5 py-2 rounded-lg text-[12.5px] font-medium transition-colors ${
                active
                  ? 'bg-[#171a21] text-[#f0f2f6] border border-white/[0.08] shadow-[inset_0_1px_0_rgba(255,255,255,0.04)]'
                  : 'text-[#98a0ae] hover:text-[#e6e8ec] hover:bg-white/[0.035] border border-transparent'
              }`}
            >
              <span className="flex items-center gap-2.5 min-w-0">
                <Icon
                  className={`w-4 h-4 shrink-0 ${
                    active ? 'text-[#8aa8c9]' : 'text-[#626b7a]'
                  }`}
                />
                <span className="truncate">{item.label}</span>
              </span>
              {item.badge !== undefined && (
                <span
                  className={`font-mono-num text-[10.5px] px-1.5 py-0.5 rounded-md border ${
                    item.badgeTone === 'live'
                      ? 'bg-[#22c58b]/10 text-[#34d399] border-[#22c58b]/20'
                      : item.badgeTone === 'amber'
                        ? 'bg-[#e5a03b]/15 text-[#f0b454] border-[#e5a03b]/30'
                        : 'bg-white/[0.04] text-[#8a93a2] border-white/[0.06]'
                  }`}
                >
                  {item.badge}
                </span>
              )}
            </button>
          );
        })}
      </nav>

      {/* Live Proxy Router Widget + Add Button */}
      <div className="p-2.5 space-y-2.5 border-t border-white/[0.06]">
        <div
          className={`rounded-xl p-3 border transition-colors ${
            isRouterLive
              ? 'bg-[#111318] border-[#22c58b]/25 shadow-[inset_0_1px_0_rgba(34,197,139,0.08)]'
              : 'bg-[#111318] border-[#e55b5b]/30 shadow-[inset_0_1px_0_rgba(229,91,91,0.08)]'
          }`}
        >
          <div className="flex items-center justify-between gap-1.5">
            <span className="text-[10px] font-medium uppercase tracking-[0.07em] text-[#7c8594]">
              Proxy Router
            </span>
            {isRouterLive ? (
              <span className="inline-flex items-center gap-1.5 text-[10.5px] font-medium text-[#34d399]">
                <span className="w-1.5 h-1.5 rounded-full bg-[#22c58b] animate-led" />
                Онлайн
              </span>
            ) : (
              <span className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-[10px] font-semibold bg-[#e55b5b]/15 text-[#f07575] border border-[#e55b5b]/30">
                <ShieldAlert className="w-2.5 h-2.5" />
                Fail-closed
              </span>
            )}
          </div>

          <button
            type="button"
            onClick={handleCopyRouter}
            title="Нажмите, чтобы скопировать адрес прокси-роутера"
            className="mt-1.5 w-full flex items-center justify-between gap-1 px-2 py-1 rounded-md bg-[#0b0c0f] border border-white/[0.06] hover:border-white/[0.14] transition-colors group"
          >
            <span className="font-mono-num text-[11.5px] text-[#cfd5df] truncate">
              {routerAddr}
            </span>
            <Copy className="w-3 h-3 text-[#626b7a] group-hover:text-[#cfd5df] shrink-0" />
          </button>

          {isRouterLive && router ? (
            <div className="mt-2.5 space-y-1.5">
              <div className="flex items-center justify-between gap-2 text-[11.5px]">
                <span className="flex items-center gap-1.5 min-w-0">
                  <span className="text-[13px] leading-none">
                    {countryToFlag(router.upstream_country)}
                  </span>
                  <span className="font-semibold text-[#e6e8ec] truncate">
                    {router.active_alias}
                  </span>
                </span>
                <span className="font-mono-num text-[10.5px] text-[#8a93a2] shrink-0">
                  {totalRequests} req
                </span>
              </div>
              <div className="flex items-center justify-between gap-1 text-[10.5px] text-[#7c8594]">
                <span className="font-mono-num truncate">
                  {router.upstream_exit_ip || router.upstream_host || '—'}
                </span>
                {router.upstream_verdict === 'warn' && (
                  <span className="px-1 py-[1px] rounded text-[9.5px] font-medium bg-[#e5a03b]/15 text-[#f0b454]">
                    DC
                  </span>
                )}
              </div>
              <button
                type="button"
                disabled={Boolean(launchingAlias)}
                onClick={onLaunchActiveCodex}
                title="Запустить Codex.app под активным аккаунтом и его прокси"
                className="mt-1.5 w-full h-7 px-2.5 rounded-md bg-[#22c58b]/15 hover:bg-[#22c58b]/25 border border-[#22c58b]/35 text-[11.5px] font-medium text-[#34d399] flex items-center justify-center gap-1.5 disabled:opacity-50 transition-colors"
              >
                <Play className="w-3 h-3 fill-current shrink-0" />
                <span>{launchingAlias ? 'Запуск Codex...' : 'Открыть Codex'}</span>
              </button>
            </div>
          ) : (
            <div className="mt-2 text-[11px] text-[#8a93a2] leading-snug">
              {router && !router.running
                ? 'Роутер остановлен (порт занят)'
                : 'Аккаунт не выбран — трафик заблокирован'}
            </div>
          )}
        </div>

        <button
          type="button"
          onClick={onOpenAddModal}
          className="w-full h-9 px-3 rounded-lg bg-[#232b37] hover:bg-[#2a3444] active:bg-[#1f2631] border border-[#6e8eb2]/35 text-[#e8eef5] text-[12.5px] font-medium flex items-center justify-center gap-1.5 transition-colors shadow-[inset_0_1px_0_rgba(255,255,255,0.06)]"
        >
          <Plus className="w-4 h-4 text-[#93b3d6]" />
          <span>Добавить аккаунт</span>
        </button>
      </div>
    </aside>
  );
}
