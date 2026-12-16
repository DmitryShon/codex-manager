import { useEffect, useState } from 'react';
import { AlertTriangle, Trash2, X } from 'lucide-react';

export interface ConfirmDialogState {
  kind: 'switch_force' | 'delete_account';
  alias: string;
  email?: string;
  title: string;
  description: string;
  confirmLabel: string;
  tone: 'warning' | 'danger';
  defaultBlacklist?: boolean;
}

interface Props {
  dialog: ConfirmDialogState | null;
  busy: boolean;
  onClose: () => void;
  onConfirm: (opts: { blacklist?: boolean; reason?: string }) => void;
}

export function ConfirmModal({ dialog, busy, onClose, onConfirm }: Props) {
  const [blacklist, setBlacklist] = useState(false);
  const [reason, setReason] = useState('deactivated');

  useEffect(() => {
    if (dialog) {
      setBlacklist(Boolean(dialog.defaultBlacklist));
      setReason('deactivated');
    }
  }, [dialog]);

  useEffect(() => {
    if (!dialog) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape' && !busy) onClose();
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [dialog, busy, onClose]);

  if (!dialog) return null;

  const isDanger = dialog.tone === 'danger';

  return (
    <div
      className="fixed inset-0 z-50 bg-black/65 backdrop-blur-[2px] flex items-center justify-center p-4"
      onMouseDown={(e) => {
        if (e.target === e.currentTarget && !busy) onClose();
      }}
    >
      <div className="animate-modal w-full max-w-[440px] rounded-xl bg-[#111318] border border-white/[0.1] shadow-[0_24px_64px_rgba(0,0,0,0.7)] overflow-hidden">
        <div className="px-5 py-4 border-b border-white/[0.07] flex items-center justify-between gap-3">
          <div className="flex items-center gap-2.5">
            <div
              className={`w-8 h-8 rounded-lg flex items-center justify-center border ${
                isDanger
                  ? 'bg-[#e55b5b]/12 border-[#e55b5b]/30 text-[#f07575]'
                  : 'bg-[#e5a03b]/12 border-[#e5a03b]/30 text-[#f0b454]'
              }`}
            >
              {isDanger ? <Trash2 className="w-4 h-4" /> : <AlertTriangle className="w-4 h-4" />}
            </div>
            <div>
              <h3 className="text-[14px] font-semibold text-[#eef0f4] leading-tight">
                {dialog.title}
              </h3>
              <p className="text-[11.5px] text-[#7c8594] mt-0.5 font-mono-num">
                {dialog.alias}
                {dialog.email ? ` · ${dialog.email}` : ''}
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

        <div className="px-5 py-4 space-y-3.5">
          <p className="text-[12.5px] text-[#b4bcc8] leading-relaxed whitespace-pre-line">
            {dialog.description}
          </p>

          {dialog.kind === 'delete_account' && (
            <div className="rounded-lg bg-[#171a21] border border-white/[0.07] p-3 space-y-2.5">
              <label className="flex items-center gap-2.5 text-[12.5px] text-[#dce0e8] cursor-pointer">
                <input
                  type="checkbox"
                  checked={blacklist}
                  onChange={(e) => setBlacklist(e.target.checked)}
                  className="rounded border-white/20 bg-[#0b0c0f] accent-[#e55b5b]"
                />
                <span>Добавить email в чёрный список</span>
              </label>

              {blacklist && (
                <div className="pl-6">
                  <label className="block text-[11px] text-[#8a93a2] mb-1">
                    Причина блокировки
                  </label>
                  <input
                    type="text"
                    value={reason}
                    onChange={(e) => setReason(e.target.value)}
                    placeholder="deactivated / banned / compromised"
                    className="w-full h-8 px-2.5 rounded-md bg-[#0b0c0f] border border-white/[0.1] text-[12px] text-[#e6e8ec] placeholder:text-[#555e6d]"
                  />
                </div>
              )}
            </div>
          )}
        </div>

        <div className="px-5 py-3.5 bg-[#0e1015] border-t border-white/[0.07] flex items-center justify-end gap-2">
          <button
            type="button"
            disabled={busy}
            onClick={onClose}
            className="h-8 px-3.5 rounded-lg bg-[#171a21] hover:bg-[#1e222b] border border-white/[0.08] text-[12.5px] text-[#c7cdd8] transition-colors"
          >
            Отмена
          </button>
          <button
            type="button"
            disabled={busy}
            onClick={() => onConfirm({ blacklist, reason: reason.trim() || 'deactivated' })}
            className={`h-8 px-4 rounded-lg text-[12.5px] font-medium transition-colors border ${
              isDanger
                ? 'bg-[#e55b5b]/18 hover:bg-[#e55b5b]/28 border-[#e55b5b]/40 text-[#ffd2d2]'
                : 'bg-[#e5a03b]/18 hover:bg-[#e5a03b]/28 border-[#e5a03b]/40 text-[#ffe0ae]'
            } disabled:opacity-50`}
          >
            {busy ? 'Выполнение...' : dialog.confirmLabel}
          </button>
        </div>
      </div>
    </div>
  );
}
