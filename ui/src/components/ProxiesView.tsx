import { useMemo, useState } from 'react';
import {
  Link2,
  Loader2,
  Radar,
  Upload,
  X,
} from 'lucide-react';
import { api, formatLatencyMs } from '../api';
import type { JobRecord, ProxyInfo } from '../types';

type ProxyFilter = 'all' | 'free' | 'good' | 'warn' | 'burned' | 'dead' | 'unchecked';

interface Props {
  proxies: ProxyInfo[];
  searchQuery: string;
  activeScanJob: JobRecord | null;
  onRefresh: () => void;
  onAssignProxy: (proxy: ProxyInfo) => void;
  onJobStarted: (job: JobRecord) => void;
  onNotify: (tone: 'success' | 'info' | 'warning' | 'error', title: string, description?: string) => void;
}

const VERDICT_STYLE: Record<string, string> = {
  good: 'bg-[#22c58b]/12 text-[#34d399] border-[#22c58b]/25',
  warn: 'bg-[#e5a03b]/14 text-[#f0b454] border-[#e5a03b]/30',
  burned: 'bg-[#e55b5b]/14 text-[#f07575] border-[#e55b5b]/30',
  dead: 'bg-[#e55b5b]/12 text-[#d97070] border-[#e55b5b]/25',
  unchecked: 'bg-white/[0.06] text-[#98a0ae] border-white/[0.1]',
};

