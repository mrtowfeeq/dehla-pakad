import { WifiOff } from "lucide-react";

/** Shown while the table waits for the server's state after the game connection dropped. It sits above
 * every table layer (round result and pause notices included) without hiding them. */
export function ReconnectingNotice({ show }) {
  if (!show) return null;
  return (
    <div className="pointer-events-none fixed inset-x-0 top-14 z-[70] flex justify-center px-3" data-testid="reconnecting-notice">
      <div role="status" aria-live="polite"
        className="inline-flex items-center gap-2 rounded-full border border-amber-300/60 bg-[#1d1407]/95 px-4 py-2 text-xs font-bold text-amber-100 shadow-[0_10px_28px_-10px_rgba(0,0,0,.95)]">
        <WifiOff size={14} aria-hidden="true" className="animate-pulse motion-reduce:animate-none" />
        <span>Reconnecting to server…</span>
        <span className="font-normal text-amber-100/75">Timer and moves resume when the match state is received.</span>
      </div>
    </div>
  );
}
