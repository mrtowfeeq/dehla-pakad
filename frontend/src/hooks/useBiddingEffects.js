import { useEffect, useRef, useState } from "react";
import { sound } from "@/lib/sound";
import { SUIT_NAME, TEAM_NAME } from "@/lib/api";
import { prefersReducedMotion, TRICK_ARRIVE_MS, TRICK_BURST_MS } from "@/hooks/useTableEffects";

export const BIDDING_SEATS = 6;
export const BIDDING_HAND = 8;
// Seat relative to the viewer: 0 is the viewer, 1 the next seat to their right, and so on anti-clockwise.
export const relSeat = (seat, mySeat) => (((seat - (mySeat ?? 0)) % BIDDING_SEATS) + BIDDING_SEATS) % BIDDING_SEATS;

// Bidding's sounds, from the shared sound engine. Dehla Pakad's own sounds (tens, Koth, Grand Slam) are
// never used here.
export const BIDDING_SOUND = {
  bid: "ready",
  skip: "toggle",
  hathBand: "match_start",
  trumpCalled: "notify",
  trumpChosen: "trump",
  turn: "turn",
  warning: "tick",
  roundWon: "normal_win",
  roundLost: "trick_lost",
};

const dealId = (g) => `${g.game_id}:${g.state.round_no}`;
const nameOf = (g, seat) => {
  const p = g.players.find((x) => x.seat === seat);
  return p?.display_name || p?.username || `Seat ${seat + 1}`;
};

