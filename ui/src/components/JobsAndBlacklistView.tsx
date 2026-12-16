import { useState } from 'react';
import {
  Activity,
  AlertTriangle,
  Ban,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Clock,
  FileText,
  Loader2,
  Plus,
  Trash2,
  XCircle,
} from 'lucide-react';
import { api, formatDateTimeShort, formatTimeShort } from '../api';
import type { AccountItem, BlacklistItem, EventItem, JobRecord } from '../types';

export type OperationsTab = 'jobs' | 'blacklist' | 'events';

interface Props {
  activeTab: OperationsTab;
  onTabChange: (tab: OperationsTab) => void;
  jobs: JobRecord[];
  blacklist: BlacklistItem[];
  events: EventItem[];
  accounts: AccountItem[];
  eventsAliasFilter: string;
  onEventsAliasFilterChange: (alias: string) => void;
  onRefreshAll: () => void;
  onNotify: (tone: 'success' | 'info' | 'warning' | 'error', title: string, description?: string) => void;
}

const JOB_STATUS_META: Record<
  string,
  { label: string; cls: string; icon: typeof CheckCircle2 }
> = {
  queued: {
    label: 'В очереди',
    cls: 'bg-white/[0.06] text-[#aeb6c4] border-white/[0.1]',
    icon: Clock,
  },
  running: {
    label: 'Выполняется',
    cls: 'bg-[#6e8eb2]/15 text-[#9bc0e6] border-[#6e8eb2]/30',
    icon: Loader2,
  },
  ok: {
    label: 'Готово',
    cls: 'bg-[#22c58b]/12 text-[#34d399] border-[#22c58b]/25',
    icon: CheckCircle2,
  },
  needs_human: {
    label: 'Нужно действие',
    cls: 'bg-[#e5a03b]/16 text-[#f0b454] border-[#e5a03b]/35',
    icon: AlertTriangle,
  },
  needs_agent: {
    label: 'Needs Agent',
    cls: 'bg-[#e5a03b]/14 text-[#f0b454] border-[#e5a03b]/30',
    icon: AlertTriangle,
  },
  error: {
    label: 'Ошибка',
    cls: 'bg-[#e55b5b]/14 text-[#f07575] border-[#e55b5b]/30',
    icon: XCircle,
  },
};

