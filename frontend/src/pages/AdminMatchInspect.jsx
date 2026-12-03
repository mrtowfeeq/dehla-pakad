import { useCallback, useEffect, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { ArrowLeft, Bot, Eye, Mic, MicOff, RefreshCw, ShieldCheck, Users, Wifi, WifiOff } from "lucide-react";
import { PageHeader } from "@/components/admin/PageHeader";
import { useApp } from "@/context/AppContext";
import { can } from "@/lib/adminAccess";
import { TEAM_NAME } from "@/lib/api";
import { gameName } from "@/lib/games";
import { voiceCapacityText } from "@/lib/voiceCapacity";

const SUIT = { S: "♠ Spades", H: "♥ Hearts", D: "♦ Diamonds", C: "♣ Clubs" };
const time = (value) => (value && !Number.isNaN(Date.parse(value)) ? new Date(value).toLocaleTimeString() : "—");

function secondsUntil(deadline, offsetMs, now) {
  const at = Date.parse(deadline || "");
  return Number.isFinite(at) ? Math.max(0, Math.round((at - (now + offsetMs)) / 1000)) : null;
}

/** One message per kind of failure: never "not live" for an error that is not about the match. */
export function inspectErrorMessage(failure) {
  const response = failure?.response;
  const detail = response?.data?.detail;
  if (detail && typeof detail === "object" && typeof detail.message === "string") return detail.message;  // match_not_live, seated_administrator
  if (!response) return "The server could not be reached. Check your connection and try again.";
  if (response.status === 401) return "Your session has expired. Sign in again.";
  if (response.status === 403) return "Your role does not allow match inspection.";
  if (response.status === 404) return "The server does not offer match inspection. It may be running an older version: restart or update the backend.";
  return `Unexpected server error (${response.status}). Try again; if it continues, check the server logs.`;
}

function Fact({ label, value, testId }) {
  return (
    <div className="min-w-0 rounded-xl border border-white/10 bg-black/20 px-3 py-2" data-testid={testId}>
      <div className="text-[10px] font-semibold uppercase tracking-wider text-white/45">{label}</div>
      <div className="mt-0.5 truncate text-sm font-semibold text-white">{value ?? "—"}</div>
    </div>
  );
}

function eventLine(event, nameOf) {
  const who = event.seat !== null && event.seat !== undefined ? nameOf(event.seat) : null;
  const d = event.data || {};
  const parts = [event.type.replaceAll("_", " ")];
  if (who) parts.push(`· ${who}`);
  if (d.card) parts.push(`· ${d.card}`);
  if (d.suit) parts.push(`· ${SUIT[d.suit] || d.suit}`);
  if (d.bid !== undefined) parts.push(`· bid ${d.bid}`);
  if (d.contract !== undefined && d.contract !== null) parts.push(`· contract ${d.contract}`);
  if (d.winner !== undefined && d.winner !== null) parts.push(`· won by ${nameOf(d.winner)}`);
  if (d.declare !== undefined) parts.push(d.declare ? "· declared" : "· declined");
  return parts.join(" ");
}

/** Read-only supervision of one live match. Public facts only: no hand, no deck, and no control that
 * changes cards, scores, turns or the result. */
export default function AdminMatchInspect({ gameId }) {
  const { api, me } = useApp();
  const [data, setData] = useState(null);
  const [error, setError] = useState("");
  const [now, setNow] = useState(() => Date.now());
  const offset = useRef(0);

  const load = useCallback(async () => {
    const started = Date.now();
    try {
      const { data: view } = await api.get(`/admin/matches/${encodeURIComponent(gameId)}/inspect`);
      const server = Date.parse(view?.server_time || "");
      if (Number.isFinite(server)) offset.current = server - (started + Date.now()) / 2;
      setData(view);
      setError("");
    } catch (failure) {
      setError(inspectErrorMessage(failure));
    }
  }, [api, gameId]);

  useEffect(() => {
    load();
    const poll = setInterval(load, 5000);
    const tick = setInterval(() => setNow(Date.now()), 1000);
    return () => { clearInterval(poll); clearInterval(tick); };
  }, [load]);

  const back = <Link to="/admin/live-matches" className="inline-flex items-center gap-1 rounded-xl border border-white/10 px-3 py-2 text-xs font-semibold text-white/70"><ArrowLeft size={13} /> Live matches</Link>;
  if (!data) {
    return (
      <div className="space-y-4" data-testid="admin-match-inspect">
        <PageHeader title="Match inspection" actions={back} />
        {error ? <p className="rounded-xl border border-rose-300/25 bg-rose-300/10 p-3 text-sm text-rose-100" role="alert" data-testid="inspect-error">{error}</p>
          : <p className="text-white/50">Loading…</p>}
      </div>
    );
  }

  const st = data.state || {};
  const bidding = data.game_type === "bidding";
  const players = data.players || [];
  const nameOf = (seat) => players.find((p) => p.seat === seat)?.display_name || `Seat ${Number(seat) + 1}`;
  const turnLeft = secondsUntil(data.turn_grace_deadline && data.turn_phase === "grace" ? data.turn_grace_deadline : data.turn_deadline, offset.current, now);
  const nextRound = secondsUntil(data.next_round_at, offset.current, now);
  const scores = Array.isArray(st.scores) ? st.scores : [];
  const tricksWon = Array.isArray(st.tricks_won) ? st.tricks_won : [];
  const tens = Array.isArray(st.tens_count) ? st.tens_count : null;
  const voice = data.voice || {};
  const active = Array.isArray(st.active_seats) ? new Set(st.active_seats) : null;

  return (
    <div className="space-y-4" data-testid="admin-match-inspect">
      <PageHeader title={`Match ${data.room_code || ""}`} testId="inspect-header"
        description={`${gameName(data.game_type)} · ${data.is_public ? "Public" : "Private"}${data.stake ? ` · ${data.stake.name}, ${data.stake.entry} coins` : ""} · read only, updated every 5 seconds`}
        actions={<div className="flex flex-wrap gap-2">{back}
          {can(me, "admin:spectate") && <Link to={`/admin/spectate/${encodeURIComponent(gameId)}`} className="inline-flex items-center gap-1 rounded-xl border border-white/10 px-3 py-2 text-xs font-semibold text-white/80" data-testid="inspect-spectate"><Eye size={13} /> Spectate</Link>}
          <button type="button" onClick={load} className="inline-flex items-center gap-1 rounded-xl border border-white/10 px-3 py-2 text-xs font-semibold text-white/70"><RefreshCw size={13} /> Refresh</button></div>} />
      {error && <p className="rounded-xl border border-amber-200/25 bg-amber-200/10 p-3 text-xs text-amber-50" role="alert">Last refresh failed: {error}. Showing the previous data.</p>}
      {data.pause && (
        <p className="rounded-xl border border-sky-300/25 bg-sky-300/10 p-3 text-xs text-sky-50" data-testid="inspect-pause">
          {data.pause.resuming ? "Resuming (countdown running)." : "Paused."}{" "}
          {Object.entries(data.pause.holds || {}).map(([kind, hold]) => `${kind === "admin" ? `Administrator${hold.by ? ` ${hold.by}` : ""}` : "Maintenance"}: ${hold.reason}`).join(" · ")}
          {Number.isFinite(data.pause.remaining_seconds) ? ` · ${Math.ceil(data.pause.remaining_seconds)} s left on the stopped timer` : ""}
        </p>
      )}

      <section className="grid grid-cols-2 gap-2 sm:grid-cols-3 lg:grid-cols-6" data-testid="inspect-facts">
        <Fact label="Score" value={`${TEAM_NAME[0]} ${scores[0] ?? 0} – ${scores[1] ?? 0} ${TEAM_NAME[1]}`} testId="inspect-score" />
        <Fact label={bidding ? "Target lead" : "Target"} value={st.target} />
        <Fact label="Round" value={st.round_no} />
        <Fact label="Phase" value={String(st.phase || "—").replaceAll("_", " ")} />
        <Fact label="Trump" value={st.trump ? SUIT[st.trump] : bidding && st.hath_band ? "None (Hath Band)" : "Not chosen"} />
        <Fact label={data.next_round_at ? "Next round in" : "Turn"} testId="inspect-turn"
          value={data.next_round_at ? `${nextRound ?? "—"}s` : data.turn_seat !== null && data.turn_seat !== undefined ? `${nameOf(data.turn_seat)}${turnLeft !== null ? ` · ${turnLeft}s${data.turn_phase === "grace" ? " (grace)" : ""}` : ""}` : "—"} />
        {bidding && <Fact label="Contract" value={st.contract ? `${st.contract} by ${nameOf(st.bidder)}` : "Bidding"} />}
        <Fact label="Started" value={time(data.created_at)} />
        <Fact label="Last action" value={time(data.last_action_at)} />
        <Fact label="Turn timer" value={data.turn_duration ? `${data.turn_duration}s` : "—"} />
      </section>

      <section className="grid gap-3 md:grid-cols-2" data-testid="inspect-teams">
        {[0, 1].map((team) => (
          <div key={team} className={`rounded-2xl border p-3 ${team === 0 ? "border-sky-300/25" : "border-amber-300/25"}`} data-testid={`inspect-team-${team}`}>
            <div className="flex items-baseline justify-between gap-2">
              <h2 className={`text-xs font-bold uppercase tracking-wider ${team === 0 ? "text-sky-300" : "text-amber-300"}`}>{TEAM_NAME[team]}</h2>
              <span className="text-xs text-white/60">{scores[team] ?? 0} pts · {tricksWon[team] ?? 0} tricks{tens ? ` · ${tens[team] ?? 0} tens` : ""}</span>
            </div>
            <ul className="mt-2 space-y-1.5">
              {players.filter((p) => p.team === team).map((p) => (
                <li key={p.seat} data-testid={`inspect-player-${p.seat}`}
                  className={`flex items-center gap-2 rounded-xl border px-2.5 py-2 text-sm ${data.turn_seat === p.seat ? "border-amber-200/60 bg-amber-200/10" : "border-white/5 bg-white/[0.03]"} ${active && !active.has(p.seat) ? "opacity-55" : ""}`}>
                  <span className="w-12 shrink-0 text-[10px] text-white/45">Seat {p.seat + 1}</span>
                  <span className="min-w-0 flex-1 truncate font-semibold">{p.display_name}{p.is_bot && <Bot size={12} className="ml-1 inline text-white/50" aria-label="bot" />}</span>
                  <span className="shrink-0 text-xs text-white/60" data-testid={`inspect-cards-left-${p.seat}`}>{p.cards_left ?? "—"} cards</span>
                  {p.is_bot ? null : p.online
                    ? <Wifi size={13} className="shrink-0 text-emerald-300" aria-label="connected" />
                    : <WifiOff size={13} className="shrink-0 text-rose-300" aria-label="disconnected" />}
                </li>
              ))}
            </ul>
          </div>
        ))}
      </section>

      <section className="grid gap-3 md:grid-cols-3">
        <div className="rounded-2xl border border-white/10 p-3" data-testid="inspect-trick">
          <h2 className="text-xs font-bold uppercase tracking-wider text-white/55">Current trick</h2>
          <p className="mt-2 text-sm">{(st.trick || []).length ? st.trick.map(([seat, card]) => `${nameOf(seat)}: ${card}`).join(" · ") : "No cards on the table"}</p>
          {st.last_trick?.cards && <p className="mt-2 text-xs text-white/55">Last trick: {st.last_trick.cards.map(([, card]) => card).join(" · ")} — won by {nameOf(st.last_trick.winner)}</p>}
        </div>
        <div className="rounded-2xl border border-white/10 p-3" data-testid="inspect-spectators">
          <h2 className="inline-flex items-center gap-1 text-xs font-bold uppercase tracking-wider text-white/55"><Users size={12} /> Watching</h2>
          <p className="mt-2 text-sm">{data.spectators?.ordinary ?? 0} spectator{data.spectators?.ordinary === 1 ? "" : "s"}{data.spectators_enabled ? "" : " · spectators off in this room"}</p>
          <ul className="mt-1 space-y-0.5 text-xs text-amber-100">
            {(data.spectators?.admins || []).map((admin, index) => <li key={index}><ShieldCheck size={11} className="mr-1 inline" />{admin.display_name}</li>)}
          </ul>
        </div>
        <div className="rounded-2xl border border-white/10 p-3" data-testid="inspect-voice">
          <h2 className="text-xs font-bold uppercase tracking-wider text-white/55">Voice</h2>
          <p className="mt-1 text-[11px] text-white/45">{voiceCapacityText(voice)}</p>
          {(voice.participants || []).length === 0 ? <p className="mt-2 text-sm text-white/50">Nobody in voice</p> : (
            <ul className="mt-2 space-y-1 text-sm">
              {voice.participants.map((p, index) => (
                <li key={index} className="flex items-center gap-2">
                  {p.muted ? <MicOff size={12} className="text-white/45" /> : <Mic size={12} className={p.speaking ? "text-emerald-300" : "text-white/70"} />}
                  <span className="min-w-0 flex-1 truncate">{p.display_name}</span>
                  <span className="text-[10px] text-white/45">{p.administrator ? "Administrator" : p.role === "player" ? "Player" : "Spectator"}</span>
                </li>
              ))}
            </ul>
          )}
        </div>
      </section>

      <section className="rounded-2xl border border-white/10 p-3" data-testid="inspect-events">
        <h2 className="text-xs font-bold uppercase tracking-wider text-white/55">Recent events</h2>
        {(data.events || []).length === 0 ? <p className="mt-2 text-sm text-white/50">No events recorded yet.</p> : (
          <ol className="mt-2 max-h-72 space-y-0.5 overflow-y-auto font-mono text-[11px] text-white/70">
            {[...data.events].reverse().map((event, index) => (
              <li key={index}><span className="text-white/40">{time(event.at)}</span> {eventLine(event, nameOf)}</li>
            ))}
          </ol>
        )}
      </section>
    </div>
  );
}
