import { useEffect, useRef, useState } from "react";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";

/**
 * Confirmation for an administrative action. The confirm button is disabled while the action runs,
 * so one click sends one request. With requireReason, a written reason is required and passed on.
 */
export function ConfirmDialog({
  open, onOpenChange, title, description, confirmLabel = "Confirm", tone = "default",
  requireReason = false, reasonLabel = "Reason (recorded in the audit log)", onConfirm, children,
}) {
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const running = useRef(false);

  useEffect(() => {
    if (open) setReason("");
  }, [open]);

  const confirm = async () => {
    if (running.current) return;
    running.current = true;
    setBusy(true);
    try {
      await onConfirm(reason.trim());
    } finally {
      running.current = false;
      setBusy(false);
    }
  };

  const toneClass = tone === "danger"
    ? "border-rose-300/25 bg-rose-300/15 text-rose-50"
    : "border-amber-200/25 bg-amber-200/15 text-amber-50";
  return (
    <Dialog open={open} onOpenChange={(next) => { if (!busy) onOpenChange(next); }}>
      <DialogContent className="border-white/10 bg-[#071710] text-white" data-testid="admin-confirm-dialog">
        <DialogHeader>
          <DialogTitle>{title}</DialogTitle>
          {description && <DialogDescription className="text-white/60">{description}</DialogDescription>}
        </DialogHeader>
        {children}
        {requireReason && (
          <label className="block text-[10px] font-semibold uppercase tracking-wider text-white/45">
            {reasonLabel}
            <textarea
              value={reason} onChange={(event) => setReason(event.target.value)} maxLength={300} rows={3}
              data-testid="admin-confirm-reason"
              className="mt-1 w-full resize-y rounded-xl border border-white/10 bg-black/20 px-3 py-2 text-sm normal-case tracking-normal text-white outline-none focus:border-amber-200/40"
            />
          </label>
        )}
        <DialogFooter className="gap-2">
          <button type="button" disabled={busy} onClick={() => onOpenChange(false)}
            className="rounded-xl border border-white/10 px-3 py-2 text-xs font-semibold text-white/70 disabled:opacity-40">Cancel</button>
          <button type="button" disabled={busy || (requireReason && !reason.trim())} onClick={confirm}
            data-testid="admin-confirm-submit"
            className={`rounded-xl border px-3 py-2 text-xs font-semibold disabled:opacity-40 ${toneClass}`}>
            {busy ? "Working…" : confirmLabel}
          </button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
