import { useEffect, useState } from 'react';
import { Check, Tag, X } from 'lucide-react';
import { api } from '../../api';
import type { AccountItem } from '../../types';

const PURCHASE_PRESETS = ['FunPay', 'Plati', 'Личный', 'Аренда', 'Саморег'];

interface Props {
  account: AccountItem | null;
  onClose: () => void;
  onSaved: (updated: AccountItem) => void;
  onNotify: (tone: 'success' | 'info' | 'warning' | 'error', title: string, description?: string) => void;
}

export function AccountMetaModal({ account, onClose, onSaved, onNotify }: Props) {
  const [purchaseInfo, setPurchaseInfo] = useState('');
  const [notes, setNotes] = useState('');
  const [autoSwitchEnabled, setAutoSwitchEnabled] = useState(true);
  const [postJail, setPostJail] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!account) return;
    setPurchaseInfo(account.purchase_info ?? '');
    setNotes(account.notes ?? '');
    setAutoSwitchEnabled(account.auto_switch_enabled !== false);
    setPostJail(Boolean(account.post_jail));
    setError(null);
  }, [account]);

  useEffect(() => {
    if (!account) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape' && !saving) onClose();
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [account, saving, onClose]);

  if (!account) return null;

  const applyPreset = (preset: string) => {
    const trimmed = purchaseInfo.trim();
    if (!trimmed) {
      setPurchaseInfo(`${preset} · `);
      return;
    }
    if (trimmed.toLowerCase().startsWith(preset.toLowerCase())) {
      return;
    }
    setPurchaseInfo(`${preset} · ${trimmed}`);
  };

  const handleSave = async () => {
    setSaving(true);
    setError(null);
    try {
      const res = await api.updateAccount(account.alias, {
        purchase_info: purchaseInfo.trim() || null,
        notes: notes.trim() || null,
        auto_switch_enabled: autoSwitchEnabled,
        post_jail: postJail,
      });
      onSaved(res.account);
      onNotify('success', `Сохранено для ${account.alias}`);
      onClose();
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Не удалось сохранить');
    } finally {
      setSaving(false);
    }
  };

  return (
    <div
      className="fixed inset-0 z-50 bg-black/70 backdrop-blur-[2px] flex items-center justify-center p-4"
      onMouseDown={(e) => {
        if (e.target === e.currentTarget && !saving) onClose();
      }}
    >
      <div className="animate-modal w-full max-w-[460px] rounded-xl bg-[#111318] border border-white/[0.1] shadow-[0_24px_72px_rgba(0,0,0,0.75)] overflow-hidden">
        <div className="px-5 py-3.5 border-b border-white/[0.07] flex items-center justify-between gap-3">
          <div className="flex items-center gap-2 min-w-0">
            <Tag className="w-3.5 h-3.5 text-[#8aa8c9] shrink-0" />
            <h3 className="text-[13.5px] font-semibold text-[#edf0f4] truncate">
              Цена и заметка · <span className="font-mono-num text-[#9bc0e6]">{account.alias}</span>
            </h3>
          </div>
          <button
            type="button"
            disabled={saving}
            onClick={onClose}
            className="text-[#626b7a] hover:text-[#e6e8ec] p-1 rounded-md transition-colors"
            aria-label="Закрыть"
          >
            <X className="w-4 h-4" />
          </button>
        </div>

        <form
          onSubmit={(e) => {
            e.preventDefault();
            void handleSave();
          }}
          className="px-5 py-4 space-y-3.5"
        >
          {error && (
            <div className="rounded-lg bg-[#e55b5b]/12 border border-[#e55b5b]/35 px-3 py-2 text-[12px] text-[#f59c9c]">
              {error}
            </div>
          )}

          <div>
            <label className="block text-[11.5px] text-[#98a0ae] mb-1.5">
              Цена / способ покупки
            </label>
            <input
              type="text"
              maxLength={120}
              autoFocus
              value={purchaseInfo}
              onChange={(e) => setPurchaseInfo(e.target.value)}
              placeholder="Напр.: FunPay · 200₽ или Личный · $20"
              className="w-full h-9 px-3 rounded-lg bg-[#0b0c0f] border border-white/[0.1] text-[12.5px] text-[#e6e8ec] placeholder:text-[#555e6d] focus:border-[#6e8eb2]/60"
            />
            <div className="mt-1.5 flex items-center gap-1.5 flex-wrap">
              {PURCHASE_PRESETS.map((preset) => (
                <button
                  key={preset}
                  type="button"
                  onClick={() => applyPreset(preset)}
                  className="px-2 py-0.5 rounded-md bg-white/[0.04] hover:bg-white/[0.09] border border-white/[0.07] text-[11px] text-[#9aa3b2] hover:text-[#e6e8ec] transition-colors"
                >
                  {preset}
                </button>
              ))}
              {purchaseInfo && (
                <button
                  type="button"
                  onClick={() => setPurchaseInfo('')}
                  className="px-2 py-0.5 rounded-md text-[11px] text-[#7c8594] hover:text-[#f07575] transition-colors ml-auto"
                >
                  Очистить
                </button>
              )}
            </div>
          </div>

          <div>
            <label className="block text-[11.5px] text-[#98a0ae] mb-1.5">
              Заметка (видно в одну строку на карточке)
            </label>
            <textarea
              rows={3}
              maxLength={1000}
              value={notes}
              onChange={(e) => setNotes(e.target.value)}
              placeholder="Напр.: мало осталось, дешёвый расходник, продлить 25-го..."
              className="w-full p-2.5 rounded-lg bg-[#0b0c0f] border border-white/[0.1] text-[12.5px] text-[#e6e8ec] placeholder:text-[#555e6d] focus:border-[#6e8eb2]/60 resize-y"
            />
          </div>

          <button
            type="button"
            onClick={() => setAutoSwitchEnabled((v) => !v)}
            className="w-full px-3 py-2 rounded-lg bg-[#0b0c0f]/80 hover:bg-[#141820] border border-white/[0.07] flex items-center gap-2.5 text-left transition-colors"
          >
            <span
              className={`w-4 h-4 rounded-[4px] border flex items-center justify-center shrink-0 transition-colors ${
                autoSwitchEnabled
                  ? 'bg-[#22c58b]/20 border-[#22c58b]/60 text-[#34d399]'
                  : 'bg-[#0b0c0f] border-white/[0.2] text-transparent'
              }`}
            >
              <Check className="w-2.5 h-2.5 stroke-[2.75]" />
            </span>
            <div className="min-w-0">
              <div className="text-[12px] font-medium text-[#dce0e8]">
                Участвует в автопереключении (L7 Gateway)
              </div>
              <div className="text-[11px] text-[#7c8594]">
                Снимите галочку, если хотите поберечь этот аккаунт от автоматики
              </div>
            </div>
          </button>

          <button
            type="button"
            onClick={() => setPostJail((v) => !v)}
            className="w-full px-3 py-2 rounded-lg bg-[#0b0c0f]/80 hover:bg-[#141820] border border-white/[0.07] flex items-center gap-2.5 text-left transition-colors"
          >
            <span
              className={`w-4 h-4 rounded-[4px] border flex items-center justify-center shrink-0 transition-colors ${
                postJail
                  ? 'bg-[#e5a03b]/20 border-[#e5a03b]/60 text-[#f0b454]'
                  : 'bg-[#0b0c0f] border-white/[0.2] text-transparent'
              }`}
            >
              <Check className="w-2.5 h-2.5 stroke-[2.75]" />
            </span>
            <div className="min-w-0">
              <div className="text-[12px] font-medium text-[#dce0e8]">
                Метка «После джейла» (2-й приоритет)
              </div>
              <div className="text-[11px] text-[#7c8594]">
                В L7 Gateway используется только после того, как здоровые аккаунты исчерпают квоту
              </div>
            </div>
          </button>

          <div className="pt-1 flex items-center justify-end gap-2">
            <button
              type="button"
              disabled={saving}
              onClick={onClose}
              className="h-8 px-3 rounded-lg bg-white/[0.04] hover:bg-white/[0.08] border border-white/[0.08] text-[12px] text-[#b4bcc9] transition-colors"
            >
              Отмена
            </button>
            <button
              type="submit"
              disabled={saving}
              className="h-8 px-3.5 rounded-lg bg-[#22c58b]/18 hover:bg-[#22c58b]/28 border border-[#22c58b]/40 text-[12px] font-medium text-[#34d399] disabled:opacity-50 transition-colors"
            >
              {saving ? 'Сохраняю...' : 'Сохранить'}
            </button>
          </div>
        </form>
      </div>
    </div>
  );
}
