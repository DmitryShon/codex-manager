import { useCallback, useEffect, useState } from 'react';
import { Check, Copy, KeyRound, RefreshCw, X } from 'lucide-react';
import { api, copyToClipboard } from '../../api';
import type { TwoFAResponse } from '../../types';

interface Props {
  alias: string | null;
  onClose: () => void;
  onNotify: (tone: 'success' | 'info' | 'warning' | 'error', title: string, description?: string) => void;
}

export function TwoFAModal({ alias, onClose, onNotify }: Props) {
  const [data, setData] = useState<TwoFAResponse | null>(null);
  const [remaining, setRemaining] = useState<number>(30);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [copied, setCopied] = useState(false);

  const loadCode = useCallback(async (targetAlias: string) => {
    setLoading(true);
    setError(null);
    try {
      const res = await api.getAccount2FA(targetAlias);
      setData(res);
      setRemaining(Math.max(1, Math.min(30, res.seconds_remaining)));
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Не удалось получить 2FA код');
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    if (!alias) {
      setData(null);
      setError(null);
      return;
    }
    void loadCode(alias);
  }, [alias, loadCode]);

  useEffect(() => {
    if (!alias || !data) return;
    const timer = window.setInterval(() => {
      setRemaining((prev) => {
        if (prev <= 1) {
          void loadCode(alias);
          return 30;
        }
        return prev - 1;
      });
    }, 1000);
    return () => window.clearInterval(timer);
  }, [alias, data, loadCode]);

  useEffect(() => {
    if (!alias) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose();
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [alias, onClose]);

  if (!alias) return null;

  const formattedCode = data?.code
    ? `${data.code.slice(0, 3)} ${data.code.slice(3)}`
    : '--- ---';
  const pct = Math.max(0, Math.min(100, (remaining / 30) * 100));
  const urgent = remaining <= 5;
  const ringRadius = 15;
  const ringCircumference = 2 * Math.PI * ringRadius;
  const ringOffset = ringCircumference * (1 - remaining / 30);

  const handleCopy = async () => {
    if (!data?.code) return;
    const ok = await copyToClipboard(data.code);
    if (ok) {
      setCopied(true);
      onNotify('success', 'Код 2FA скопирован', `${alias}: ${data.code}`);
      window.setTimeout(() => setCopied(false), 1800);
    }
  };

  return (
    <div
      className="fixed inset-0 z-50 bg-black/65 backdrop-blur-[2px] flex items-center justify-center p-4"
      onMouseDown={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      <div className="animate-modal w-full max-w-[390px] rounded-xl bg-[#111318] border border-white/[0.1] shadow-[0_24px_64px_rgba(0,0,0,0.72)] overflow-hidden">
        <div className="px-5 py-3.5 border-b border-white/[0.07] flex items-center justify-between">
          <div className="flex items-center gap-2.5 min-w-0">
            <div className="w-7 h-7 rounded-lg bg-[#171a21] border border-white/[0.08] flex items-center justify-center">
              <KeyRound className="w-3.5 h-3.5 text-[#8aa8c9]" />
            </div>
            <div className="min-w-0">
              <h3 className="text-[13.5px] font-semibold text-[#edf0f4] leading-tight">
                2FA (TOTP) · {alias}
              </h3>
              <p className="text-[11px] text-[#7c8594] truncate">{data?.email || 'Загрузка...'}</p>
            </div>
          </div>
          <button
            type="button"
            onClick={onClose}
            className="text-[#626b7a] hover:text-[#e6e8ec] p-1 rounded-md transition-colors"
            aria-label="Закрыть"
          >
            <X className="w-4 h-4" />
          </button>
        </div>

        <div className="p-5 space-y-4">
          {error ? (
            <div className="rounded-lg bg-[#e55b5b]/10 border border-[#e55b5b]/30 p-3 text-[12px] text-[#f38d8d]">
              {error}
            </div>
          ) : (
            <>
              {/* Code readout */}
              <div className="rounded-xl bg-[#0b0c0f] border border-white/[0.08] p-4">
                <div className="flex items-center justify-between gap-3">
                  <div className="font-mono-num text-[32px] font-semibold tracking-[0.12em] text-[#f2f4f8] leading-none">
                    {formattedCode}
                  </div>
                  <div className="relative w-10 h-10 flex items-center justify-center shrink-0">
                    <svg className="w-10 h-10 -rotate-90" viewBox="0 0 38 38">
                      <circle
                        cx="19"
                        cy="19"
                        r={ringRadius}
                        fill="none"
                        stroke="rgba(255,255,255,0.08)"
                        strokeWidth="3"
                      />
                      <circle
                        cx="19"
                        cy="19"
                        r={ringRadius}
                        fill="none"
                        stroke={urgent ? '#e55b5b' : '#22c58b'}
                        strokeWidth="3"
                        strokeLinecap="round"
                        strokeDasharray={ringCircumference}
                        strokeDashoffset={ringOffset}
                        className="transition-[stroke-dashoffset] duration-700 ease-linear"
                      />
                    </svg>
                    <span
                      className={`absolute font-mono-num text-[11px] font-semibold ${
                        urgent ? 'text-[#f07575]' : 'text-[#cfd5df]'
                      }`}
                    >
                      {remaining}
                    </span>
                  </div>
                </div>

                {/* Progress bar */}
                <div className="mt-3.5 h-1 rounded-full bg-white/[0.06] overflow-hidden">
                  <div
                    className={`h-full transition-all duration-700 ease-linear ${
                      urgent ? 'bg-[#e55b5b]' : 'bg-[#22c58b]'
                    }`}
                    style={{ width: `${pct}%` }}
                  />
                </div>

                <div className="mt-3 flex items-center gap-2">
                  <button
                    type="button"
                    disabled={!data?.code}
                    onClick={handleCopy}
                    className="flex-1 h-8 px-3 rounded-lg bg-[#1d2531] hover:bg-[#253040] border border-[#6e8eb2]/35 text-[#e8eef5] text-[12px] font-medium flex items-center justify-center gap-1.5 transition-colors disabled:opacity-50"
                  >
                    {copied ? (
                      <>
                        <Check className="w-3.5 h-3.5 text-[#22c58b]" />
                        <span>Скопировано</span>
                      </>
                    ) : (
                      <>
                        <Copy className="w-3.5 h-3.5 text-[#93b3d6]" />
                        <span>Скопировать код</span>
                      </>
                    )}
                  </button>
                  <button
                    type="button"
                    disabled={loading}
                    onClick={() => void loadCode(alias)}
                    className="h-8 w-8 rounded-lg bg-[#171a21] hover:bg-[#1f232d] border border-white/[0.08] flex items-center justify-center text-[#98a0ae] hover:text-[#e6e8ec] transition-colors"
                    title="Обновить"
                  >
                    <RefreshCw className={`w-3.5 h-3.5 ${loading ? 'animate-spin' : ''}`} />
                  </button>
                </div>
              </div>

              {/* QR Code */}
              {data?.qr_data_uri && (
                <div className="flex flex-col items-center gap-2 pt-1">
                  <div className="p-2.5 rounded-xl bg-white shadow-inner">
                    <img
                      src={data.qr_data_uri}
                      alt={`QR 2FA для ${alias}`}
                      className="w-[168px] h-[168px] block [image-rendering:pixelated]"
                    />
                  </div>
                  <span className="text-[11px] text-[#7c8594]">
                    Отсканируйте в Google Authenticator или 1Password
                  </span>
                </div>
              )}
            </>
          )}
        </div>
      </div>
    </div>
  );
}
