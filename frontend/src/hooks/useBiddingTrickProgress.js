import { useEffect, useRef, useState } from "react";
import { TRICK_ARRIVE_MS, prefersReducedMotion } from "@/hooks/useTableEffects";
import { BIDDING_HAND } from "@/hooks/useBiddingEffects";

// Bidding scoreboard: tricks won against the tricks each team needs this round. Visual only; the server's
// state decides everything, this only paces how the newest trick is shown.

export const PROGRESS_PULSE_MS = 1100;     // the winning team's glow after an ordinary trick
export const PROGRESS_COMPLETE_MS = 1600;  // a little stronger when a team reaches its target

// Tricks each team needs, [team A, team B], once the bidding is over; null before. The bidding team needs
// its bid (all eight in Hath Band), the other team enough to stop it: one more than the tricks left over.
export function requiredTricks(st) {
  if (!st || st.phase === "bidding" || st.bidder === null || st.bidder === undefined || !st.contract) return null;
  const team = st.bidder % 2;
  const bid = st.hath_band ? BIDDING_HAND : st.contract;
  const need = [0, 0];
  need[team] = bid;
  need[1 - team] = BIDDING_HAND + 1 - bid;
  return need;
}

// The team that won the one trick completed between two states, or null when the change is anything else
// (first state, a duplicate, a new round, a refresh or reconnect that skipped tricks).
function newTrickWinner(seen, st) {
  if (!seen || !st || seen.round !== st.round_no || st.tricks_played !== seen.played + 1) return null;
  const won = st.tricks_won || [0, 0];
  const a = won[0] - seen.won[0];
  const b = won[1] - seen.won[1];
  if (a === 1 && b === 0) return 0;
  if (a === 0 && b === 1) return 1;
  return null;
}

// What the scoreboard shows: `shown` holds each team's count, the newest trick added only when its cards
// reach the winner (with the existing collection animation); `pulse` marks the team to glow then; `pending`
// is true while a newly won trick is still on its way, so overlays can wait for the last one.
export function useBiddingTrickProgress(st) {
  const seen = useRef(null);
  const timers = useRef([]);
  const [anim, setAnim] = useState({ held: null, pulse: null });
  const key = st ? `${st.round_no}:${st.tricks_played}:${(st.tricks_won || []).join(",")}` : "";

  useEffect(() => () => { timers.current.forEach(clearTimeout); }, []);

  // The render that brings a newly won trick comes before the effect below, so hold it back here too.
  const freshTeam = prefersReducedMotion() ? null : newTrickWinner(seen.current, st);

  useEffect(() => {
    if (!st) return;
    const before = seen.current;
    seen.current = { round: st.round_no, played: st.tricks_played, won: [...(st.tricks_won || [0, 0])] };
    if (before && before.round === st.round_no && before.played === st.tricks_played
      && before.won[0] === seen.current.won[0] && before.won[1] === seen.current.won[1]) return;  // duplicate
    timers.current.forEach(clearTimeout);
    timers.current = [];
    const team = prefersReducedMotion() ? null : newTrickWinner(before, st);
    if (team === null) { setAnim({ held: null, pulse: null }); return; }  // show the server's numbers at once
    const id = `${st.round_no}-${st.tricks_played}`;
    const need = requiredTricks(st);
    const complete = !!need && st.tricks_won[team] >= need[team];
    setAnim({ held: { id, team }, pulse: null });
    timers.current.push(setTimeout(() => setAnim({ held: null, pulse: { id, team, complete } }), TRICK_ARRIVE_MS));
    timers.current.push(setTimeout(() => setAnim((a) => (a.pulse?.id === id ? { ...a, pulse: null } : a)),
      TRICK_ARRIVE_MS + (complete ? PROGRESS_COMPLETE_MS : PROGRESS_PULSE_MS)));
  }, [key]); // eslint-disable-line react-hooks/exhaustive-deps

  const heldTeam = anim.held ? anim.held.team : freshTeam;
  const won = st?.tricks_won || [0, 0];
  const shown = won.map((n, team) => (team === heldTeam ? Math.max(0, n - 1) : n));
  return { shown, pulse: anim.pulse, pending: heldTeam !== null && heldTeam !== undefined };
}
