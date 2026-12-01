import { useEffect, useRef } from "react";
import { sound } from "@/lib/sound";
import { cardRank } from "@/lib/api";
import { prefersReducedMotion, TEN_LAND_MS, TEN_STAGGER_MS } from "@/hooks/useTableEffects";

const ROUND_SOUND = { normal: "normal_win", koth: "koth_won", grand_slam: "gs_won" };

// Public table sounds for someone watching a match, worked out from consecutive public snapshots with the
// same timing as the player table (useTableEffects). Every sound is the same whichever team it favours, and
// there are no personal ones (turn, won/lost, coins, connection changes).
//
// snapshot: the match being watched, or null when there is none (loading, access removed, another match).
// The first snapshot, and the first new one after a reconnect, is only a starting point and stays silent.
export function useSpectatorSounds(snapshot, connected) {
  const prev = useRef(null);      // the last state that sounds were worked out from
  const offline = useRef(null);   // the snapshot on show while disconnected: too old to start from
  const watching = useRef(null);  // the match whose sounds may be playing
  const timers = useRef([]);

  const later = (key, ms, options) => { timers.current.push(setTimeout(() => sound.play(key, options), ms)); };
  const stop = () => {
    timers.current.forEach(clearTimeout);
    timers.current = [];
    prev.current = null;
    if (watching.current) sound.stopAll();
    watching.current = null;
  };

  useEffect(() => stop, []); // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    if (!snapshot || snapshot.status === "cancelled" || (watching.current && watching.current !== snapshot.game_id)) stop();
    if (!snapshot || snapshot.status === "cancelled") return;
    watching.current = snapshot.game_id;
    if (!connected) {
      offline.current = snapshot;
      prev.current = null;
      return;
    }
    if (snapshot === offline.current) return;
    offline.current = null;

    const st = snapshot.state;
    const p = prev.current;
    if (p && st.seq <= p.seq) return; // repeated (e.g. the viewer count changed) or older
    prev.current = st;
    if (!p) return;

    if (st.round_no !== p.round_no) {
      if (st.round_no !== p.round_no + 1 || st.phase !== "trump_select") return; // missed updates
      if (prefersReducedMotion()) {
        later("deal_rapid", 0);
      } else {
        later("shuffle", 0);
        later("cut", 1150);
        later("deck_place", 1500);
        later("deal_rapid", 1750);
      }
      return;
    }
    if (st.tricks_played > p.tricks_played + 1) return; // missed updates

    if (!p.trump && st.trump) {
      sound.play("trump");
      sound.play("flip", { delay: 140 });
      later("deal_rapid", 420, { gain: 0.6 });
    }

    const completed = st.tricks_played > p.tricks_played && st.last_trick;
    const plays = completed ? [...st.last_trick.cards.slice(p.trick.length), ...st.trick] : st.trick.slice(p.trick.length);
    plays.forEach(() => {
      sound.play("slide", { gain: 0.6 });
      sound.play("place", { delay: 230, minGap: 0 });
    });
    if (completed) {
      later("collect", 1350);
      const tens = st.last_trick.cards.filter(([, card]) => cardRank(card) === "10").length;
      if (tens) {
        later("ten", 900);
        const team = st.last_trick.winner % 2;
        const count = (state) => state.tens[0].length + state.tens[1].length;
        const landed = 900 + TEN_LAND_MS + (tens - 1) * TEN_STAGGER_MS + 150;
        if (count(st) === 4 && count(p) < 4) later("fourth_ten", landed);
        else if (p.tens[team].length < 3 && st.tens[team].length >= 3) later("third_ten", landed);
      }
    }

    if (st.phase === "koth_decision" && p.phase !== "koth_decision") later("koth_available", 1100);
    if (st.koth !== null && p.koth === null) later("koth_declared", 150);
    if (st.phase === "gs_decision" && p.phase !== "gs_decision") later("gs_available", 1100);
    if (st.gs_declared !== null && p.gs_declared === null) later("gs_declared", 150);

    const ended = st.rounds.length > p.rounds.length;
    if (ended) later(ROUND_SOUND[st.rounds[st.rounds.length - 1].type] || "normal_win", 1500);
    if (st.phase === "match_over" && p.phase !== "match_over") {
      timers.current.push(setTimeout(() => sound.chime("victory"), ended ? 3300 : 0));
    }
  }, [snapshot, connected]); // eslint-disable-line react-hooks/exhaustive-deps
}