export function ProxiesView({
  proxies,
  searchQuery,
  activeScanJob,
  onRefresh,
  onAssignProxy,
  onJobStarted,
  onNotify,
}: Props) {
  const [filter, setFilter] = useState<ProxyFilter>('all');
  const [importOpen, setImportOpen] = useState(false);
  const [proxiesText, setProxiesText] = useState('');
  const [importing, setImporting] = useState(false);
  const [pruneBad, setPruneBad] = useState(false);
  const [startingScan, setStartingScan] = useState(false);

  const counts = useMemo(() => {
    return {
      all: proxies.length,
      free: proxies.filter((p) => !p.assigned_alias).length,
      good: proxies.filter((p) => p.verdict === 'good').length,
      warn: proxies.filter((p) => p.verdict === 'warn').length,
      burned: proxies.filter((p) => p.verdict === 'burned').length,
      dead: proxies.filter((p) => p.verdict === 'dead').length,
      unchecked: proxies.filter((p) => p.verdict === 'unchecked').length,
    };
  }, [proxies]);

  const filtered = useMemo(() => {
    const q = searchQuery.trim().toLowerCase();
    return proxies.filter((p) => {
      if (filter === 'free' && p.assigned_alias) return false;
      if (filter !== 'all' && filter !== 'free' && p.verdict !== filter) return false;
      if (!q) return true;
      return (
        p.host.toLowerCase().includes(q) ||
        p.proxy.toLowerCase().includes(q) ||
        (p.exit_ip?.toLowerCase().includes(q) ?? false) ||
        (p.country?.toLowerCase().includes(q) ?? false) ||
        (p.assigned_alias?.toLowerCase().includes(q) ?? false) ||
        (p.timezone?.toLowerCase().includes(q) ?? false)
      );
    });
  }, [proxies, filter, searchQuery]);

  const handleImport = async () => {
    if (!proxiesText.trim()) return;
    setImporting(true);
    try {
      const res = await api.importProxies(proxiesText);
      onNotify(
        res.skipped.length > 0 ? 'warning' : 'success',
        `Импортировано прокси: ${res.imported}`,
        res.skipped.length > 0 ? `Пропущено строк: ${res.skipped.length}` : undefined
      );
      setProxiesText('');
      setImportOpen(false);
      onRefresh();
    } catch (err) {
      onNotify(
        'error',
        'Ошибка импорта прокси',
        err instanceof Error ? err.message : undefined
      );
    } finally {
      setImporting(false);
    }
  };

  const handleScan = async () => {
    setStartingScan(true);
    try {
      const res = await api.scanProxies({ prune_bad: pruneBad });
      onJobStarted(res.job);
      onNotify('info', 'Сканирование пула запущено', res.job.message);
    } catch (err) {
      onNotify(
        'error',
        'Не удалось запустить сканирование',
        err instanceof Error ? err.message : undefined
      );
    } finally {
      setStartingScan(false);
    }
  };

  const pills: Array<{ id: ProxyFilter; label: string; count: number }> = [
    { id: 'all', label: 'Все', count: counts.all },
    { id: 'free', label: 'Свободные', count: counts.free },
    { id: 'good', label: 'good', count: counts.good },
    { id: 'warn', label: 'warn', count: counts.warn },
    { id: 'burned', label: 'burned', count: counts.burned },
    { id: 'dead', label: 'dead', count: counts.dead },
    { id: 'unchecked', label: 'unchecked', count: counts.unchecked },
  ];

  const isScanning = Boolean(
    activeScanJob && (activeScanJob.status === 'queued' || activeScanJob.status === 'running')
  );

  return (
    <div className="space-y-3.5">
      {/* Toolbar */}
      <div className="flex items-center justify-between gap-3 flex-wrap">
        <div className="flex items-center gap-1.5 flex-wrap">
          {pills.map((pill) => {
            const active = filter === pill.id;
            return (
              <button
                key={pill.id}
                type="button"
                onClick={() => setFilter(pill.id)}
                className={`h-7 px-2.5 rounded-lg text-[12px] font-medium flex items-center gap-1.5 border transition-colors ${
                  active
                    ? 'bg-[#171a21] border-[#6e8eb2]/45 text-[#eef0f4]'
                    : 'bg-transparent border-white/[0.06] text-[#8a93a2] hover:text-[#dce0e8] hover:bg-white/[0.03]'
                }`}
              >
                <span>{pill.label}</span>
                <span className="font-mono-num text-[10.5px] text-[#6e7787]">{pill.count}</span>
              </button>
            );
          })}
        </div>

        <div className="flex items-center gap-2 flex-wrap">
          <label className="h-8 flex items-center gap-1.5 text-[11.5px] text-[#98a0ae] cursor-pointer px-2.5 rounded-lg bg-[#111318] border border-white/[0.07]">
            <input
              type="checkbox"
              checked={pruneBad}
              onChange={(e) => setPruneBad(e.target.checked)}
              className="accent-[#e55b5b]"
            />
            <span>Удалить dead/burned</span>
          </label>

          <button
            type="button"
            onClick={() => setImportOpen((v) => !v)}
            className={`h-8 px-3 rounded-lg text-[12px] font-medium flex items-center gap-1.5 border transition-colors ${
              importOpen
                ? 'bg-[#1d2531] border-[#6e8eb2]/50 text-[#edf2f8]'
                : 'bg-[#171a21] hover:bg-[#1f242e] border-white/[0.09] text-[#d6dce6]'
            }`}
          >
            <Upload className="w-3.5 h-3.5 text-[#8aa8c9]" />
            <span>Импорт прокси</span>
          </button>

          <button
            type="button"
            disabled={startingScan || isScanning || proxies.length === 0}
            onClick={handleScan}
            className="h-8 px-3 rounded-lg bg-[#1c2632] hover:bg-[#243140] border border-[#6e8eb2]/40 text-[#edf2f8] text-[12px] font-medium flex items-center gap-1.5 disabled:opacity-45 transition-colors"
          >
            {isScanning || startingScan ? (
              <Loader2 className="w-3.5 h-3.5 animate-spin text-[#8aa8c9]" />
            ) : (
              <Radar className="w-3.5 h-3.5 text-[#8aa8c9]" />
            )}
            <span>{isScanning ? 'Сканирование...' : 'Просканировать пул'}</span>
          </button>
        </div>
      </div>

      {/* Live Scan Progress Banner */}
      {isScanning && activeScanJob && (
        <div className="rounded-xl bg-[#111318] border border-[#6e8eb2]/35 px-4 py-3 space-y-2">
          <div className="flex items-center justify-between gap-2 text-[12px]">
            <span className="flex items-center gap-2 text-[#e6e8ec] font-medium">
              <Loader2 className="w-3.5 h-3.5 animate-spin text-[#8aa8c9]" />
              <span>{activeScanJob.message || 'Проверка прокси...'}</span>
            </span>
            <span className="font-mono-num text-[#98a0ae]">
              {activeScanJob.progress ?? 0}%
            </span>
          </div>
          <div className="h-1.5 rounded-full bg-white/[0.07] overflow-hidden">
            <div
              className="h-full rounded-full bg-[#6e8eb2] transition-all duration-300"
              style={{ width: `${activeScanJob.progress ?? 5}%` }}
            />
          </div>
        </div>
      )}

      {/* Inline Import Panel */}
      {importOpen && (
        <div className="animate-modal rounded-xl bg-[#111318] border border-white/[0.1] p-4 space-y-3">
          <div className="flex items-center justify-between">
            <div>
              <h3 className="text-[13px] font-semibold text-[#edf0f4]">Импорт HTTP-прокси</h3>
              <p className="text-[11.5px] text-[#7c8594]">
                По одной строке: <span className="font-mono-num">http://user:pass@host:port</span>,{' '}
                <span className="font-mono-num">host:port:user:pass</span> или{' '}
                <span className="font-mono-num">user:pass@host:port</span>
              </p>
            </div>
            <button
              type="button"
              onClick={() => setImportOpen(false)}
              className="text-[#626b7a] hover:text-[#e6e8ec] p-1"
            >
              <X className="w-4 h-4" />
            </button>
          </div>
          <textarea
            rows={4}
            value={proxiesText}
            onChange={(e) => setProxiesText(e.target.value)}
            placeholder={'http://user:pass@203.0.113.10:8080\n198.51.100.22:8000:login:password'}
            className="w-full p-2.5 rounded-lg bg-[#0b0c0f] border border-white/[0.1] font-mono-num text-[12px] text-[#e6e8ec] placeholder:text-[#4d5564] resize-y"
          />
          <div className="flex items-center justify-end gap-2">
            <button
              type="button"
              onClick={() => setImportOpen(false)}
              className="h-8 px-3 rounded-lg bg-[#171a21] border border-white/[0.08] text-[12px] text-[#c7cdd8]"
            >
              Отмена
            </button>
            <button
              type="button"
              disabled={importing || !proxiesText.trim()}
              onClick={handleImport}
              className="h-8 px-3.5 rounded-lg bg-[#1d2c27] hover:bg-[#233830] border border-[#22c58b]/40 text-[12px] font-medium text-[#d8f7ea] disabled:opacity-45"
            >
              {importing ? 'Импорт...' : 'Загрузить в пул'}
            </button>
          </div>
        </div>
      )}

      {/* Table */}
      <div className="rounded-xl bg-[#111318] border border-white/[0.07] overflow-hidden">
        {filtered.length === 0 ? (
          <div className="py-12 px-6 text-center text-[12.5px] text-[#7c8594]">
            {proxies.length === 0
              ? 'Пул прокси пуст. Нажмите «Импорт прокси», чтобы добавить список.'
              : 'Нет прокси, подходящих под выбранный фильтр.'}
          </div>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-left border-collapse text-[12px]">
              <thead className="bg-[#151820] border-b border-white/[0.07] text-[10.5px] uppercase tracking-[0.05em] text-[#7c8594]">
                <tr>
                  <th className="py-2.5 px-3.5 font-medium">Гео / Timezone</th>
                  <th className="py-2.5 px-3.5 font-medium">Прокси / Exit IP</th>
                  <th className="py-2.5 px-3.5 font-medium">Вердикт</th>
                  <th className="py-2.5 px-3.5 font-medium text-right">OpenAI Ping</th>
                  <th className="py-2.5 px-3.5 font-medium">Привязка</th>
                  <th className="py-2.5 px-3.5 font-medium text-right">Действие</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-white/[0.05]">
                {filtered.map((p) => {
                  const vStyle =
                    VERDICT_STYLE[p.verdict] ?? 'bg-white/[0.06] text-[#98a0ae] border-white/[0.1]';
                  return (
                    <tr key={p.id} className="hover:bg-white/[0.025] transition-colors">
                      <td className="py-2.5 px-3.5 whitespace-nowrap">
                        <div className="flex items-center gap-2">
                          <span className="text-[15px] leading-none">{p.country_flag}</span>
                          <div>
                            <div className="font-medium text-[#e6e8ec] flex items-center gap-1.5">
                              <span className="font-mono-num">{p.country || '—'}</span>
                              {p.is_hosting && (
                                <span className="px-1 py-[1px] rounded text-[9.5px] bg-[#e5a03b]/14 text-[#f0b454]">
                                  DC
                                </span>
                              )}
                            </div>
                            {p.timezone ? (
                              <div className="text-[11px] text-[#7c8594]">{p.timezone}</div>
                            ) : (
                              <div className="text-[11px] text-[#5c6574]">Не определено</div>
                            )}
                          </div>
                        </div>
                      </td>

                      <td className="py-2.5 px-3.5">
                        <div className="font-mono-num text-[#dce0e8]">{p.proxy}</div>
                        <div className="font-mono-num text-[11px] text-[#7c8594]">
                          exit: {p.exit_ip || '—'} · #{p.id}
                        </div>
                      </td>

                      <td className="py-2.5 px-3.5">
                        <div className="flex items-center gap-2">
                          <span
                            className={`inline-flex px-1.5 py-0.5 rounded text-[10.5px] font-medium border ${vStyle}`}
                          >
                            {p.verdict}
                          </span>
                        </div>
                        {p.verdict_reason && (
                          <div className="mt-0.5 text-[11px] text-[#7c8594] truncate max-w-[210px]">
                            {p.verdict_reason}
                          </div>
                        )}
                      </td>

                      <td className="py-2.5 px-3.5 text-right whitespace-nowrap font-mono-num">
                        <span
                          className={
                            p.openai_latency_ms == null
                              ? 'text-[#626b7a]'
                              : p.openai_latency_ms > 1800
                                ? 'text-[#f0b454]'
                                : 'text-[#cfd5df]'
                          }
                        >
                          {formatLatencyMs(p.openai_latency_ms)}
                        </span>
                      </td>

                      <td className="py-2.5 px-3.5 whitespace-nowrap">
                        {p.assigned_alias ? (
                          <span className="inline-flex px-2 py-0.5 rounded-md bg-[#171a21] border border-white/[0.09] font-mono-num text-[11.5px] text-[#e6e8ec]">
                            {p.assigned_alias}
                          </span>
                        ) : p.verdict === 'burned' || p.verdict === 'dead' ? (
                          <span className="text-[11.5px] text-[#d97070]/80">Недоступна</span>
                        ) : (
                          <span className="text-[11.5px] text-[#34d399]">Свободна</span>
                        )}
                      </td>

                      <td className="py-2.5 px-3.5 text-right whitespace-nowrap">
                        {!p.assigned_alias ? (
                          p.verdict === 'burned' || p.verdict === 'dead' ? (
                            <span
                              className="text-[11px] text-[#5c6574]"
                              title={`Прокси со статусом ${p.verdict} заблокирована (fail-closed)`}
                            >
                              Отбракована
                            </span>
                          ) : (
                            <button
                              type="button"
                              onClick={() => onAssignProxy(p)}
                              className="h-7 px-2.5 rounded-lg bg-[#171a21] hover:bg-[#1f242e] border border-white/[0.08] text-[11.5px] text-[#cfd5df] inline-flex items-center gap-1.5 transition-colors"
                            >
                              <Link2 className="w-3 h-3 text-[#8aa8c9]" />
                              <span>Привязать к акк...</span>
                            </button>
                          )
                        ) : (
                          <span className="text-[11px] text-[#5c6574]">Занята</span>
                        )}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </div>
    </div>
  );
}
