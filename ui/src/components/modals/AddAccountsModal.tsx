import { useEffect, useState } from 'react';
import {
  CheckCircle2,
  Eye,
  KeyRound,
  Layers,
  ShieldAlert,
  UserPlus,
  X,
} from 'lucide-react';
import { api } from '../../api';
import type { BatchPreviewResponse } from '../../types';

interface Props {
  open: boolean;
  onClose: () => void;
  onSuccess: () => void;
  onNotify: (tone: 'success' | 'info' | 'warning' | 'error', title: string, description?: string) => void;
}

export function AddAccountsModal({ open, onClose, onSuccess, onNotify }: Props) {
  const [tab, setTab] = useState<'single' | 'batch'>('single');
  const [mode, setMode] = useState<'normal' | 'new_account'>('normal');
  const [autoProxy, setAutoProxy] = useState(true);
  const [noCreateProfile, setNoCreateProfile] = useState(false);

  // Single tab
  const [alias, setAlias] = useState('');
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [totp, setTotp] = useState('');
  const [proxy, setProxy] = useState('');
  const [notes, setNotes] = useState('');

  // Batch tab
  const [aliasPrefix, setAliasPrefix] = useState('acc');
  const [accountsText, setAccountsText] = useState('');
  const [totpText, setTotpText] = useState('');
  const [preview, setPreview] = useState<BatchPreviewResponse | null>(null);
  const [previewing, setPreviewing] = useState(false);

  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!open) return;
    setError(null);
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape' && !submitting) onClose();
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [open, submitting, onClose]);

  if (!open) return null;

  const resetForm = () => {
    setAlias('');
    setEmail('');
    setPassword('');
    setTotp('');
    setProxy('');
    setNotes('');
    setAccountsText('');
    setTotpText('');
    setPreview(null);
    setError(null);
  };

  const handlePreview = async () => {
    if (!accountsText.trim()) {
      setError('Вставьте хотя бы одну строку вида email:password или email<TAB>password');
      return;
    }
    setPreviewing(true);
    setError(null);
    try {
      const res = await api.previewBatchAccounts({
        accounts_text: accountsText,
        totp_text: totpText.trim() || null,
        alias_prefix: aliasPrefix.trim() || 'acc',
      });
      setPreview(res);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Ошибка предпросмотра');
    } finally {
      setPreviewing(false);
    }
  };

  const handleSubmitSingle = async () => {
    if (!alias.trim() || !email.trim() || !password) {
      setError('Заполните alias, email и пароль');
      return;
    }
    setSubmitting(true);
    setError(null);
    try {
      const res = await api.createAccount({
        alias: alias.trim(),
        email: email.trim(),
        password,
        totp: totp.trim() || null,
        proxy: proxy.trim() || null,
        auto_proxy: proxy.trim() ? false : autoProxy,
        no_create_profile: noCreateProfile,
        notes: notes.trim() || null,
        mode,
      });
      onNotify(
        res.warning ? 'warning' : 'success',
        `Аккаунт ${res.account.alias} добавлен`,
        res.warning || res.account.email
      );
      resetForm();
      onSuccess();
      onClose();
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Не удалось создать аккаунт');
    } finally {
      setSubmitting(false);
    }
  };

  const handleSubmitBatch = async () => {
    if (!accountsText.trim()) {
      setError('Вставьте список аккаунтов');
      return;
    }
    setSubmitting(true);
    setError(null);
    try {
      const res = await api.addBatchAccounts({
        accounts_text: accountsText,
        totp_text: totpText.trim() || null,
        alias_prefix: aliasPrefix.trim() || 'acc',
        auto_proxy: autoProxy,
        no_create_profile: noCreateProfile,
        mode,
      });
      const addedCount = res.added.length;
      const errCount = res.errors.length;
      const skipCount = res.skipped.length;
      if (errCount > 0 && addedCount === 0) {
        setError(res.errors.map((e) => `${e.alias || e.email}: ${e.error}`).join('\n'));
        return;
      }
      onNotify(
        errCount > 0 ? 'warning' : 'success',
        `Импорт завершён: добавлено ${addedCount}`,
        [
          skipCount > 0 ? `пропущено ${skipCount}` : null,
          errCount > 0 ? `ошибок ${errCount}` : null,
        ]
          .filter(Boolean)
          .join(', ') || undefined
      );
      resetForm();
      onSuccess();
      onClose();
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Ошибка пакетного добавления');
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div
      className="fixed inset-0 z-50 bg-black/70 backdrop-blur-[2px] flex items-center justify-center p-4"
      onMouseDown={(e) => {
        if (e.target === e.currentTarget && !submitting) onClose();
      }}
    >
      <div className="animate-modal w-full max-w-[680px] max-h-[88vh] rounded-xl bg-[#111318] border border-white/[0.1] shadow-[0_24px_72px_rgba(0,0,0,0.75)] flex flex-col overflow-hidden">
        {/* Header */}
        <div className="px-5 py-3.5 border-b border-white/[0.07] flex items-center justify-between gap-3 shrink-0">
          <div className="flex items-center gap-3">
            <h3 className="text-[14px] font-semibold text-[#edf0f4]">Добавить аккаунты</h3>
            <div className="inline-flex p-0.5 rounded-lg bg-[#0b0c0f] border border-white/[0.07]">
              <button
                type="button"
                onClick={() => {
                  setTab('single');
                  setError(null);
                }}
                className={`px-2.5 py-1 rounded-md text-[12px] font-medium flex items-center gap-1.5 transition-colors ${
                  tab === 'single'
                    ? 'bg-[#171a21] text-[#edf0f4] shadow-sm'
                    : 'text-[#8a93a2] hover:text-[#d0d5df]'
                }`}
              >
                <UserPlus className="w-3.5 h-3.5" />
                <span>Один аккаунт</span>
              </button>
              <button
                type="button"
                onClick={() => {
                  setTab('batch');
                  setError(null);
                }}
                className={`px-2.5 py-1 rounded-md text-[12px] font-medium flex items-center gap-1.5 transition-colors ${
                  tab === 'batch'
                    ? 'bg-[#171a21] text-[#edf0f4] shadow-sm'
                    : 'text-[#8a93a2] hover:text-[#d0d5df]'
                }`}
              >
                <Layers className="w-3.5 h-3.5" />
                <span>Пачкой (+ otpauth://)</span>
              </button>
            </div>
          </div>
          <button
            type="button"
            disabled={submitting}
            onClick={onClose}
            className="text-[#626b7a] hover:text-[#e6e8ec] p-1 rounded-md transition-colors"
            aria-label="Закрыть"
          >
            <X className="w-4 h-4" />
          </button>
        </div>

        {/* Body */}
        <div className="flex-1 overflow-y-auto px-5 py-4 space-y-4">
          {/* Mode selector */}
          <div className="grid grid-cols-2 gap-2">
            <button
              type="button"
              onClick={() => setMode('normal')}
              className={`text-left px-3 py-2 rounded-lg border transition-colors ${
                mode === 'normal'
                  ? 'bg-[#171a21] border-[#6e8eb2]/50 text-[#edf0f4]'
                  : 'bg-[#0b0c0f]/70 border-white/[0.06] text-[#8a93a2] hover:border-white/[0.12]'
              }`}
            >
              <div className="text-[12px] font-medium">Обычное добавление</div>
              <div className="text-[11px] text-[#7c8594] mt-0.5">
                Без смены кредов, сразу в пул
              </div>
            </button>
            <button
              type="button"
              onClick={() => setMode('new_account')}
              className={`text-left px-3 py-2 rounded-lg border transition-colors ${
                mode === 'new_account'
                  ? 'bg-[#171a21] border-[#6e8eb2]/50 text-[#edf0f4]'
                  : 'bg-[#0b0c0f]/70 border-white/[0.06] text-[#8a93a2] hover:border-white/[0.12]'
              }`}
            >
              <div className="text-[12px] font-medium">Новый акк (после 24ч)</div>
              <div className="text-[11px] text-[#7c8594] mt-0.5">
                Метка под перепривязку email после отлёги 24ч
              </div>
            </button>
          </div>

          {error && (
            <div className="rounded-lg bg-[#e55b5b]/10 border border-[#e55b5b]/30 px-3 py-2 text-[12px] text-[#f38d8d] whitespace-pre-line">
              {error}
            </div>
          )}

          {tab === 'single' ? (
            <div className="space-y-3">
              <div className="grid grid-cols-2 gap-3">
                <div>
                  <label className="block text-[11.5px] text-[#98a0ae] mb-1">Alias *</label>
                  <input
                    type="text"
                    value={alias}
                    onChange={(e) => setAlias(e.target.value)}
                    placeholder="acc08"
                    className="w-full h-9 px-3 rounded-lg bg-[#0b0c0f] border border-white/[0.1] font-mono-num text-[12.5px] text-[#e6e8ec] placeholder:text-[#555e6d]"
                  />
                </div>
                <div>
                  <label className="block text-[11.5px] text-[#98a0ae] mb-1">Email *</label>
                  <input
                    type="email"
                    value={email}
                    onChange={(e) => setEmail(e.target.value)}
                    placeholder="user@domain.com"
                    className="w-full h-9 px-3 rounded-lg bg-[#0b0c0f] border border-white/[0.1] text-[12.5px] text-[#e6e8ec] placeholder:text-[#555e6d]"
                  />
                </div>
              </div>

              <div className="grid grid-cols-2 gap-3">
                <div>
                  <label className="block text-[11.5px] text-[#98a0ae] mb-1">Пароль *</label>
                  <input
                    type="password"
                    value={password}
                    onChange={(e) => setPassword(e.target.value)}
                    placeholder="••••••••••••"
                    className="w-full h-9 px-3 rounded-lg bg-[#0b0c0f] border border-white/[0.1] text-[12.5px] text-[#e6e8ec] placeholder:text-[#555e6d]"
                  />
                </div>
                <div>
                  <label className="block text-[11.5px] text-[#98a0ae] mb-1">
                    2FA секрет или otpauth:// (опц.)
                  </label>
                  <input
                    type="text"
                    value={totp}
                    onChange={(e) => setTotp(e.target.value)}
                    placeholder="BASE32 или otpauth://totp/..."
                    className="w-full h-9 px-3 rounded-lg bg-[#0b0c0f] border border-white/[0.1] font-mono-num text-[12px] text-[#e6e8ec] placeholder:text-[#555e6d]"
                  />
                </div>
              </div>

              <div className="grid grid-cols-2 gap-3">
                <div>
                  <label className="block text-[11.5px] text-[#98a0ae] mb-1">
                    Прокси ID или URL (опц.)
                  </label>
                  <input
                    type="text"
                    value={proxy}
                    onChange={(e) => setProxy(e.target.value)}
                    placeholder="Оставьте пустым для автоподбора"
                    className="w-full h-9 px-3 rounded-lg bg-[#0b0c0f] border border-white/[0.1] font-mono-num text-[12px] text-[#e6e8ec] placeholder:text-[#555e6d]"
                  />
                </div>
                <div>
                  <label className="block text-[11.5px] text-[#98a0ae] mb-1">Заметка (опц.)</label>
                  <input
                    type="text"
                    value={notes}
                    onChange={(e) => setNotes(e.target.value)}
                    placeholder="Партия / источник"
                    className="w-full h-9 px-3 rounded-lg bg-[#0b0c0f] border border-white/[0.1] text-[12.5px] text-[#e6e8ec] placeholder:text-[#555e6d]"
                  />
                </div>
              </div>
            </div>
          ) : (
            <div className="space-y-3">
              <div className="flex items-center justify-between gap-3">
                <label className="text-[11.5px] text-[#98a0ae]">
                  Список аккаунтов (<span className="font-mono-num">email&lt;TAB&gt;password</span> или{' '}
                  <span className="font-mono-num">email:password[:totp]</span>)
                </label>
                <div className="flex items-center gap-1.5">
                  <span className="text-[11px] text-[#7c8594]">Префикс alias:</span>
                  <input
                    type="text"
                    value={aliasPrefix}
                    onChange={(e) => {
                      setAliasPrefix(e.target.value);
                      setPreview(null);
                    }}
                    className="w-20 h-7 px-2 rounded-md bg-[#0b0c0f] border border-white/[0.1] font-mono-num text-[11.5px] text-[#e6e8ec]"
                  />
                </div>
              </div>
              <textarea
                rows={4}
                value={accountsText}
                onChange={(e) => {
                  setAccountsText(e.target.value);
                  setPreview(null);
                }}
                placeholder={'user1@example.com\tStrongPass123\nuser2@example.com:StrongPass456'}
                className="w-full p-2.5 rounded-lg bg-[#0b0c0f] border border-white/[0.1] font-mono-num text-[12px] text-[#e6e8ec] placeholder:text-[#4d5564] resize-y"
              />

              <div>
                <label className="block text-[11.5px] text-[#98a0ae] mb-1">
                  Экспорт 2FA (необязательно — строки <span className="font-mono-num">otpauth://...</span> или{' '}
                  <span className="font-mono-num">email secret</span>)
                </label>
                <textarea
                  rows={3}
                  value={totpText}
                  onChange={(e) => {
                    setTotpText(e.target.value);
                    setPreview(null);
                  }}
                  placeholder="otpauth://totp/OpenAI:user1@example.com?secret=JBSWY3DPEHPK3PXP&issuer=OpenAI"
                  className="w-full p-2.5 rounded-lg bg-[#0b0c0f] border border-white/[0.1] font-mono-num text-[11.5px] text-[#e6e8ec] placeholder:text-[#4d5564] resize-y"
                />
              </div>

              <div className="flex items-center justify-between gap-2">
                <button
                  type="button"
                  disabled={previewing || !accountsText.trim()}
                  onClick={handlePreview}
                  className="h-8 px-3 rounded-lg bg-[#171a21] hover:bg-[#1f242e] border border-white/[0.1] text-[12px] text-[#d6dce6] flex items-center gap-1.5 disabled:opacity-45 transition-colors"
                >
                  <Eye className="w-3.5 h-3.5 text-[#8aa8c9]" />
                  <span>{previewing ? 'Анализ...' : 'Предпросмотр'}</span>
                </button>

                {preview && (
                  <div className="flex items-center gap-2 text-[11px] font-mono-num">
                    <span className="px-2 py-0.5 rounded bg-[#22c58b]/12 text-[#34d399] border border-[#22c58b]/25">
                      Готово: {preview.ready_count}
                    </span>
                    <span className="px-2 py-0.5 rounded bg-[#6e8eb2]/14 text-[#9fb7d3] border border-[#6e8eb2]/25">
                      2FA: {preview.matched_totp_count}
                    </span>
                    <span className="px-2 py-0.5 rounded bg-white/[0.05] text-[#98a0ae] border border-white/[0.08]">
                      Строк: {preview.items.length}
                    </span>
                  </div>
                )}
              </div>

              {preview && preview.items.length > 0 && (
                <div className="rounded-lg border border-white/[0.08] bg-[#0b0c0f] overflow-hidden">
                  <div className="max-h-[190px] overflow-y-auto">
                    <table className="w-full text-left border-collapse text-[11.5px]">
                      <thead className="sticky top-0 bg-[#14171e] text-[#7c8594] border-b border-white/[0.07]">
                        <tr>
                          <th className="py-1.5 px-2.5 font-medium">Alias</th>
                          <th className="py-1.5 px-2.5 font-medium">Email</th>
                          <th className="py-1.5 px-2.5 font-medium">2FA</th>
                          <th className="py-1.5 px-2.5 font-medium">Статус</th>
                        </tr>
                      </thead>
                      <tbody className="divide-y divide-white/[0.05]">
                        {preview.items.map((item) => (
                          <tr key={`${item.line}-${item.email}`} className="hover:bg-white/[0.02]">
                            <td className="py-1.5 px-2.5 font-mono-num text-[#e6e8ec]">
                              {item.alias || '—'}
                            </td>
                            <td className="py-1.5 px-2.5 text-[#c7cdd8] truncate max-w-[200px]">
                              {item.email}
                            </td>
                            <td className="py-1.5 px-2.5">
                              {item.has_totp ? (
                                <span className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded bg-[#22c58b]/12 text-[#34d399] text-[10.5px] font-medium">
                                  <KeyRound className="w-2.5 h-2.5" />
                                  2FA ✓
                                </span>
                              ) : (
                                <span className="text-[#586170]">—</span>
                              )}
                            </td>
                            <td className="py-1.5 px-2.5">
                              {item.status === 'ready' ? (
                                <span className="inline-flex items-center gap-1 text-[#34d399]">
                                  <CheckCircle2 className="w-3 h-3" />
                                  ready
                                </span>
                              ) : (
                                <span
                                  className={`inline-flex items-center gap-1 ${
                                    item.status === 'blacklisted'
                                      ? 'text-[#f07575]'
                                      : 'text-[#f0b454]'
                                  }`}
                                  title={item.reason}
                                >
                                  <ShieldAlert className="w-3 h-3 shrink-0" />
                                  <span className="truncate max-w-[190px]">
                                    {item.status}: {item.reason}
                                  </span>
                                </span>
                              )}
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                </div>
              )}
            </div>
          )}

          {/* Shared options */}
          <div className="pt-1 flex flex-wrap items-center gap-x-5 gap-y-2 border-t border-white/[0.06]">
            <label className="flex items-center gap-2 text-[12px] text-[#c7cdd8] cursor-pointer">
              <input
                type="checkbox"
                checked={autoProxy}
                onChange={(e) => setAutoProxy(e.target.checked)}
                className="accent-[#22c58b]"
              />
              <span>Автоподбор свободной прокси (good/warn)</span>
            </label>
            <label className="flex items-center gap-2 text-[12px] text-[#98a0ae] cursor-pointer">
              <input
                type="checkbox"
                checked={noCreateProfile}
                onChange={(e) => setNoCreateProfile(e.target.checked)}
                className="accent-[#6e8eb2]"
              />
              <span>Не создавать профиль AliasMode (только в БД)</span>
            </label>
          </div>
        </div>

        {/* Footer */}
        <div className="px-5 py-3.5 bg-[#0e1015] border-t border-white/[0.07] flex items-center justify-end gap-2 shrink-0">
          <button
            type="button"
            disabled={submitting}
            onClick={onClose}
            className="h-8 px-3.5 rounded-lg bg-[#171a21] hover:bg-[#1e222b] border border-white/[0.08] text-[12.5px] text-[#c7cdd8]"
          >
            Отмена
          </button>
          <button
            type="button"
            disabled={submitting}
            onClick={tab === 'single' ? handleSubmitSingle : handleSubmitBatch}
            className="h-8 px-4 rounded-lg bg-[#1d2c27] hover:bg-[#233830] border border-[#22c58b]/40 text-[12.5px] font-medium text-[#d8f7ea] disabled:opacity-45 transition-colors"
          >
            {submitting
              ? 'Добавление...'
              : tab === 'single'
                ? 'Добавить аккаунт'
                : preview
                  ? `Добавить готовые (${preview.ready_count})`
                  : 'Добавить пачкой'}
          </button>
        </div>
      </div>
    </div>
  );
}
