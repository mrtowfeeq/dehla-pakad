import { useCallback, useEffect, useMemo, useState } from "react";
import { Link } from "react-router-dom";
import { toast } from "sonner";
import { Ban, ClipboardList, Eye, PauseCircle, PlayCircle, RefreshCw, WifiOff } from "lucide-react";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { PageHeader } from "@/components/admin/PageHeader";
import { useApp } from "@/context/AppContext";
import { useVerifiedRequest } from "@/hooks/useVerifiedRequest";
import { can, verificationErrorMessage } from "@/lib/adminAccess";
import { errMsg } from "@/lib/api";
import { gameName } from "@/lib/games";

const REASON_MIN = 10;
const STUCK_SECONDS = 300;
const formatTime = (value) => (value && !Number.isNaN(new Date(value).getTime()) ? new Date(value).toLocaleString() : "—");
const minutes = (seconds) => (Number.isFinite(seconds) ? `${Math.floor(seconds / 60)}m ${seconds % 60}s` : "—");

export const REFUND_LABEL = {
  refunded: "Refunded (verified)",
  pending: "Refund pending",
  under_review: "Under review",
  not_applicable: "No entry fee",
};

/** The cancellation dialog: a reason players will see, and the room code typed exactly. */
export function CancelMatchDialog({ match, onClose, onCancelled }) {
  const { api } = useApp();
  const verifiedRequest = useVerifiedRequest(api);
  const [reason, setReason] = useState("");
  const [code, setCode] = useState("");
  const [busy, setBusy] = useState(false);
  const ready = reason.trim().length >= REASON_MIN && code.trim().toUpperCase() === match.room_code && !busy;

  const submit = async () => {
    if (!ready) return;
    setBusy(true);
    try {
      const data = await verifiedRequest({ method: "post", url: `/admin/matches/${match.game_id}/cancel`,
        data: { reason: reason.trim(), confirm_code: code.trim().toUpperCase() } });
      const status = data?.cancellation?.refund_status;
      toast.success(data?.result === "already_cancelled" ? "This match was already cancelled" : "Match cancelled",
        { description: status ? REFUND_LABEL[status] : undefined });
      onCancelled();
    } catch (failure) {
      if (failure?.code !== "reverification_cancelled") toast.error(verificationErrorMessage(failure) || errMsg(failure));
    } finally {
      setBusy(false);
    }
  };

  const humans = match.players.filter((p) => !p.is_bot);
  return (
    <Dialog open onOpenChange={(open) => { if (!open && !busy) onClose(); }}>
      <DialogContent className="border-white/10 bg-[#071710] text-white" data-testid="cancel-match-dialog">
        <DialogHeader>
          <DialogTitle>Cancel match {match.room_code}?</DialogTitle>
          <DialogDescription className="text-white/60">
            The match ends for everybody at once, with no winner and no points. {match.stake
              ? `Each of the ${humans.length} players gets their ${match.stake.entry}-coin entry back once it is confirmed; no fee is kept.`
              : "No coins are involved."} Rewards from rounds already completed are kept. It is not counted in wins, losses, rankings or XP.
          </DialogDescription>
        </DialogHeader>
        <label className="block text-[10px] font-semibold uppercase tracking-wider text-white/45">
          Reason (players see it in their history; at least {REASON_MIN} characters)
          <textarea value={reason} onChange={(e) => setReason(e.target.value)} maxLength={500} rows={3} data-testid="cancel-match-reason"
            className="mt-1 w-full resize-y rounded-xl border border-white/10 bg-black/20 px-3 py-2 text-sm normal-case tracking-normal text-white outline-none focus:border-amber-200/40" />
        </label>
        <label className="block text-[10px] font-semibold uppercase tracking-wider text-white/45">
          Type the room code <span className="font-mono text-white">{match.room_code}</span> to confirm
          <input value={code} onChange={(e) => setCode(e.target.value)} maxLength={16} autoComplete="off" data-testid="cancel-match-code"
            className="mt-1 w-full rounded-xl border border-white/10 bg-black/20 px-3 py-2 font-mono text-sm uppercase text-white outline-none focus:border-amber-200/40" />
        </label>
        <DialogFooter className="gap-2">
          <button type="button" disabled={busy} onClick={onClose}
            className="rounded-xl border border-white/10 px-3 py-2 text-xs font-semibold text-white/70 disabled:opacity-40">Keep playing</button>
          <button type="button" disabled={!ready} onClick={submit} data-testid="cancel-match-submit"
            className="rounded-xl border border-rose-300/25 bg-rose-300/15 px-3 py-2 text-xs font-semibold text-rose-50 disabled:opacity-40">
            {busy ? "Cancelling…" : "Cancel match"}
          </button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

export const PAUSE_RESULT = {
  paused: "Match paused",
  already_paused: "This match was already paused by an administrator",
  pending: "Pause pending: the match is frozen, but the pause is not saved yet. It is retried automatically, also after a restart",
  resuming: "Resuming: play continues after a 3-second countdown",
  still_paused_for_maintenance: "Your pause was removed; the match stays paused for maintenance",
  not_paused: "This match was not paused by an administrator",
};

/**
 * The row badge: who holds a paused match, and whether that pause is saved. "pending" (frozen here, not saved
 * yet) and "requested" (stored request, not applied yet) are never shown as a completed pause.
 */
export function pauseLabel(pause, state = null) {
  if (state === "requested") return "Pause requested · not applied yet (retrying)";
  if (state === "recovering" || pause?.recovering) return "Held · server starting up";
  if (!pause) return null;
  if (state === "pending") return "Pause pending · not saved yet (retrying)";
  if (pause.resuming) return "Resuming";
  const kinds = pause.sources || [];
  if (kinds.includes("admin") && kinds.includes("maintenance")) return "Paused · administrator + maintenance";
  return kinds.includes("admin") ? "Paused · administrator" : "Paused · maintenance";
}

/** Pause or resume one match: a reason (players see a pause reason) and the room code typed exactly. */
export function PauseMatchDialog({ match, resume, onClose, onDone }) {
  const { api } = useApp();
  const verifiedRequest = useVerifiedRequest(api);
  const [reason, setReason] = useState("");
  const [code, setCode] = useState("");
  const [busy, setBusy] = useState(false);
  const ready = reason.trim().length >= REASON_MIN && code.trim().toUpperCase() === match.room_code && !busy;

  const submit = async () => {
    if (!ready) return;
    setBusy(true);
    try {
      const data = await verifiedRequest({ method: "post", url: `/admin/matches/${match.game_id}/${resume ? "resume" : "pause"}`,
        data: { reason: reason.trim(), confirm_code: code.trim().toUpperCase() } });
      if (data?.result === "pending") toast.warning(PAUSE_RESULT.pending);
      else toast.success(PAUSE_RESULT[data?.result] || (resume ? "Resumed" : "Paused"));
      onDone();
    } catch (failure) {
      if (failure?.code !== "reverification_cancelled") toast.error(verificationErrorMessage(failure) || errMsg(failure));
    } finally {
      setBusy(false);
    }
  };

  return (
    <Dialog open onOpenChange={(open) => { if (!open && !busy) onClose(); }}>
      <DialogContent className="border-white/10 bg-[#071710] text-white" data-testid="pause-match-dialog">
        <DialogHeader>
          <DialogTitle>{resume ? "Resume" : "Pause"} match {match.room_code}?</DialogTitle>
          <DialogDescription className="text-white/60">
            {resume
              ? "Your pause is removed. If no maintenance pause remains, everybody sees a 3-second countdown, then the turn continues with exactly the time it had left."
              : "The match freezes at once for everybody: no card, bid, decision, timer, bot or next round moves until it is resumed. Cards, scores and the remaining turn time are kept; players can still reconnect and use voice. They cannot exit while it is paused."}
          </DialogDescription>
        </DialogHeader>
        <label className="block text-[10px] font-semibold uppercase tracking-wider text-white/45">
          Reason ({resume ? "recorded in the audit log" : "players see it on the table"}; at least {REASON_MIN} characters)
          <textarea value={reason} onChange={(e) => setReason(e.target.value)} maxLength={300} rows={3} data-testid="pause-match-reason"
            className="mt-1 w-full resize-y rounded-xl border border-white/10 bg-black/20 px-3 py-2 text-sm normal-case tracking-normal text-white outline-none focus:border-amber-200/40" />
        </label>
        <label className="block text-[10px] font-semibold uppercase tracking-wider text-white/45">
          Type the room code <span className="font-mono text-white">{match.room_code}</span> to confirm
          <input value={code} onChange={(e) => setCode(e.target.value)} maxLength={16} autoComplete="off" data-testid="pause-match-code"
            className="mt-1 w-full rounded-xl border border-white/10 bg-black/20 px-3 py-2 font-mono text-sm uppercase text-white outline-none focus:border-amber-200/40" />
        </label>
        <DialogFooter className="gap-2">
          <button type="button" disabled={busy} onClick={onClose}
            className="rounded-xl border border-white/10 px-3 py-2 text-xs font-semibold text-white/70 disabled:opacity-40">Back</button>
          <button type="button" disabled={!ready} onClick={submit} data-testid="pause-match-submit"
            className="rounded-xl border border-amber-300/25 bg-amber-300/15 px-3 py-2 text-xs font-semibold text-amber-50 disabled:opacity-40">
            {busy ? (resume ? "Resuming…" : "Pausing…") : (resume ? "Resume match" : "Pause match")}
          </button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

export default function AdminLiveMatches() {
  const { api, me } = useApp();
  const [tab, setTab] = useState("live");
  const [data, setData] = useState(null);
  const [history, setHistory] = useState(null);
  const [error, setError] = useState("");
  const [game, setGame] = useState("");
  const [stakeOnly, setStakeOnly] = useState(false);
  const [stuckOnly, setStuckOnly] = useState(false);
  const [cancelling, setCancelling] = useState(null);
  const [pausing, setPausing] = useState(null);  // { match, resume }

  const load = useCallback(async () => {
    try {
      const [live, cancellations] = await Promise.all([api.get("/admin/live-matches"), api.get("/admin/match-cancellations")]);
      setData(live.data);
      setHistory(Array.isArray(cancellations.data) ? cancellations.data : []);
      setError("");
    } catch (failure) {
      setError(errMsg(failure));
    }
  }, [api]);

  useEffect(() => {
    load();
    const timer = setInterval(load, 10000);
    return () => clearInterval(timer);
  }, [load]);

  const matches = useMemo(() => (data?.matches || [])
    .filter((m) => !game || m.game_type === game)
    .filter((m) => !stakeOnly || m.stake)
    .filter((m) => !stuckOnly || (m.idle_seconds ?? 0) >= STUCK_SECONDS), [data, game, stakeOnly, stuckOnly]);
  const canCancel = Boolean(data?.can_cancel);
  const canPause = Boolean(data?.can_pause);
  const canResume = Boolean(data?.can_resume);
  const canSpectate = can(me, "admin:spectate");

  return (
    <div className="space-y-4" data-testid="admin-live-matches">
      <PageHeader title="Live matches" testId="admin-live-matches-header"
        description="Every match in progress in both games. Hidden cards are never shown here."
        actions={<button type="button" onClick={load} className="rounded-xl border border-white/10 px-3 py-2 text-xs font-semibold text-white/70"><RefreshCw size={13} className="mr-1 inline" />Refresh</button>} />
      {error && <p className="rounded-xl border border-rose-300/25 bg-rose-300/10 p-3 text-sm text-rose-100" role="alert">{error}</p>}
      {data && !data.cancel_enabled && can(me, "admin:matches:cancel") && (
        <p className="rounded-xl border border-amber-200/25 bg-amber-200/10 p-3 text-xs text-amber-50" data-testid="cancel-disabled-note">
          Match cancellation is switched off on this server (ADMIN_CANCEL_ENABLED). It is enabled only after the release guard is installed.
        </p>
      )}
      {data && !data.pause_enabled && can(me, "admin:matches:pause") && (
        <p className="rounded-xl border border-amber-200/25 bg-amber-200/10 p-3 text-xs text-amber-50" data-testid="pause-disabled-note">
          Pausing matches is switched off on this server (MATCH_PAUSE_ENABLED). Paused matches can still be resumed or cancelled.
        </p>
      )}
      <div className="inline-flex rounded-xl border border-white/10 bg-black/30 p-1" role="tablist">
        {[["live", `In progress (${data?.matches?.length ?? 0})`], ["cancelled", "Cancellations"]].map(([value, label]) => (
          <button key={value} role="tab" aria-selected={tab === value} onClick={() => setTab(value)} data-testid={`live-tab-${value}`}
            className={`rounded-lg px-3 py-1.5 text-xs font-semibold ${tab === value ? "bg-amber-300 text-slate-950" : "text-white/65"}`}>{label}</button>
        ))}
      </div>

      {tab === "live" ? (
        <>
          <div className="flex flex-wrap items-center gap-3 text-xs text-white/70">
            <select value={game} onChange={(e) => setGame(e.target.value)} data-testid="live-filter-game"
              className="rounded-xl border border-white/10 bg-black/30 px-2 py-1.5 text-white">
              <option value="">All games</option><option value="dehla_pakad">{gameName("dehla_pakad")}</option><option value="bidding">{gameName("bidding")}</option>
            </select>
            <label className="inline-flex items-center gap-1"><input type="checkbox" checked={stakeOnly} onChange={(e) => setStakeOnly(e.target.checked)} /> Coin tables</label>
            <label className="inline-flex items-center gap-1"><input type="checkbox" checked={stuckOnly} onChange={(e) => setStuckOnly(e.target.checked)} data-testid="live-filter-stuck" /> No action for 5 min+</label>
          </div>
          {data === null ? <p className="text-white/50">Loading…</p> : matches.length === 0 ? (
            <p className="rounded-2xl border border-white/10 p-6 text-center text-sm text-white/50" data-testid="live-empty">No matches in progress.</p>
          ) : (
            <div className="space-y-2">
              {matches.map((m) => (
                <article key={m.game_id} className="rounded-2xl border border-white/10 bg-[#071710]/80 p-3" data-testid="live-match-row">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="font-mono text-sm text-white">{m.room_code}</span>
                    <span className="text-sm font-semibold">{gameName(m.game_type)}</span>
                    <span className="rounded-full bg-white/5 px-2 py-0.5 text-[10px] uppercase tracking-wider text-white/60">{m.is_public ? "Public" : "Private"}</span>
                    {m.stake && <span className="rounded-full bg-amber-300/10 px-2 py-0.5 text-[10px] text-amber-100">{m.stake.name} · {m.stake.entry} coins</span>}
                    {pauseLabel(m.pause, m.pause_state) && <span data-testid="live-paused-badge" data-state={m.pause_state || ""}
                      className={`rounded-full px-2 py-0.5 text-[10px] ${m.pause_state === "confirmed" || m.pause_state === "resuming" ? "bg-sky-300/15 text-sky-100" : "bg-amber-300/20 text-amber-100"}`}
                      title={m.pause?.reason || undefined}>{pauseLabel(m.pause, m.pause_state)}</span>}
                    {(m.idle_seconds ?? 0) >= STUCK_SECONDS && !m.pause && <span className="rounded-full bg-rose-300/15 px-2 py-0.5 text-[10px] text-rose-100">No action {minutes(m.idle_seconds)}</span>}
                    <span className="ml-auto flex gap-2">
                      {canSpectate && <Link to={`/admin/live-matches/${encodeURIComponent(m.game_id)}`} data-testid="live-inspect-link" className="rounded-xl border border-white/10 px-2 py-1 text-xs text-white/80"><ClipboardList size={12} className="mr-1 inline" />Inspect</Link>}
                      {canSpectate && <Link to={`/admin/spectate/${m.game_id}`} className="rounded-xl border border-white/10 px-2 py-1 text-xs text-white/80"><Eye size={12} className="mr-1 inline" />Spectate</Link>}
                      {canPause && !m.pause?.holds?.admin && m.pause_state !== "requested" && (
                        <button type="button" onClick={() => setPausing({ match: m, resume: false })} data-testid="live-pause-btn"
                          className="rounded-xl border border-amber-300/25 bg-amber-300/10 px-2 py-1 text-xs text-amber-50"><PauseCircle size={12} className="mr-1 inline" />Pause</button>
                      )}
                      {canResume && (m.pause?.holds?.admin || m.pause_state === "requested") && (
                        <button type="button" onClick={() => setPausing({ match: m, resume: true })} data-testid="live-resume-btn"
                          className="rounded-xl border border-emerald-300/25 bg-emerald-300/10 px-2 py-1 text-xs text-emerald-50"><PlayCircle size={12} className="mr-1 inline" />Resume</button>
                      )}
                      {canCancel && (
                        <button type="button" onClick={() => setCancelling(m)} data-testid="live-cancel-btn"
                          className="rounded-xl border border-rose-300/25 bg-rose-300/10 px-2 py-1 text-xs text-rose-50"><Ban size={12} className="mr-1 inline" />Cancel</button>
                      )}
                    </span>
                  </div>
                  <div className="mt-2 flex flex-wrap gap-x-4 gap-y-1 text-xs text-white/60">
                    <span>Score {Array.isArray(m.scores) ? m.scores.join(" – ") : "—"}{m.target ? ` / ${m.target}` : ""}</span>
                    <span>Round {m.round}</span>
                    <span>Phase {m.phase || "—"}{m.turn_seat !== null && m.turn_seat !== undefined ? ` · seat ${m.turn_seat} to act` : ""}</span>
                    <span>Running {minutes(m.running_seconds)}</span>
                    <span>Last action {minutes(m.idle_seconds)} ago</span>
                    <span>{m.spectators} watching</span>
                  </div>
                  {m.pause && (
                    <p className="mt-2 text-xs text-sky-100/80" data-testid="live-pause-detail">
                      {Object.entries(m.pause.holds || {}).map(([kind, hold]) => (
                        <span key={kind} className="mr-3">{kind === "admin" ? `Administrator${hold.by ? ` (${hold.by})` : ""}` : "Maintenance"}: {hold.reason} · since {formatTime(hold.at)}</span>
                      ))}
                      {m.pause.resuming && <span>Resuming at {formatTime(m.pause.resume_at)}</span>}
                    </p>
                  )}
                  <div className="mt-2 flex flex-wrap gap-2 text-xs">
                    {m.players.map((p) => (
                      <span key={p.user_id} className={`inline-flex items-center gap-1 rounded-full border px-2 py-0.5 ${p.team === 0 ? "border-sky-300/25" : "border-amber-300/25"}`}>
                        {p.username}{p.is_bot ? " (bot)" : ""}{!p.connected && <WifiOff size={11} className="text-rose-300" aria-label="disconnected" />}
                      </span>
                    ))}
                  </div>
                </article>
              ))}
            </div>
          )}
        </>
      ) : (
        <div className="space-y-2" data-testid="cancellation-history">
          {history === null ? <p className="text-white/50">Loading…</p> : history.length === 0 ? (
            <p className="rounded-2xl border border-white/10 p-6 text-center text-sm text-white/50">No administrative cancellations.</p>
          ) : history.map((row) => (
            <article key={row.game_id} className="rounded-2xl border border-white/10 bg-[#071710]/80 p-3 text-sm" data-testid="cancellation-row">
              <div className="flex flex-wrap items-center gap-2">
                <span className="font-mono">{row.room_code}</span><span className="font-semibold">{gameName(row.game_type)}</span>
                <span className="text-white/50">{formatTime(row.cancelled_at)} · by {row.cancelled_by?.username || "—"}</span>
                <span className={`ml-auto rounded-full px-2 py-0.5 text-[10px] ${row.refund_status === "refunded" ? "bg-emerald-300/10 text-emerald-100" : row.refund_status === "under_review" ? "bg-rose-300/15 text-rose-100" : "bg-white/5 text-white/70"}`}
                  data-testid="cancellation-refund-status">{REFUND_LABEL[row.refund_status] || row.refund_status}</span>
              </div>
              <p className="mt-1 text-white/70">Reason: {row.reason}</p>
              <p className="mt-1 text-xs text-white/50">
                {row.players.filter((p) => !p.is_bot).map((p) => p.username).join(", ")}
                {row.stake ? ` · ${row.stake.name}, ${row.stake.entry} coins each` : ""}
                {row.review?.length ? ` · review: ${row.review.join(", ")}` : ""}
              </p>
            </article>
          ))}
        </div>
      )}
      {pausing && (
        <PauseMatchDialog match={pausing.match} resume={pausing.resume} onClose={() => setPausing(null)}
          onDone={() => { setPausing(null); load(); }} />
      )}
      {cancelling && (
        <CancelMatchDialog match={cancelling} onClose={() => setCancelling(null)} onCancelled={() => { setCancelling(null); load(); }} />
      )}
    </div>
  );
}