export function JobsAndBlacklistView({
  activeTab,
  onTabChange,
  jobs,
  blacklist,
  events,
  accounts,
  eventsAliasFilter,
  onEventsAliasFilterChange,
  onRefreshAll,
  onNotify,
}: Props) {
  const [expandedJobs, setExpandedJobs] = useState<Record<string, boolean>>({});
  const [blEmail, setBlEmail] = useState('');
  const [blReason, setBlReason] = useState('deactivated');
  const [blBusy, setBlBusy] = useState(false);

  const toggleJobLog = (id: string) => {
    setExpandedJobs((prev) => ({ ...prev, [id]: !prev[id] }));
  };

  const handleAddBlacklist = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!blEmail.trim()) return;
    setBlBusy(true);
    try {
      await api.addBlacklist(blEmail.trim(), blReason.trim() || 'deactivated');
      onNotify('success', 'Добавлено в чёрный список', blEmail.trim().toLowerCase());
      setBlEmail('');
      onRefreshAll();
    } catch (err) {
      onNotify(
        'error',
        'Не удалось добавить в чёрный список',
        err instanceof Error ? err.message : undefined
      );
    } finally {
      setBlBusy(false);
    }
  };

  const handleRemoveBlacklist = async (email: string) => {
    try {
      await api.removeBlacklist(email);
      onNotify('info', 'Удалено из чёрного списка', email);
      onRefreshAll();
    } catch (err) {
      onNotify(
        'error',
        'Ошибка удаления',
        err instanceof Error ? err.message : undefined
      );
    }
  };

  const activeJobsCount = jobs.filter(
    (j) => j.status === 'queued' || j.status === 'running'
  ).length;

  return (
    <div className="space-y-4">
      {/* Sub-tabs */}
      <div className="flex items-center justify-between gap-3 flex-wrap">
        <div className="inline-flex p-0.5 rounded-lg bg-[#111318] border border-white/[0.07]">
          <button
            type="button"
            onClick={() => onTabChange('jobs')}
            className={`px-3 py-1.5 rounded-md text-[12px] font-medium flex items-center gap-1.5 transition-colors ${
              activeTab === 'jobs'
                ? 'bg-[#1a1e26] text-[#edf0f4]'
                : 'text-[#8a93a2] hover:text-[#d0d5df]'
            }`}
          >
            <Activity className="w-3.5 h-3.5" />
            <span>Фоновые задачи</span>
            <span className="font-mono-num text-[10.5px] px-1 rounded bg-white/[0.06] text-[#cfd5df]">
              {activeJobsCount > 0 ? `${activeJobsCount} акт.` : jobs.length}
            </span>
          </button>

          <button
            type="button"
            onClick={() => onTabChange('blacklist')}
            className={`px-3 py-1.5 rounded-md text-[12px] font-medium flex items-center gap-1.5 transition-colors ${
              activeTab === 'blacklist'
                ? 'bg-[#1a1e26] text-[#edf0f4]'
                : 'text-[#8a93a2] hover:text-[#d0d5df]'
            }`}
          >
            <Ban className="w-3.5 h-3.5" />
            <span>Чёрный список</span>
            <span className="font-mono-num text-[10.5px] px-1 rounded bg-white/[0.06] text-[#cfd5df]">
              {blacklist.length}
            </span>
          </button>

          <button
            type="button"
            onClick={() => onTabChange('events')}
            className={`px-3 py-1.5 rounded-md text-[12px] font-medium flex items-center gap-1.5 transition-colors ${
              activeTab === 'events'
                ? 'bg-[#1a1e26] text-[#edf0f4]'
                : 'text-[#8a93a2] hover:text-[#d0d5df]'
            }`}
          >
            <FileText className="w-3.5 h-3.5" />
            <span>Журнал событий</span>
          </button>
        </div>
      </div>

      {/* Tab 1: Jobs */}
      {activeTab === 'jobs' && (
        <div className="space-y-2.5">
          {jobs.length === 0 ? (
            <div className="rounded-xl bg-[#111318] border border-white/[0.07] py-14 px-6 text-center">
              <div className="mx-auto w-9 h-9 rounded-lg bg-[#171a21] border border-white/[0.08] flex items-center justify-center mb-3">
                <Activity className="w-4 h-4 text-[#7c8594]" />
              </div>
              <div className="text-[13.5px] font-medium text-[#d5dae2]">
                Фоновых задач пока не запускалось
              </div>
              <p className="mt-1 text-[12px] text-[#7c8594] max-w-[440px] mx-auto">
                Живые статусы и логи появятся здесь при проверке квот, пробах Jail, логине, OAuth или сканировании пула прокси.
              </p>
            </div>
          ) : (
            jobs.map((job) => {
              const meta = JOB_STATUS_META[job.status] ?? JOB_STATUS_META.queued;
              const Icon = meta.icon;
              const isRunning = job.status === 'running' || job.status === 'queued';
              const expanded = Boolean(expandedJobs[job.id]);

              return (
                <div
                  key={job.id}
                  className={`rounded-xl bg-[#111318] border overflow-hidden transition-colors ${
                    job.status === 'needs_human'
                      ? 'border-[#e5a03b]/45'
                      : isRunning
                        ? 'border-[#6e8eb2]/35'
                        : 'border-white/[0.07]'
                  }`}
                >
                  <div className="px-4 py-3 space-y-2.5">
                    <div className="flex items-start justify-between gap-3">
                      <div className="min-w-0">
                        <div className="flex items-center gap-2 flex-wrap">
                          <span
                            className={`inline-flex items-center gap-1.5 px-2 py-0.5 rounded text-[11px] font-medium border ${meta.cls}`}
                          >
                            <Icon
                              className={`w-3 h-3 ${job.status === 'running' ? 'animate-spin' : ''}`}
                            />
                            {meta.label}
                          </span>
                          <span className="font-mono-num text-[12.5px] font-semibold text-[#edf0f4]">
                            {job.kind}
                          </span>
                          <span className="font-mono-num text-[12px] text-[#8aa8c9]">
                            {job.target}
                          </span>
                          <span className="font-mono-num text-[11px] text-[#626b7a]">
                            #{job.id}
                          </span>
                        </div>
                        <p className="mt-1.5 text-[12.5px] text-[#c7cdd8] break-words">
                          {job.message || '—'}
                        </p>
                      </div>

                      <div className="text-right shrink-0 space-y-1">
                        <div className="font-mono-num text-[11px] text-[#7c8594]">
                          {formatTimeShort(job.created_at)}
                        </div>
                        {job.progress != null && (
                          <div className="font-mono-num text-[11px] text-[#98a0ae]">
                            {job.progress}%
                          </div>
                        )}
                      </div>
                    </div>

                    {job.status === 'needs_human' && (
                      <div className="rounded-lg bg-[#e5a03b]/12 border border-[#e5a03b]/35 px-3 py-2 flex items-center gap-2 text-[12px] text-[#f4c06c]">
                        <AlertTriangle className="w-4 h-4 shrink-0 text-[#e5a03b]" />
                        <span>
                          Требуется действие в окне браузера (CAPTCHA / проверка безопасности).
                          Завершите проверку в открытом окне AliasMode.
                        </span>
                      </div>
                    )}

                    {isRunning && (
                      <div className="h-1.5 rounded-full bg-white/[0.07] overflow-hidden">
                        <div
                          className="h-full rounded-full bg-[#6e8eb2] transition-all duration-300"
                          style={{ width: `${Math.max(5, job.progress ?? 10)}%` }}
                        />
                      </div>
                    )}

                    {job.logs && job.logs.length > 0 && (
                      <div>
                        <button
                          type="button"
                          onClick={() => toggleJobLog(job.id)}
                          className="inline-flex items-center gap-1 text-[11.5px] text-[#8a93a2] hover:text-[#e6e8ec] transition-colors"
                        >
                          {expanded ? (
                            <ChevronDown className="w-3.5 h-3.5" />
                          ) : (
                            <ChevronRight className="w-3.5 h-3.5" />
                          )}
                          <span>Лог задачи ({job.logs.length})</span>
                        </button>

                        {expanded && (
                          <div className="mt-2 rounded-lg bg-[#0b0c0f] border border-white/[0.07] p-2.5 max-h-[200px] overflow-y-auto space-y-1 font-mono-num text-[11px]">
                            {job.logs.map((entry, idx) => (
                              <div key={`${entry.ts}-${idx}`} className="flex gap-2 leading-snug">
                                <span className="text-[#596272] shrink-0">
                                  {formatTimeShort(entry.ts)}
                                </span>
                                <span className="text-[#c7cdd8] break-all">{entry.text}</span>
                              </div>
                            ))}
                          </div>
                        )}
                      </div>
                    )}
                  </div>
                </div>
              );
            })
          )}
        </div>
      )}

      {/* Tab 2: Blacklist */}
      {activeTab === 'blacklist' && (
        <div className="space-y-3.5">
          <form
            onSubmit={handleAddBlacklist}
            className="rounded-xl bg-[#111318] border border-white/[0.07] p-3.5 flex flex-wrap items-end gap-2.5"
          >
            <div className="flex-1 min-w-[220px]">
              <label className="block text-[11px] text-[#8a93a2] mb-1">Email</label>
              <input
                type="email"
                required
                value={blEmail}
                onChange={(e) => setBlEmail(e.target.value)}
                placeholder="banned@example.com"
                className="w-full h-8 px-2.5 rounded-lg bg-[#0b0c0f] border border-white/[0.1] text-[12.5px] text-[#e6e8ec] placeholder:text-[#555e6d]"
              />
            </div>
            <div className="w-[200px]">
              <label className="block text-[11px] text-[#8a93a2] mb-1">Причина</label>
              <input
                type="text"
                value={blReason}
                onChange={(e) => setBlReason(e.target.value)}
                placeholder="deactivated"
                className="w-full h-8 px-2.5 rounded-lg bg-[#0b0c0f] border border-white/[0.1] text-[12.5px] text-[#e6e8ec]"
              />
            </div>
            <button
              type="submit"
              disabled={blBusy || !blEmail.trim()}
              className="h-8 px-3.5 rounded-lg bg-[#232b37] hover:bg-[#2a3444] border border-[#6e8eb2]/40 text-[12px] font-medium text-[#edf2f8] flex items-center gap-1.5 disabled:opacity-45"
            >
              <Plus className="w-3.5 h-3.5" />
              <span>Добавить в ЧС</span>
            </button>
          </form>

          <div className="rounded-xl bg-[#111318] border border-white/[0.07] overflow-hidden">
            {blacklist.length === 0 ? (
              <div className="py-10 px-6 text-center text-[12.5px] text-[#7c8594]">
                Чёрный список пуст.
              </div>
            ) : (
              <table className="w-full text-left border-collapse text-[12px]">
                <thead className="bg-[#151820] border-b border-white/[0.07] text-[10.5px] uppercase tracking-[0.05em] text-[#7c8594]">
                  <tr>
                    <th className="py-2.5 px-4 font-medium">Email</th>
                    <th className="py-2.5 px-4 font-medium">Причина</th>
                    <th className="py-2.5 px-4 font-medium">Добавлен</th>
                    <th className="py-2.5 px-4 font-medium text-right">Действие</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-white/[0.05]">
                  {blacklist.map((item) => (
                    <tr key={item.id} className="hover:bg-white/[0.025]">
                      <td className="py-2.5 px-4 font-mono-num text-[#e6e8ec]">{item.email}</td>
                      <td className="py-2.5 px-4">
                        <span className="px-2 py-0.5 rounded bg-[#e55b5b]/12 border border-[#e55b5b]/25 text-[#f07575] text-[11px]">
                          {item.reason}
                        </span>
                      </td>
                      <td className="py-2.5 px-4 font-mono-num text-[11.5px] text-[#7c8594]">
                        {formatDateTimeShort(item.created_at)}
                      </td>
                      <td className="py-2.5 px-4 text-right">
                        <button
                          type="button"
                          onClick={() => void handleRemoveBlacklist(item.email)}
                          className="h-7 px-2.5 rounded-lg text-[11.5px] text-[#98a0ae] hover:text-[#f07575] hover:bg-[#e55b5b]/10 inline-flex items-center gap-1 transition-colors"
                        >
                          <Trash2 className="w-3.5 h-3.5" />
                          <span>Убрать</span>
                        </button>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </div>
        </div>
      )}

      {/* Tab 3: Audit Events */}
      {activeTab === 'events' && (
        <div className="space-y-3">
          <div className="flex items-center gap-2.5">
            <label className="text-[12px] text-[#8a93a2]">Фильтр по алиасу:</label>
            <select
              value={eventsAliasFilter}
              onChange={(e) => onEventsAliasFilterChange(e.target.value)}
              className="h-8 px-2.5 rounded-lg bg-[#111318] border border-white/[0.1] text-[12px] text-[#e6e8ec]"
            >
              <option value="">Все аккаунты</option>
              {accounts.map((a) => (
                <option key={a.alias} value={a.alias}>
                  {a.alias} ({a.email})
                </option>
              ))}
            </select>
          </div>

          <div className="rounded-xl bg-[#111318] border border-white/[0.07] overflow-hidden">
            {events.length === 0 ? (
              <div className="py-10 px-6 text-center text-[12.5px] text-[#7c8594]">
                Записей в журнале нет.
              </div>
            ) : (
              <div className="overflow-x-auto">
                <table className="w-full text-left border-collapse text-[12px]">
                  <thead className="bg-[#151820] border-b border-white/[0.07] text-[10.5px] uppercase tracking-[0.05em] text-[#7c8594]">
                    <tr>
                      <th className="py-2 px-3.5 font-medium">Время</th>
                      <th className="py-2 px-3.5 font-medium">Аккаунт</th>
                      <th className="py-2 px-3.5 font-medium">Событие</th>
                      <th className="py-2 px-3.5 font-medium">Статус</th>
                      <th className="py-2 px-3.5 font-medium">Детали</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-white/[0.05]">
                    {events.map((ev) => (
                      <tr key={ev.id} className="hover:bg-white/[0.02]">
                        <td className="py-2 px-3.5 whitespace-nowrap font-mono-num text-[11px] text-[#7c8594]">
                          {formatDateTimeShort(ev.created_at)}
                        </td>
                        <td className="py-2 px-3.5 whitespace-nowrap font-mono-num text-[#dce0e8]">
                          {ev.alias || '—'}
                        </td>
                        <td className="py-2 px-3.5 whitespace-nowrap font-mono-num text-[#9bc0e6]">
                          {ev.event_type}
                        </td>
                        <td className="py-2 px-3.5 whitespace-nowrap">
                          <span
                            className={`px-1.5 py-0.5 rounded text-[10.5px] font-medium ${
                              ev.status === 'ok' || ev.status === 'healthy'
                                ? 'bg-[#22c58b]/12 text-[#34d399]'
                                : ev.status === 'error' || ev.status === 'jailed_403'
                                  ? 'bg-[#e55b5b]/14 text-[#f07575]'
                                  : 'bg-[#e5a03b]/14 text-[#f0b454]'
                            }`}
                          >
                            {ev.status}
                          </span>
                        </td>
                        <td className="py-2 px-3.5 font-mono-num text-[11px] text-[#8a93a2] max-w-[360px] truncate">
                          {ev.details ? JSON.stringify(ev.details) : '—'}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </div>
        </div>
      )}
    </div>
  );
}
