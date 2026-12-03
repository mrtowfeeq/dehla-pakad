import { useCallback, useEffect, useState } from "react";
import { toast } from "sonner";
import { CalendarClock, CheckCircle2, Hourglass, PauseCircle, PlayCircle, Power, RefreshCw, Users, Wrench } from "lucide-react";
import { ConfirmDialog } from "@/components/admin/ConfirmDialog";
import { PageHeader } from "@/components/admin/PageHeader";
import { StatCard } from "@/components/admin/StatCard";
import { useApp } from "@/context/AppContext";
import { useVerifiedRequest } from "@/hooks/useVerifiedRequest";
import { verificationErrorMessage } from "@/lib/adminAccess";
import { errMsg } from "@/lib/api";
import { formatRemaining, remaining } from "@/lib/platform";

const formatTime = (value) => (value && !Number.isNaN(new Date(value).getTime()) ? new Date(value).toLocaleString() : "—");
// A <input type="datetime-local"> value (local time) as an ISO time with a zone, or null.
const toIso = (local) => {
  if (!local) return null;
  const date = new Date(local);
  return Number.isNaN(date.getTime()) ? null : date.toISOString();
};

const STATE_TEXT = {
  operational: { label: "Operational", tone: "good", hint: "New matches can start" },
  scheduled: { label: "Scheduled", tone: "warning", hint: "New matches pause at the start time" },
  active: { label: "Active", tone: "bad", hint: "No new rooms, joins, bots, matchmaking or starts" },
};

const ACTION_TEXT = {
  maintenance_scheduled: "Scheduled",
  maintenance_activated: "Started",
  maintenance_started: "Scheduled start reached",
  maintenance_updated: "Notice updated",
  maintenance_reopened: "Reopened",
  maintenance_schedule_cancelled: "Schedule cancelled",
  maintenance_change_failed: "Change not confirmed",
  maintenance_pause_all: "Pause all matches",
  maintenance_resume_all: "Resume all matches",
};

/**
 * The maintenance pause of running matches, exactly as the server reports it: "all paused" only once every
 * eligible match is confirmed paused (stored), never before.
 */
export function pauseProgressText(progress) {
  if (!progress) return null;
  const recovering = progress.recovering?.length ?? 0;
  if (recovering) return `Starting up: ${recovering} match${recovering === 1 ? " is" : "es are"} held until the maintenance state is applied`;
  const paused = progress.paused?.length ?? 0;
  const pending = progress.pending?.length ?? 0;
  const failed = progress.failed?.length ?? 0;
  if (progress.desired === "pause") {
    if (progress.complete) return progress.eligible ? `All ${progress.eligible} running matches are paused` : "No match is running; new ones are paused as they start";
    return `Pausing: ${paused} of ${progress.eligible} confirmed paused · ${pending} pending · ${failed} failed (retried automatically)`;
  }
  const held = progress.held?.length ?? 0;
  if (held) return `Resuming: ${held} match${held === 1 ? "" : "es"} still held by maintenance${failed ? ` · ${failed} failed (retried automatically)` : ""}`;
  return null;
}

/** The phase shown to administrators, worked out from the stored state and what is still running. */
export function maintenancePhase(view) {
  const state = view?.maintenance?.effective;
  if (state === "scheduled") return "Scheduled";
  if (state !== "active") return "Operational";
  if (view?.maintenance?.mode === "pause") return view?.pause_progress?.complete ? "Matches paused" : "Pausing matches";
  return view?.readiness?.ready_for_deployment ? "Ready" : "Draining";
}

