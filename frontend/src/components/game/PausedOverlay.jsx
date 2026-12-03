import { useEffect, useState } from "react";
import { PauseCircle } from "lucide-react";

/**
 * Shown over the table while the server says the match is paused (v1.2.0 Phase 2B). The cards, scores and
 * progress stay visible behind it; the game's own controls are disabled by the table. Everything here comes
 * from the server's `paused` field: the reason, whether an administrator or maintenance paused it, and the
 * resume countdown (`resume_at`, a server time, shown with the table's clock offset so every device agrees).
 * Never a name, never a card.
 */
export function PausedOverlay({ paused, serverOffsetMs = 0, layer = "z-30" }) {
  const resumeAt = paused?.resuming && paused.resume_at ? Date.parse(paused.resume_at) : null;
  const [now, setNow] = useState(() => Date.now() + serverOffsetMs);
  useEffect(() => {
    if (!resumeAt) return undefined;
    const tick = () => setNow(Date.now() + serverOffsetMs);
    tick();
    const timer = setInterval(tick, 200);
    return () => clearInterval(timer);
  }, [resumeAt, serverOffsetMs]);
  if (!paused) return null;
  const seconds = resumeAt ? Math.max(0, Math.ceil((resumeAt - now) / 1000)) : null;
  const by = { maintenance: "Paused for maintenance", server: "Held while the server starts up" }[paused.source] || "Paused by an administrator";
  return (
    <div className={`pointer-events-none absolute inset-0 ${layer} flex items-center justify-center p-4`} data-testid="paused-overlay"
      role="status" aria-live="polite">
      <div className="pointer-events-auto max-w-sm rounded-2xl border border-amber-200/30 bg-[#0a1120]/90 px-5 py-4 text-center text-white shadow-[0_18px_40px_-16px_rgba(0,0,0,.95)] backdrop-blur-sm">
        {resumeAt ? (
          <>
            <p className="text-xs font-bold uppercase tracking-[0.25em] text-emerald-200">Resuming</p>
            <p className="mt-1 font-display text-4xl font-bold tabular-nums" data-testid="paused-countdown">{seconds}</p>
            <p className="mt-1 text-xs text-white/70">Play continues when the countdown ends.</p>
          </>
        ) : (
          <>
            <p className="flex items-center justify-center gap-2 text-sm font-bold uppercase tracking-[0.2em] text-amber-200">
              <PauseCircle size={18} /> Match paused
            </p>
            <p className="mt-1 text-xs text-white/60" data-testid="paused-source">{by}</p>
            {paused.reason && <p className="mt-2 text-sm text-white/90" data-testid="paused-reason">{paused.reason}</p>}
            {paused.source === "server" && paused.message && <p className="mt-2 text-sm text-white/90" data-testid="paused-message">{paused.message}</p>}
            {Number.isFinite(paused.remaining_seconds) && (
              <p className="mt-2 text-[11px] text-white/55" data-testid="paused-remaining">
                The turn timer is stopped with {Math.ceil(paused.remaining_seconds)} s left.
              </p>
            )}
            <p className="mt-2 text-[11px] text-white/55">Your cards and the score are kept. Voice chat stays on.</p>
          </>
        )}
      </div>
    </div>
  );
}
