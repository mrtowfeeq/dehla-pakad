import { useEffect, useRef } from "react";
import { sound } from "@/lib/sound";
import { prefersReducedMotion } from "@/hooks/useTableEffects";
import { BIDDING_SOUND } from "@/hooks/useBiddingEffects";

// Public Bidding sounds for someone watching, worked out from consecutive public snapshots: the deal, bids
// and passes, Hath Band, trump called and chosen, cards, trick collection, round and match end. Every sound
// is the same whichever team it favours, and there are none of the players' own ones (turn, timer warning,
// won or lost). Dehla Pakad's own sounds are never used.
// The first snapshot, and the first new one after a reconnect, is only a starting point and stays silent.
export function useBiddingSpectatorSounds(snapshot, connected) {
  const prev = useRef(null);
  const offline = useRef(null);
  const watching = useRef(null);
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
    if (p && st.seq <= p.seq) return;
    prev.current = st;
    if (!p) return;

    if (st.round_no !== p.round_no) {
      if (st.round_no !== p.round_no + 1 || st.phase !== "bidding") return; // missed updates
      if (prefersReducedMotion()) later("deal_rapid", 0);
      else { later("shuffle", 0); later("cut", 1150); later("deck_place", 1500); later("deal_rapid", 1750); }
      return;
    }
    if (st.tricks_played > p.tricks_played + 1) return; // missed updates

    (st.bids || []).slice((p.bids || []).length).forEach((b, i) => {
      later(b.bid === 8 ? BIDDING_SOUND.hathBand : b.bid ? BIDDING_SOUND.bid : BIDDING_SOUND.skip, i * 260);
    });
    if (st.phase === "trump_choice" && p.phase !== "trump_choice") sound.play(BIDDING_SOUND.trumpCalled);
    if (!p.trump && st.trump) { sound.play(BIDDING_SOUND.trumpChosen); sound.play("flip", { delay: 140 }); }

    const completed = st.tricks_played > p.tricks_played && st.last_trick;
    const plays = completed ? [...st.last_trick.cards.slice(p.trick.length), ...st.trick] : st.trick.slice(p.trick.length);
    plays.forEach(() => { sound.play("slide", { gain: 0.6 }); sound.play("place", { delay: 230, minGap: 0 }); });
    if (completed) later("collect", 1350);

    const ended = st.rounds.length > p.rounds.length;
    if (ended) later(BIDDING_SOUND.roundWon, 1500);
    if (st.phase === "match_over" && p.phase !== "match_over") {
      timers.current.push(setTimeout(() => sound.chime("victory"), ended ? 3300 : 0));
    }
  }, [snapshot, connected]); // eslint-disable-line react-hooks/exhaustive-deps
}