export default function AdminMaintenance() {
  const { api } = useApp();
  const verifiedRequest = useVerifiedRequest(api);
  const [mode, setMode] = useState("drain");
  const [view, setView] = useState(null);
  const [error, setError] = useState("");
  const [reason, setReason] = useState("");
  const [startsAt, setStartsAt] = useState("");
  const [expectedEnd, setExpectedEnd] = useState("");
  const [confirm, setConfirm] = useState(null);
  const [, tick] = useState(0);

  const load = useCallback(async () => {
    try {
      const { data } = await api.get("/admin/maintenance");
      setView(data);
      setError("");
    } catch (failure) {
      setError(errMsg(failure));
    }
  }, [api]);

  useEffect(() => {
    load();
    const refresh = setInterval(load, 10000);
    const clock = setInterval(() => tick((n) => n + 1), 1000);
    return () => { clearInterval(refresh); clearInterval(clock); };
  }, [load]);

  const m = view?.maintenance;
  const state = m?.effective || "operational";
  const readiness = view?.readiness || {};
  const canManage = Boolean(view?.can_manage);

  const send = async (action) => {
    // An empty field keeps what players see now.
    const body = { action, rev: m.rev, reason: reason.trim() || null, expected_end: toIso(expectedEnd) || (action === "schedule" ? null : m.expected_end) };
    if (action === "schedule") body.starts_at = toIso(startsAt);
    if (action === "reopen") Object.assign(body, { reason: null, expected_end: null });
    if (action === "schedule" || action === "activate") body.mode = mode;
    if (action === "pause_all" || action === "resume_all") Object.assign(body, { reason: null, expected_end: null });
    // Freezing or unfreezing every running match needs a recent sign-in, like pausing one match.
    const verified = action === "pause_all" || action === "resume_all" || body.mode === "pause";
    try {
      const data = verified ? await verifiedRequest({ method: "post", url: "/admin/maintenance", data: body })
        : (await api.post("/admin/maintenance", body)).data;
      setView(data);
      toast.success({ schedule: "Maintenance scheduled", activate: "Maintenance started", update: "Notice updated",
        reopen: "Matchmaking reopened", pause_all: "Pausing every running match",
        resume_all: "Resuming maintenance-paused matches" }[action]);
      setConfirm(null);
    } catch (failure) {
      if (failure?.code !== "reverification_cancelled") toast.error(verificationErrorMessage(failure) || errMsg(failure));
      load();
    }
  };

  const confirmations = {
    activate: { title: "Start maintenance now?", label: "Start maintenance", tone: "danger",
      description: mode === "pause"
        ? "Matchmaking queues are emptied and no new room, join, bot or match start is allowed until you reopen. Every match in progress is then frozen until you resume them or reopen."
        : "Matchmaking queues are emptied and no new room, join, bot or match start is allowed until you reopen. Matches in progress continue to their end." },
    pause_all: { title: "Pause every running match?", label: "Pause all matches", tone: "danger",
      description: "New matches are already blocked. Every match in progress freezes: cards, scores and remaining turn time are kept, players see the maintenance reason. Matches an administrator paused individually stay paused separately." },
    resume_all: { title: "Resume all maintenance-paused matches?", label: "Resume all matches", tone: "default",
      description: "Only the maintenance pause is removed: each match gets a 3-second countdown, then continues with exactly the time it had left. Matches an administrator paused individually stay paused. New matches stay blocked until you reopen." },
    schedule: { title: "Schedule maintenance?", label: "Schedule", tone: "default",
      description: "Players see a countdown. At the start time new matches pause automatically; matches in progress continue." },
    update: { title: "Update the notice?", label: "Update", tone: "default", description: "Players see the new reason and expected end at once." },
    reopen: { title: state === "scheduled" ? "Cancel the scheduled maintenance?" : "Reopen matchmaking?", tone: "default",
      label: state === "scheduled" ? "Cancel schedule" : "Reopen",
      description: m?.mode === "pause"
        ? "New matches can start again and every maintenance-paused match resumes after a 3-second countdown. Matches an administrator paused individually stay paused."
        : "New matches can start again. A deployment's restart drain, if one is running, is not affected." },
  };
  const pending = confirm && confirmations[confirm];
  const untilStart = remaining(m?.starts_at);
  const text = STATE_TEXT[state] || STATE_TEXT.active;

  return (
    <div className="space-y-5" data-testid="admin-maintenance">
      <PageHeader title="Maintenance" testId="admin-maintenance-header"
        description="Persistent maintenance stops new matches until it is reopened. It is separate from a deployment's short restart drain."
        actions={<button type="button" onClick={load} className="rounded-xl border border-white/10 px-3 py-2 text-xs font-semibold text-white/70"><RefreshCw size={13} className="mr-1 inline" />Refresh</button>} />
      {error && <p className="rounded-xl border border-rose-300/25 bg-rose-300/10 p-3 text-sm text-rose-100" role="alert">{error}</p>}
      {view && !view.readable && (
        <p className="rounded-xl border border-rose-300/25 bg-rose-300/10 p-3 text-sm text-rose-100" role="alert" data-testid="maintenance-unreadable">
          The stored maintenance state cannot be read right now. New matches are refused until it can (running matches continue).
        </p>
      )}
      {view && (
        <>
          <section className="grid gap-3 sm:grid-cols-2 xl:grid-cols-4">
            <StatCard label="Maintenance" value={text.label} hint={text.hint} tone={text.tone} icon={Wrench} testId="maintenance-state" />
            <StatCard label="Phase" value={maintenancePhase(view)} icon={Hourglass} testId="maintenance-phase"
              hint={state === "scheduled" && untilStart !== null ? `Starts in ${formatRemaining(untilStart)}` : state === "active" ? `Since ${formatTime(m.activated_at)}` : "—"} />
            <StatCard label="Active matches" value={readiness.active_games} icon={Users}
              hint={Object.entries(readiness.active_games_by_game || {}).map(([g, n]) => `${g.replace("_", " ")}: ${n}`).join(" · ") || "None"} />
            <StatCard label="Ready for deployment" value={readiness.ready_for_deployment ? "Yes" : "No"} icon={CheckCircle2}
              tone={readiness.ready_for_deployment ? "good" : "default"} testId="maintenance-ready"
              hint={readiness.ready_for_deployment ? "Nothing in progress" : "Needs maintenance active and nothing in progress"} />
          </section>

          <section className="rounded-2xl border border-white/10 bg-[#071710]/80 p-4" data-testid="maintenance-readiness">
            <h3 className="text-[10px] font-semibold uppercase tracking-wider text-white/45">Deployment readiness</h3>
            <dl className="mt-3 grid gap-x-6 gap-y-2 text-sm sm:grid-cols-3">
              {[["Starting rooms", readiness.starting_rooms], ["Queued players", readiness.queued_players],
                ["Connected players", readiness.connected_players], ["Settlements pending", readiness.pending_settlements],
                ["Settlements in review", readiness.settlements_in_review],
                ["Restart drain", readiness.draining ? `On (${readiness.drain_seconds_left}s left)` : "Off"],
                ["New matches", readiness.matchmaking_open ? "Open" : "Paused"]].map(([label, value]) => (
                <div key={label} className="flex justify-between gap-3 border-b border-white/5 pb-1">
                  <dt className="text-white/55">{label}</dt><dd className="font-mono text-white">{value ?? "unknown"}</dd>
                </div>
              ))}
            </dl>
          </section>

          {pauseProgressText(view.pause_progress) && (
            <section className={`rounded-2xl border p-4 text-sm ${view.pause_progress.complete ? "border-sky-300/25 bg-sky-300/10 text-sky-50" : "border-amber-200/25 bg-amber-200/10 text-amber-50"}`}
              data-testid="maintenance-pause-progress">
              <p className="font-semibold">{pauseProgressText(view.pause_progress)}</p>
              {(view.pause_progress.failed || []).length > 0 && (
                <p className="mt-1 text-xs">Not yet changed: {view.pause_progress.failed.join(", ")}</p>
              )}
            </section>
          )}

          {m.state !== "operational" && (
            <section className="rounded-2xl border border-white/10 bg-[#071710]/80 p-4 text-sm" data-testid="maintenance-current">
              <p><span className="text-white/55">Players see:</span> {m.reason || "—"}</p>
              <p className="mt-1 text-white/55">Running matches: {m.mode === "pause" ? "paused" : "continue to their end"}</p>
              <p className="mt-1 text-white/55">Start {formatTime(m.starts_at)} · Expected end {formatTime(m.expected_end)} · Changed by {m.changed_by?.username || m.changed_by?.operator || m.changed_by?.source || "—"} at {formatTime(m.changed_at)}</p>
            </section>
          )}

          {canManage ? (
            <section className="space-y-3 rounded-2xl border border-white/10 bg-[#071710]/80 p-4" data-testid="maintenance-controls">
              <label className="block text-[10px] font-semibold uppercase tracking-wider text-white/45">
                Reason shown to players
                <input value={reason} onChange={(e) => setReason(e.target.value)} maxLength={300} placeholder={m.reason || "Scheduled maintenance"}
                  data-testid="maintenance-reason" className="mt-1 w-full rounded-xl border border-white/10 bg-black/20 px-3 py-2 text-sm normal-case tracking-normal text-white outline-none focus:border-amber-200/40" />
              </label>
              <div className="grid gap-3 sm:grid-cols-2">
                {state === "operational" && (
                  <label className="block text-[10px] font-semibold uppercase tracking-wider text-white/45">
                    Start at (for scheduling)
                    <input type="datetime-local" value={startsAt} onChange={(e) => setStartsAt(e.target.value)} data-testid="maintenance-starts-at"
                      className="mt-1 w-full rounded-xl border border-white/10 bg-black/20 px-3 py-2 text-sm text-white" />
                  </label>
                )}
                <label className="block text-[10px] font-semibold uppercase tracking-wider text-white/45">
                  Expected end (optional, shown only)
                  <input type="datetime-local" value={expectedEnd} onChange={(e) => setExpectedEnd(e.target.value)} data-testid="maintenance-expected-end"
                    className="mt-1 w-full rounded-xl border border-white/10 bg-black/20 px-3 py-2 text-sm text-white" />
                </label>
              </div>
              {state !== "active" && (
                <fieldset className="space-y-1 text-xs text-white/80" data-testid="maintenance-mode">
                  <legend className="text-[10px] font-semibold uppercase tracking-wider text-white/45">Matches already running</legend>
                  <label className="mr-4 inline-flex items-center gap-1"><input type="radio" name="maintenance-mode" checked={mode === "drain"} onChange={() => setMode("drain")} /> Let them finish (drain)</label>
                  <label className="inline-flex items-center gap-1"><input type="radio" name="maintenance-mode" checked={mode === "pause"} disabled={!view.pause_enabled}
                    onChange={() => setMode("pause")} data-testid="maintenance-mode-pause" /> Pause them{view.pause_enabled ? "" : " (switched off on this server)"}</label>
                </fieldset>
              )}
              <div className="flex flex-wrap gap-2">
                {state === "operational" && (
                  <button type="button" disabled={!startsAt} onClick={() => setConfirm("schedule")} data-testid="maintenance-schedule-btn"
                    className="rounded-xl border border-amber-200/25 bg-amber-200/10 px-3 py-2 text-xs font-semibold text-amber-50 disabled:opacity-40">
                    <CalendarClock size={13} className="mr-1 inline" />Schedule
                  </button>
                )}
                {state !== "active" && (
                  <button type="button" onClick={() => setConfirm("activate")} data-testid="maintenance-activate-btn"
                    className="rounded-xl border border-rose-300/25 bg-rose-300/15 px-3 py-2 text-xs font-semibold text-rose-50">
                    <Power size={13} className="mr-1 inline" />Start now
                  </button>
                )}
                {state !== "operational" && (
                  <>
                    {state === "active" && m.mode !== "pause" && view.pause_enabled && (
                      <button type="button" onClick={() => setConfirm("pause_all")} data-testid="maintenance-pause-all-btn"
                        className="rounded-xl border border-sky-300/25 bg-sky-300/10 px-3 py-2 text-xs font-semibold text-sky-50">
                        <PauseCircle size={13} className="mr-1 inline" />Pause all matches
                      </button>
                    )}
                    {m.mode === "pause" && (
                      <button type="button" onClick={() => setConfirm("resume_all")} data-testid="maintenance-resume-all-btn"
                        className="rounded-xl border border-emerald-300/25 bg-emerald-300/10 px-3 py-2 text-xs font-semibold text-emerald-50">
                        <PlayCircle size={13} className="mr-1 inline" />Resume all matches
                      </button>
                    )}
                    <button type="button" onClick={() => setConfirm("update")} data-testid="maintenance-update-btn"
                      className="rounded-xl border border-white/10 px-3 py-2 text-xs font-semibold text-white/80">Update notice</button>
                    <button type="button" onClick={() => setConfirm("reopen")} data-testid="maintenance-reopen-btn"
                      className="rounded-xl border border-emerald-300/25 bg-emerald-300/10 px-3 py-2 text-xs font-semibold text-emerald-50">
                      {state === "scheduled" ? "Cancel schedule" : "Reopen matchmaking"}
                    </button>
                  </>
                )}
              </div>
            </section>
          ) : (
            <p className="text-xs text-white/50" data-testid="maintenance-read-only">Only Super Admins and Platform Admins can change maintenance.</p>
          )}

          <section className="rounded-2xl border border-white/10 bg-[#071710]/80 p-4" data-testid="maintenance-history">
            <h3 className="text-[10px] font-semibold uppercase tracking-wider text-white/45">History</h3>
            {(view.history || []).length === 0 ? <p className="mt-2 text-sm text-white/50">No maintenance yet.</p> : (
              <ul className="mt-2 divide-y divide-white/5 text-sm">
                {view.history.map((row, i) => (
                  <li key={`${row.timestamp}-${i}`} className="flex flex-wrap justify-between gap-2 py-1.5">
                    <span>{ACTION_TEXT[row.action] || row.action}{row.reason ? ` — ${row.reason}` : ""}</span>
                    <span className="text-white/50">{row.admin_username || row.operator || (row.source === "server_console" ? "server console" : "server")} · {formatTime(row.timestamp)}</span>
                  </li>
                ))}
              </ul>
            )}
          </section>
        </>
      )}
      {pending && (
        <ConfirmDialog open onOpenChange={(open) => { if (!open) setConfirm(null); }} title={pending.title}
          description={pending.description} confirmLabel={pending.label} tone={pending.tone} onConfirm={() => send(confirm)} />
      )}
    </div>
  );
}
