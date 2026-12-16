import { useEffect, useMemo, useState } from 'react';
import { Globe, Unlink, X } from 'lucide-react';
import { api, formatLatencyMs } from '../../api';
import type { AccountItem, ProxyInfo } from '../../types';

interface Props {
  mode:
    | { kind: 'for_account'; account: AccountItem }
    | { kind: 'for_proxy'; proxy: ProxyInfo }
    | null;
  accounts: AccountItem[];
  proxies: ProxyInfo[];
  onClose: () => void;
  onSuccess: () => void;
  onNotify: (tone: 'success' | 'info' | 'warning' | 'error', title: string, description?: string) => void;
}

export function AssignProxyModal({
  mode,
  accounts,
  proxies,
  onClose,
  onSuccess,
  onNotify,
}: Props) {
  const [selectedProxyId, setSelectedProxyId] = useState<string>('');
  const [customProxy, setCustomProxy] = useState('');
  const [selectedAlias, setSelectedAlias] = useState<string>('');
  const [force, setForce] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const freeProxies = useMemo(() => {
    const currentId = mode?.kind === 'for_account' ? mode.account.proxy_id : null;
    return proxies.filter(
      (p) => (!p.assigned_alias || p.id === currentId) && (force || !['dead', 'burned'].includes(p.verdict))
    );
  }, [proxies, mode, force]);

  useEffect(() => {
    if (!mode) return;
    setError(null);
    setCustomProxy('');
    setForce(false);
    if (mode.kind === 'for_account') {
      const firstFree = proxies.find(
        (p) => !p.assigned_alias && (p.verdict === 'good' || p.verdict === 'warn')
      );
      setSelectedProxyId(firstFree ? String(firstFree.id) : '');
    } else {
      const firstAcc = accounts.find((a) => a.status !== 'deactivated') ?? accounts[0];
      setSelectedAlias(firstAcc ? firstAcc.alias : '');
    }
  }, [mode, proxies, accounts]);

  useEffect(() => {
    if (!mode) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape' && !busy) onClose();
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [mode, busy, onClose]);

  if (!mode) return null;

  const handleSubmit = async () => {
    setBusy(true);
    setError(null);
    try {
      if (mode.kind === 'for_account') {
        const payload = customProxy.trim()
          ? { proxy: customProxy.trim(), force }
          : { proxy_id: selectedProxyId ? Number(selectedProxyId) : null, force };
        const res = await api.setAccountProxy(mode.account.alias, payload);
        onNotify(
          res.warning ? 'warning' : 'success',
          `Прокси для ${mode.account.alias} обновлена`,
          res.warning || res.proxy?.proxy || 'Прокси отвязана'
        );
      } else {
        if (!selectedAlias) {
          setError('Выберите аккаунт для привязки');
          setBusy(false);
          return;
        }
        const res = await api.setAccountProxy(selectedAlias, {
          proxy_id: mode.proxy.id,
          force: force || mode.proxy.verdict === 'dead' || mode.proxy.verdict === 'burned',
        });
        onNotify(
          res.warning ? 'warning' : 'success',
          `Прокси #${mode.proxy.id} привязана к ${selectedAlias}`,
          res.warning || mode.proxy.proxy
        );
      }
      onSuccess();
      onClose();
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Ошибка привязки прокси');
    } finally {
      setBusy(false);
    }
  };

  const handleUnbind = async () => {
    if (mode.kind !== 'for_account') return;
    setBusy(true);
    setError(null);
    try {
      await api.setAccountProxy(mode.account.alias, { proxy_id: null });
      onNotify('info', `Прокси отвязана от ${mode.account.alias}`);
      onSuccess();
      onClose();
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Не удалось отвязать прокси');
    } finally {
      setBusy(false);
    }
  };

  return (
    <div
      className="fixed inset-0 z-50 bg-black/65 backdrop-blur-[2px] flex items-center justify-center p-4"
      onMouseDown={(e) => {
        if (e.target === e.currentTarget && !busy) onClose();
      }}
    >
      <div className="animate-modal w-full max-w-[460px] rounded-xl bg-[#111318] border border-white/[0.1] shadow-[0_24px_64px_rgba(0,0,0,0.72)] overflow-hidden">
        <div className="px-5 py-3.5 border-b border-white/[0.07] flex items-center justify-between">
          <div className="flex items-center gap-2.5 min-w-0">
            <div className="w-7 h-7 rounded-lg bg-[#171a21] border border-white/[0.08] flex items-center justify-center">
              <Globe className="w-3.5 h-3.5 text-[#8aa8c9]" />
            </div>
            <div className="min-w-0">
              <h3 className="text-[13.5px] font-semibold text-[#edf0f4]">
                {mode.kind === 'for_account'
                  ? `Сменить прокси · ${mode.account.alias}`
                  : `Привязать прокси #${mode.proxy.id}`}
              </h3>
              <p className="text-[11px] text-[#7c8594] truncate font-mono-num">
                {mode.kind === 'for_account'
                  ? mode.account.proxy || 'Прокси не назначена'
                  : `${mode.proxy.country_flag} ${mode.proxy.proxy}`}
              </p>
            </div>
          </div>
          <button
            type="button"
            disabled={busy}
            onClick={onClose}
            className="text-[#626b7a] hover:text-[#e6e8ec] p-1 rounded-md transition-colors"
            aria-label="Закрыть"
          >
            <X className="w-4 h-4" />
          </button>
        </div>

        <div className="p-5 space-y-4">
          {error && (
            <div className="rounded-lg bg-[#e55b5b]/10 border border-[#e55b5b]/30 px-3 py-2 text-[12px] text-[#f38d8d]">
              {error}
            </div>
          )}

          {mode.kind === 'for_account' ? (
            <>
              <div>
                <label className="block text-[11.5px] font-medium text-[#b4bcc8] mb-1.5">
                  Выбрать свободную прокси из пула
                </label>
                <select
                  value={selectedProxyId}
                  onChange={(e) => {
                    setSelectedProxyId(e.target.value);
                    if (e.target.value) setCustomProxy('');
                  }}
                  className="w-full h-9 px-2.5 rounded-lg bg-[#0b0c0f] border border-white/[0.1] text-[12.5px] text-[#e6e8ec]"
                >
                  <option value="">— Не выбрано —</option>
                  {freeProxies.map((p) => (
                    <option key={p.id} value={p.id}>
                      #{p.id} {p.country_flag} {p.country || '??'} · {p.host}:{p.port} ·{' '}
                      {p.verdict} ({formatLatencyMs(p.openai_latency_ms)})
                    </option>
                  ))}
                </select>
                {freeProxies.length === 0 && (
                  <p className="mt-1 text-[11px] text-[#e5a03b]">
                    Нет свободных good/warn прокси. Импортируйте или вставьте строку ниже.
                  </p>
                )}
              </div>

              <div>
                <label className="block text-[11.5px] font-medium text-[#b4bcc8] mb-1.5">
                  Или вставить новую строку прокси
                </label>
                <input
                  type="text"
                  value={customProxy}
                  onChange={(e) => {
                    setCustomProxy(e.target.value);
                    if (e.target.value.trim()) setSelectedProxyId('');
                  }}
                  placeholder="http://user:pass@host:port или host:port:user:pass"
                  className="w-full h-9 px-3 rounded-lg bg-[#0b0c0f] border border-white/[0.1] font-mono-num text-[12px] text-[#e6e8ec] placeholder:text-[#555e6d]"
                />
              </div>

              <label className="flex items-center gap-2 text-[12px] text-[#98a0ae] cursor-pointer">
                <input
                  type="checkbox"
                  checked={force}
                  onChange={(e) => setForce(e.target.checked)}
                  className="accent-[#6e8eb2]"
                />
                <span>Показать и разрешить burned/dead прокси (force)</span>
              </label>
            </>
          ) : (
            <div>
              <label className="block text-[11.5px] font-medium text-[#b4bcc8] mb-1.5">
                Выберите целевой аккаунт
              </label>
              <select
                value={selectedAlias}
                onChange={(e) => setSelectedAlias(e.target.value)}
                className="w-full h-9 px-2.5 rounded-lg bg-[#0b0c0f] border border-white/[0.1] text-[12.5px] text-[#e6e8ec]"
              >
                {accounts.map((acc) => (
                  <option key={acc.alias} value={acc.alias}>
                    {acc.alias} ({acc.email}) — {acc.status}
                    {acc.proxy ? ' [есть прокси]' : ' [без прокси]'}
                  </option>
                ))}
              </select>
              <p className="mt-1.5 text-[11px] text-[#7c8594]">
                Также обновится профиль AliasMode и встроенный роутер (если аккаунт активен).
              </p>
            </div>
          )}
        </div>

        <div className="px-5 py-3.5 bg-[#0e1015] border-t border-white/[0.07] flex items-center justify-between gap-2">
          <div>
            {mode.kind === 'for_account' && mode.account.proxy_id && (
              <button
                type="button"
                disabled={busy}
                onClick={handleUnbind}
                className="h-8 px-2.5 rounded-lg text-[12px] text-[#e57373] hover:bg-[#e55b5b]/10 flex items-center gap-1.5 transition-colors"
              >
                <Unlink className="w-3.5 h-3.5" />
                <span>Отвязать</span>
              </button>
            )}
          </div>
          <div className="flex items-center gap-2">
            <button
              type="button"
              disabled={busy}
              onClick={onClose}
              className="h-8 px-3.5 rounded-lg bg-[#171a21] hover:bg-[#1e222b] border border-white/[0.08] text-[12.5px] text-[#c7cdd8]"
            >
              Отмена
            </button>
            <button
              type="button"
              disabled={
                busy ||
                (mode.kind === 'for_account' && !selectedProxyId && !customProxy.trim()) ||
                (mode.kind === 'for_proxy' && !selectedAlias)
              }
              onClick={handleSubmit}
              className="h-8 px-4 rounded-lg bg-[#232b37] hover:bg-[#2a3444] border border-[#6e8eb2]/40 text-[12.5px] font-medium text-[#edf2f8] disabled:opacity-45 transition-colors"
            >
              {busy ? 'Сохранение...' : 'Применить'}
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}
