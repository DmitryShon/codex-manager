import { AlertTriangle, CheckCircle2, Info, X, XCircle } from 'lucide-react';
import type { ToastItem } from '../types';

interface Props {
  toasts: ToastItem[];
  onDismiss: (id: string) => void;
}

const TONE_STYLES = {
  success: {
    border: 'border-[#22c58b]/30',
    icon: CheckCircle2,
    iconColor: 'text-[#22c58b]',
    bar: 'bg-[#22c58b]',
  },
  warning: {
    border: 'border-[#e5a03b]/35',
    icon: AlertTriangle,
    iconColor: 'text-[#e5a03b]',
    bar: 'bg-[#e5a03b]',
  },
  error: {
    border: 'border-[#e55b5b]/35',
    icon: XCircle,
    iconColor: 'text-[#e55b5b]',
    bar: 'bg-[#e55b5b]',
  },
  info: {
    border: 'border-[#6e8eb2]/35',
    icon: Info,
    iconColor: 'text-[#8aa8c9]',
    bar: 'bg-[#6e8eb2]',
  },
} as const;

export function ToastContainer({ toasts, onDismiss }: Props) {
  if (toasts.length === 0) return null;

  return (
    <div
      className="fixed bottom-4 right-4 z-50 flex flex-col gap-2 w-[340px] max-w-[calc(100vw-2rem)] pointer-events-none"
      aria-live="polite"
    >
      {toasts.map((toast) => {
        const cfg = TONE_STYLES[toast.tone];
        const Icon = cfg.icon;
        return (
          <div
            key={toast.id}
            className={`pointer-events-auto animate-modal relative overflow-hidden rounded-lg bg-[#171a21]/95 backdrop-blur-md border ${cfg.border} shadow-[0_12px_32px_rgba(0,0,0,0.55)] px-3.5 py-2.5 flex items-start gap-2.5`}
          >
            <span className={`absolute left-0 top-0 bottom-0 w-[2.5px] ${cfg.bar}`} />
            <Icon className={`w-4 h-4 mt-0.5 shrink-0 ${cfg.iconColor}`} />
            <div className="min-w-0 flex-1">
              <div className="text-[12.5px] font-medium text-[#e6e8ec] leading-snug">
                {toast.title}
              </div>
              {toast.description && (
                <div className="mt-0.5 text-[11.5px] text-[#98a0ae] leading-snug break-words">
                  {toast.description}
                </div>
              )}
            </div>
            <button
              type="button"
              onClick={() => onDismiss(toast.id)}
              className="text-[#626b7a] hover:text-[#e6e8ec] p-0.5 rounded transition-colors"
              aria-label="Закрыть уведомление"
            >
              <X className="w-3.5 h-3.5" />
            </button>
          </div>
        );
      })}
    </div>
  );
}