// Turns Bidding's authoritative state changes into the deal animation, card sounds, bid and trump sounds and
// announcements. dealtRound feeds useDealConfirmation, so the server starts the first bidding turn only once
// this player has seen the whole deal.
export function useBiddingEffects(g, { localPlays = false } = {}) {
  const st = g?.state;
  const prev = useRef(null);
  const prevWaiting = useRef(false);
  const latestDeal = useRef(null);
  const [shownDeal, setShownDeal] = useState(null);
  const timers = useRef([]);
  const queueEnd = useRef(0);
  const [flying, setFlying] = useState([]);
  const [pending, setPending] = useState(() => Array(BIDDING_SEATS).fill(0));
  const [hidden, setHidden] = useState(() => new Set());
  const [dealing, setDealing] = useState(false);
  const [trickWin, setTrickWin] = useState(null);
  const [announce, setAnnounce] = useState(null);

  const later = (fn, ms) => { timers.current.push(setTimeout(fn, Math.max(0, ms))); };
  const afterDeal = () => Math.max(0, queueEnd.current - performance.now());
  const say = (a) => { const id = Date.now() + Math.random(); setAnnounce({ ...a, id }); later(() => setAnnounce((x) => (x?.id === id ? null : x)), a.ms || 2200); };

  useEffect(() => () => { timers.current.forEach(clearTimeout); sound.stopAll(); }, []);

  // One card at a time from the dealer's right, round and round, the dealer last: eight cards each.
  const scheduleDeal = (dealer, myCards, mySeat) => {
    const rm = prefersReducedMotion();
    const intro = rm ? 0 : 1750;
    const perCard = rm ? 0 : 52;
    let t = afterDeal() + intro;
    const mine = [...myCards];
    setHidden(new Set(myCards));
    setPending(Array(BIDDING_SEATS).fill(BIDDING_HAND));
    setDealing(true);
    if (rm) later(() => sound.play("deal_rapid"), t);
    else {
      later(() => sound.play("shuffle"), afterDeal());
      later(() => sound.play("cut"), afterDeal() + 1150);
      later(() => sound.play("deck_place"), afterDeal() + 1500);
    }
    for (let i = 0; i < BIDDING_SEATS * BIDDING_HAND; i++) {
      const seat = (dealer + 1 + i) % BIDDING_SEATS;
      later(() => {
        const id = `${Date.now()}-${Math.random()}`;
        if (!rm) { setFlying((f) => [...f, { id, seat }]); sound.play("deal", { minGap: 18, gain: 0.8 }); }
        later(() => {
          if (!rm) setFlying((f) => f.filter((x) => x.id !== id));
          setPending((p) => { const q = [...p]; q[seat] = Math.max(0, q[seat] - 1); return q; });
          if (seat === mySeat && mine.length) {
            const c = mine.shift();
            setHidden((h) => { const s = new Set(h); s.delete(c); return s; });
          }
        }, rm ? 0 : 330);
      }, t);
      t += perCard;
    }
    queueEnd.current = performance.now() + t + 360;
    later(() => {
      if (performance.now() >= queueEnd.current - 10) {
        setDealing(false);
        setHidden(new Set());
        setPending(Array(BIDDING_SEATS).fill(0));
        setShownDeal(latestDeal.current);
      }
    }, t + 380);
  };

  useEffect(() => {
    if (!st) return;
    const p = prev.current;
    prev.current = st;
    const waiting = g.turn_phase === "dealing";
    const wasWaiting = prevWaiting.current;
    prevWaiting.current = waiting;
    if (g.status !== "active" && st.phase !== "match_over") return;
    const my = st.my_seat;
    const myTeam = my % 2;
    const sameRound = !!p && p.round_no === st.round_no;
    const deal = dealId(g);

    // A new round is dealt in full before bidding. After a refresh the deal is shown again only while the
    // server is still waiting for it to be seen; otherwise nothing needs animating.
    if (!sameRound && st.phase === "bidding" && (p || waiting)) {
      latestDeal.current = deal;
      scheduleDeal(st.dealer, st.hand, my);
    } else if (latestDeal.current !== deal) {
      latestDeal.current = deal;
      setShownDeal(deal);
    }
    if (!p) return;

    const myAction = (s) => !waiting && ((s.phase === "bidding" && s.bid_turn === my)
      || (s.phase === "playing" && s.turn === my) || (s.phase === "trump_choice" && s.bidder === my));
    const wasMyAction = (s) => !wasWaiting && ((s.phase === "bidding" && s.bid_turn === my)
      || (s.phase === "playing" && s.turn === my) || (s.phase === "trump_choice" && s.bidder === my));

    if (sameRound) {
      // Bids and passes, in order.
      st.bids.slice(p.bids.length).forEach((b, i) => {
        const at = i * 260;
        if (b.bid === 8) {
          later(() => sound.play(BIDDING_SOUND.hathBand), at);
          say({ title: "Hath Band", sub: `${nameOf(g, b.seat)} plays alone for all eight tricks`, kind: "hath_band", ms: 2800 });
        } else if (b.bid) later(() => sound.play(BIDDING_SOUND.bid), at);
        else later(() => sound.play(BIDDING_SOUND.skip, { gain: 0.8 }), at);
      });
      if (p.phase === "bidding" && st.phase !== "bidding" && !st.hath_band && st.contract) {
        say({ title: `Contract ${st.contract}`, sub: `${nameOf(g, st.bidder)} · ${TEAM_NAME[st.bidder % 2]} needs ${st.contract} tricks`, kind: "contract", ms: 2000 });
      }
      if (st.phase === "trump_choice" && p.phase !== "trump_choice") {
        sound.play(BIDDING_SOUND.trumpCalled);
        say({ title: "Trump called", sub: `${nameOf(g, st.trump_caller)} called · ${nameOf(g, st.bidder)} chooses`, kind: "call", ms: 1800 });
      }
      if (!p.trump && st.trump) {
        sound.play(BIDDING_SOUND.trumpChosen);
        sound.play("flip", { delay: 140 });
        say({ title: `Trump · ${SUIT_NAME[st.trump]}`, kind: "trump", suit: st.trump, ms: 1800 });
      }

      const completed = st.tricks_played > p.tricks_played;
      const plays = completed && st.last_trick ? st.last_trick.cards.slice(p.trick.length) : st.trick.slice(p.trick.length);
      plays.forEach(([seat]) => {
        const rel = relSeat(seat, my);
        if (rel === 0) { if (!localPlays) sound.play("place", { delay: 170, minGap: 0 }); }
        else { sound.play("slide", { gain: 0.6, rate: rel <= 2 ? 0.94 : 1.04 }); sound.play("place", { delay: 230, rate: rel <= 2 ? 0.92 : 1.05, minGap: 0 }); }
      });
      if (completed && st.last_trick) {
        const wTeam = st.last_trick.winner % 2;
        later(() => sound.play(wTeam === myTeam ? "trick_won" : "trick_lost"), 650);
        later(() => sound.play("collect"), 1350);
        const win = { id: `${st.round_no}-${st.tricks_played}`, seat: st.last_trick.winner, mine: wTeam === myTeam };
        later(() => { setTrickWin(win); sound.chime(win.mine ? "trick_gain" : "trick_loss"); }, TRICK_ARRIVE_MS);
        later(() => setTrickWin((w) => (w?.id === win.id ? null : w)), TRICK_ARRIVE_MS + TRICK_BURST_MS);
      }
      if (myAction(st) && !(wasMyAction(p) && p.phase === st.phase)) {
        later(() => sound.play(BIDDING_SOUND.turn), (completed ? 1600 : 250) + afterDeal());
      }
    }

    if (st.rounds.length > p.rounds.length) {
      const r = st.rounds[st.rounds.length - 1];
      later(() => sound.play(r.winner_team === myTeam ? BIDDING_SOUND.roundWon : BIDDING_SOUND.roundLost), 1500);
      if (st.phase === "match_over") later(() => sound.chime(st.winner_team === myTeam ? "victory" : "defeat"), 3300);
    } else if (st.phase === "match_over" && p.phase !== "match_over") {
      sound.chime(st.winner_team === myTeam ? "victory" : "defeat");
    }
  }, [st]); // eslint-disable-line react-hooks/exhaustive-deps

  const stop = () => { timers.current.forEach(clearTimeout); timers.current = []; sound.stopAll(); setFlying([]); setTrickWin(null); };
  const dealtRound = st && shownDeal === dealId(g) && !dealing && pending.every((n) => n === 0) ? st.round_no : null;
  return { flying, pending, hidden, dealing, dealtRound, trickWin, announce, stop };
}

// A soft tick each second during the last five seconds of the viewer's own timed decision.
export function useTimerWarning(deadline, active, serverOffsetMs = 0) {
  const last = useRef(null);
  useEffect(() => {
    last.current = null;
    const end = Date.parse(deadline || "");
    if (!active || !Number.isFinite(end)) return undefined;
    const check = () => {
      const left = Math.ceil((end - (Date.now() + serverOffsetMs)) / 1000);
      if (left >= 1 && left <= 5 && last.current !== left) {
        last.current = left;
        sound.play(BIDDING_SOUND.warning, { gain: left <= 2 ? 1 : 0.7 });
      }
    };
    check();
    const t = setInterval(check, 200);
    return () => clearInterval(t);
  }, [deadline, active, serverOffsetMs]);
}
