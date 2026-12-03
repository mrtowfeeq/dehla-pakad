import { useEffect, useState } from "react";
import { Wrench } from "lucide-react";
import { usePlatform } from "@/context/PlatformContext";
import { formatRemaining, remaining } from "@/lib/platform";

/** Shown at the top of every page while maintenance is scheduled or active. Matches already being
 * played are never affected, and the banner says so. */
export function MaintenanceBanner() {
  const { status, skew } = usePlatform();
  const [, tick] = useState(0);
  const m = status?.maintenance || {};
  const visible = m.state === "scheduled" || m.state === "active";
  useEffect(() => {
    if (!visible) return undefined;
    const t = setInterval(() => tick((n) => n + 1), 1000);
    return () => clearInterval(t);
  }, [visible]);
  if (!visible) return null;

  const untilStart = remaining(m.starts_at, skew);
  const untilEnd = remaining(m.expected_end, skew);
  const scheduled = m.state === "scheduled" && untilStart > 0;
  return (
    <div role="status" aria-live="polite" data-testid="maintenance-banner"
      className={`border-b px-4 py-2.5 text-sm ${scheduled ? "border-amber-300/30 bg-amber-300/10 text-amber-50" : "border-sky-300/30 bg-sky-300/10 text-sky-50"}`}>
      <div className="mx-auto flex max-w-6xl flex-wrap items-center gap-x-2 gap-y-1">
        <Wrench size={15} aria-hidden="true" className="shrink-0" />
        {scheduled ? (
          <span data-testid="maintenance-banner-text">
            Maintenance starts in <strong data-testid="maintenance-countdown">{formatRemaining(untilStart)}</strong>
            {m.reason ? <>: {m.reason}</> : null}. New matches will pause then; matches in progress continue.
          </span>
        ) : (
          <span data-testid="maintenance-banner-text">
            New matches are paused for maintenance{m.reason ? <>: {m.reason}</> : null}.
            {untilEnd ? <> Expected back in <strong data-testid="maintenance-countdown">{formatRemaining(untilEnd)}</strong>.</> : null}
            {" "}Matches in progress are not affected.
          </span>
        )}
      </div>
    </div>
  );
}

/** The reason under a disabled "new match" button, or nothing. */
export function BlockedHint({ message, testId = "new-match-blocked" }) {
  if (!message) return null;
  return <p className="mt-2 text-center text-xs text-amber-200/90" role="note" data-testid={testId}>{message}</p>;
}
