import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { motion, AnimatePresence } from "framer-motion";
import { Bot, Crown, Flag, Home, Plus, Trophy, WifiOff } from "lucide-react";
import { CardBack, PlayingCard } from "@/components/PlayingCard";
import { PlayerAvatar } from "@/components/PlayerAvatar";
import { TurnTimer } from "@/components/game/TurnTimer";
import { Burst } from "@/components/game/Effects";
import { SUIT_NAME, SUIT_SYMBOL, TEAM_NAME, cardSuit, isRed } from "@/lib/api";
import { CoinIcon, formatCoins } from "@/components/coins/Coins";
import { BIDDING_HAND, relSeat } from "@/hooks/useBiddingEffects";
import { requiredTricks } from "@/hooks/useBiddingTrickProgress";

export const BID_SECONDS = 15;
const SUITS = ["S", "H", "D", "C"];
const tl = (team) => (team === 0 ? "a" : "b");
export const playerName = (players, seat) => {
  const p = players.find((x) => x.seat === seat);
  return p?.display_name || p?.username || `Seat ${(seat ?? 0) + 1}`;
};

// ---------- long names ----------
// Display names may be up to 40 characters. Where room is tight a name is first shrunk a little, then
// shortened (see nameForms); the full name stays in the title and, on a shortened seat name, a tap shows it.
export function shortName(name) {
  const words = String(name || "").trim().split(/\s+/).filter(Boolean);
  return words.length < 2 ? String(name || "") : `${words[0]} ${words[words.length - 1][0].toUpperCase()}.`;
}
// For one-line badges with no room to spare: the short form for long names, the first 12 letters at most.
export function briefName(name, max = 14) {
  const full = String(name || "");
  if (full.length <= max) return full;
  const short = shortName(full);
  return short.length <= max ? short : `${short.slice(0, max - 1)}…`;
}
// A seat's name for one-line text on the table (banners, the bid panel, status lines).
export const seatName = (players, seat) => briefName(playerName(players, seat));

const FIT_STEPS = [1, 0.92, 0.84];
// Width of a line of text in the element's own font at a given size (a hidden copy, so it matches exactly).
function textWidth(text, style, px) {
  const probe = document.createElement("span");
  Object.assign(probe.style, {
    position: "absolute", visibility: "hidden", whiteSpace: "nowrap", left: "-9999px", top: "0",
    fontFamily: style.fontFamily, fontWeight: style.fontWeight, fontStyle: style.fontStyle,
    letterSpacing: style.letterSpacing, textTransform: style.textTransform, fontSize: `${px}px`,
  });
  probe.textContent = text;
  document.body.appendChild(probe);
  const width = probe.getBoundingClientRect().width;
  probe.remove();
  return width;
}

// The forms a name may take where room is tight, longest first: the full name, first word and last
// initial ("Mohammed Towfeeq Ahmad" -> "Mohammed A."), then the first word alone.
export function nameForms(name) {
  const full = String(name || "");
  const words = full.trim().split(/\s+/).filter(Boolean);
  return [...new Set([full, shortName(full), words[0] || full])];
}

// One line of text that fits its box, whose size never changes: the class's own size if it fits, else a
// little smaller, else a shorter form of the name; a name still too long (one long word) glides slowly
// side to side so all of it can be read (still and clipped for reduced motion). The full name is in the
// title, and with tapToShow a tap on a shortened or gliding name shows it.
export function FitName({ text, className = "", testId, tapToShow = false }) {
  const ref = useRef(null);
  const [fit, setFit] = useState({ px: null, shown: null, shift: 0 });
  const [showFull, setShowFull] = useState(false);
  const tipRef = useRef(null);
  const [nudge, setNudge] = useState(0);
  useLayoutEffect(() => {
    const el = ref.current;
    if (!el) return undefined;
    const measure = () => {
      const room = el.clientWidth;
      if (!room) return;  // not laid out (tests): the plain name
      const style = window.getComputedStyle(el);
      const base = parseFloat(style.fontSize) || 11;  // the box keeps the class's size; the fitted size is on the text inside
      const forms = nameForms(text);
      let next = null;
      for (const form of forms) {
        for (const step of FIT_STEPS) {
          if (!next && textWidth(form, style, base * step) <= room + 0.5) {
            next = { px: step === 1 ? null : base * step, shown: form === text ? null : form, shift: 0 };
          }
        }
      }
      if (!next) {
        const px = base * FIT_STEPS[FIT_STEPS.length - 1];
        const form = forms[forms.length - 1];
        next = { px, shown: form === text ? null : form, shift: Math.ceil(textWidth(form, style, px) - room + 2) };
      }
      setFit((f) => (f.px === next.px && f.shown === next.shown && f.shift === next.shift ? f : next));
    };
    measure();
    const ro = typeof ResizeObserver !== "undefined" ? new ResizeObserver(measure) : null;
    ro?.observe(el);
    document.fonts?.ready?.then(measure).catch(() => {});
    return () => ro?.disconnect();
  }, [text]);
  // Keep the full-name bubble on screen for seats at the edges.
  useLayoutEffect(() => {
    const tip = tipRef.current;
    if (!showFull || !tip) { setNudge(0); return; }
    const r = tip.getBoundingClientRect();
    const vw = document.documentElement.clientWidth || window.innerWidth;
    setNudge(r.left < 4 ? 4 - r.left : r.right > vw - 4 ? vw - 4 - r.right : 0);
  }, [showFull]);
  useEffect(() => {
    if (!showFull) return undefined;
    const t = setTimeout(() => setShowFull(false), 2500);
    return () => clearTimeout(t);
  }, [showFull]);
  const shown = fit.shown ?? text;
  const tappable = tapToShow && (fit.shown !== null || fit.shift > 0);
  return (
    <span className="relative block min-w-0">
      <span ref={ref} className={`block overflow-hidden whitespace-nowrap ${fit.shift ? "name-glide-box" : "text-ellipsis"} ${className}`}
        title={text} data-testid={testId} data-full-name={text}
        onClick={tappable ? (e) => { e.stopPropagation(); setShowFull((v) => !v); } : undefined}>
        <span className={fit.shift ? "name-glide inline-block" : ""}
          style={{ ...(fit.px ? { fontSize: `${fit.px}px` } : null), ...(fit.shift ? { "--name-shift": `-${fit.shift}px` } : null) }}>{shown}</span>
      </span>
      {tappable && showFull && (
        <span ref={tipRef} style={{ marginLeft: nudge }} className="pointer-events-none absolute bottom-full left-1/2 z-40 mb-1 -translate-x-1/2 whitespace-nowrap rounded-md border border-white/15 bg-black/90 px-2 py-0.5 text-[10px] font-semibold text-white shadow-lg"
          role="tooltip" data-testid={testId ? `${testId}-full` : undefined}>{text}</span>
      )}
    </span>
  );
}

// Who acts now (and owns the timer), or null. While the server waits for the deal to be seen, nobody.
export function actingSeat(st, turnPhase) {
  if (!st || turnPhase === "dealing") return null;
  if (st.phase === "bidding") return st.bid_turn;
  if (st.phase === "trump_choice") return st.bidder;
  if (st.phase === "playing") return st.turn;
  return null;
}

export const timerSeconds = (st, cardSeconds) => (st?.phase === "bidding" || st?.phase === "trump_choice" ? BID_SECONDS : cardSeconds);

// The latest bid or pass of a seat this round: 6, 7, 8, "pass" or null.
export function lastBidOf(st, seat) {
  const row = [...(st.bids || [])].reverse().find((b) => b.seat === seat);
  if (!row) return null;
  return row.bid || "pass";
}

export const isSittingOut = (st, seat) => !!st.hath_band && Array.isArray(st.active_seats) && !st.active_seats.includes(seat);

// ---------- seats ----------
export function BiddingSeat({ player, st, mySeat, acting, pending = 0, highlight = false, reaction = null, compact = false,
  timer = null, spectator = false }) {
  const rel = relSeat(player.seat, mySeat);
  const team = player.team ?? player.seat % 2;
  const myTeam = (mySeat ?? 0) % 2;
  const isTurn = acting === player.seat;
  const out = isSittingOut(st, player.seat);
  const bid = st.phase === "bidding" ? lastBidOf(st, player.seat) : null;
  const isBidder = st.bidder === player.seat && st.phase !== "bidding";
  const count = Math.max(0, (st.hand_counts?.[player.seat] ?? 0) - pending);
  const relation = spectator ? TEAM_NAME[team] : rel === 0 ? "You" : team === myTeam ? "Teammate" : "Opponent";
  const name = rel === 0 && !spectator ? "You" : player.display_name || player.username;
  return (
    <div data-testid={`player-seat-${player.seat}`} data-team={team} data-sitting-out={out ? "true" : undefined}
      title={`${player.display_name || player.username} · ${TEAM_NAME[team]}${out ? " · sitting out (Hath Band)" : ""}`}
      className={`seat-panel relative ${timer ? "z-20" : ""} flex ${compact ? "flex-row gap-1.5 px-2 py-1 max-w-[128px]" : "flex-col gap-0.5 px-1 py-1 w-[64px] sm:gap-1 sm:px-1.5 sm:py-1.5 sm:w-[100px]"} items-center rounded-2xl border transition-[border-color,box-shadow,opacity,filter] duration-300
        ${team === 0 ? "border-sky-300/30" : "border-amber-300/30"}
        ${isTurn ? "seat-panel-active border-amber-200/90 shadow-[0_0_24px_-3px_rgba(251,191,36,.6)]" : "bg-[#07120d]/75 shadow-[0_10px_28px_-18px_rgba(0,0,0,.9)]"}
        ${highlight ? "border-amber-200 shadow-[0_0_30px_4px_rgba(251,191,36,.55)]" : ""}
        ${out ? "opacity-45 grayscale" : ""}`}>
      {timer}
      <span className={`absolute inset-x-3 top-0 h-[3px] rounded-b-full ${team === 0 ? "bg-sky-400/80" : "bg-amber-400/80"}`} aria-hidden="true" />
      <div className="relative shrink-0">
        <div className={player.online ? "" : "grayscale opacity-60"}>
          <PlayerAvatar user={player} size={compact ? 28 : 30} ring={`ring-[3px] ring-team-${tl(team)} ${isTurn ? "turn-pulse" : ""}`} />
        </div>
        {st.dealer === player.seat && <span className="absolute -left-1.5 -top-1.5 flex h-[18px] w-[18px] items-center justify-center rounded-full bg-amber-300 text-[9px] font-black text-slate-950 shadow" data-testid={`dealer-badge-${player.seat}`} aria-label="Dealer">D</span>}
        {!player.online && <span className="absolute -bottom-1 -right-1 flex h-[18px] w-[18px] items-center justify-center rounded-full bg-rose-600" aria-label="Reconnecting" data-testid={`offline-badge-${player.seat}`}><WifiOff size={10} className="text-white" /></span>}
        <AnimatePresence>
          {reaction && (
            <motion.div key={reaction.id} initial={{ opacity: 0, y: 6, scale: 0.6 }} animate={{ opacity: 1, y: -28, scale: 1.2 }} exit={{ opacity: 0 }}
              className="pointer-events-none absolute -top-2 left-1/2 z-10 -translate-x-1/2 text-3xl" data-testid={`seat-reaction-${player.seat}`}>{reaction.emoji}</motion.div>
          )}
        </AnimatePresence>
      </div>
      <div className={`min-w-0 ${compact ? "text-left" : "w-full text-center"}`}>
        <FitName text={name} className="text-[11px] font-semibold text-white sm:text-xs" testId={`seat-name-${player.seat}`} tapToShow />
        <div className={`truncate text-[9px] font-bold uppercase tracking-normal sm:tracking-wider text-team-${tl(team)}`} data-testid={`seat-relation-${player.seat}`}>{relation}</div>
        <div className={`flex items-center gap-1 whitespace-nowrap text-[9px] text-white/60 ${compact ? "" : "justify-center"}`}>
          {player.is_bot && <Bot size={10} aria-label="Bot" />}
          <span className="font-mono" data-testid={`seat-card-count-${player.seat}`}>{count}/{BIDDING_HAND}</span>
        </div>
      </div>
      {bid !== null && (
        <span className={`absolute -right-2 -top-2 rounded-full border px-1.5 py-0.5 text-[9px] font-black uppercase shadow ${bid === "pass" ? "border-white/20 bg-[#1f2937] text-white/70" : "border-amber-100/70 bg-gradient-to-br from-amber-200 to-amber-500 text-slate-950"}`}
          data-testid={`seat-bid-${player.seat}`}>{bid === "pass" ? "Pass" : `Bid ${bid}`}</span>
      )}
      {isBidder && (
        <span className="absolute -right-2 -top-2 inline-flex items-center gap-0.5 whitespace-nowrap rounded-full border border-amber-100/70 bg-gradient-to-br from-amber-200 to-amber-500 px-1.5 py-0.5 text-[9px] font-black text-slate-950 shadow"
          data-testid={`seat-bidder-${player.seat}`}><Crown size={9} aria-hidden="true" />{st.hath_band ? "Hath Band" : st.contract}</span>
      )}
      {out && <span className="absolute -bottom-2 left-1/2 -translate-x-1/2 whitespace-nowrap rounded-full bg-black/80 px-1.5 py-0.5 text-[8px] font-bold uppercase tracking-wider text-white/80" data-testid={`seat-sitting-out-${player.seat}`}>Sitting out</span>}
    </div>
  );
}

// ---------- the trick ----------
// One card frame per seat, lined up with that player around the table (relative seats: 0 is the viewer at
// the bottom, then anti-clockwise). Each frame is a fixed, centred box; only the card inside it animates,
// so the motion's own transform never moves the frame. Sizes come from Dehla Pakad's trick frames
// (.trick-card-slot / .trick-card-size), capped for six seats by .bidding-trick-area in index.css.
const SPOT = [
  { left: "50%", top: "77%" }, { left: "74%", top: "64%" }, { left: "74%", top: "36%" },
  { left: "50%", top: "23%" }, { left: "26%", top: "36%" }, { left: "26%", top: "64%" },
];
const FROM = [{ x: 0, y: 140 }, { x: 150, y: 60 }, { x: 150, y: -80 }, { x: 0, y: -140 }, { x: -150, y: -80 }, { x: -150, y: 60 }];
const TOWARD = [{ x: 0, y: 220 }, { x: 240, y: 90 }, { x: 240, y: -130 }, { x: 0, y: -220 }, { x: -240, y: -130 }, { x: -240, y: 90 }];

// ---------- the seat ring ----------
// The five other players sit around the oval, just outside its rail (never on the table): top centre
// (rel 3), upper right and left (rel 2 and 4) and lower right and left (rel 1 and 5). The viewer (rel 0)
// sits in the row below the ring, above the hand. topRow: the top seat uses the short row panel. Positions
// and the room left around the board are in index.css (.bidding-ring*). Visual only: seats, turns and
// teams are unchanged.
const RING_RELS = [3, 2, 1, 4, 5];
export function BiddingRing({ seatAt, landscape = false, topRow = false, overlay = null, children }) {
  return (
    <div className={`bidding-ring relative min-h-0 w-full flex-1 ${landscape ? "bidding-ring-landscape" : ""} ${topRow ? "bidding-ring-top-row" : ""}`} data-testid="bidding-ring">
      <div className="bidding-ring-board">
        {children}
        {overlay}
        {RING_RELS.map((rel) => {
          const seat = seatAt(rel);
          return seat && <div key={rel} className="bidding-ring-seat" data-ring-rel={rel} data-testid={`ring-seat-${rel}`}>{seat}</div>;
        })}
      </div>
    </div>
  );
}

// inactiveSeats: the two teammates sitting out a Hath Band round; their frames are dimmed.
// The suit led in the current trick, in the free middle of the oval (as on the Dehla Pakad table). It is
// sized to the oval, so it stays clear of the six card frames on every screen.
export function BiddingLedSuit({ trick = [] }) {
  const first = Array.isArray(trick?.[0]) && typeof trick[0][1] === "string" ? trick[0][1] : null;
  const suit = first ? cardSuit(first) : null;
  if (!SUIT_SYMBOL[suit]) return null;
  return (
    <div className="pointer-events-none absolute left-1/2 top-1/2 flex -translate-x-1/2 -translate-y-1/2 items-center justify-center" data-testid="current-suit-indicator">
      <span className={`bidding-suit-symbol font-display leading-none ${isRed(suit) ? "text-rose-300" : "text-amber-100"}`}
        data-testid="current-suit-symbol" role="img" aria-label={`Current suit ${SUIT_SYMBOL[suit]}`} title={`${SUIT_NAME[suit]} led`}>
        {SUIT_SYMBOL[suit]}
      </span>
    </div>
  );
}

export function BiddingTrick({ cards, currentTrick = cards, mySeat, winner, inactiveSeats = [], children }) {
  const won = winner !== null && winner !== undefined;
  const toW = won ? TOWARD[relSeat(winner, mySeat)] : null;
  return (
    <div className="bidding-trick-area absolute inset-0" data-testid="center-trick-area">
      {SPOT.map((spot, rel) => {
        const seat = ((mySeat ?? 0) + rel) % 6;
        const inactive = inactiveSeats.includes(seat);
        const played = cards.find(([s]) => s === seat);
        return (
          <div key={rel} className="absolute -translate-x-1/2 -translate-y-1/2" style={spot}
            data-testid={`trick-card-slot-${seat}`} data-rel={rel} data-inactive={inactive ? "true" : undefined}>
            <div className={`trick-card-slot rounded-lg border border-dashed transition-opacity duration-300 ${inactive ? "border-white/5 opacity-30" : "border-white/15"}`} />
            <AnimatePresence>
              {played && (
                <motion.div key={`${seat}-${played[1]}`} className="absolute inset-0 will-change-transform"
                  initial={{ ...FROM[rel], opacity: 0, scale: 1 }}
                  animate={{ x: 0, y: won && winner === seat ? -3 : 0, opacity: won && winner !== seat ? 0.82 : 1, scale: won && winner === seat ? 1.08 : 1 }}
                  exit={toW ? { ...toW, opacity: 0, scale: 0.5, transition: { duration: 0.45, ease: "easeIn" } } : { opacity: 0 }}
                  transition={{ type: "spring", stiffness: 250, damping: 24 }}>
                  <PlayingCard card={played[1]} size="trick" markTens={false} testId={`trick-card-${seat}`}
                    className={winner === seat ? "ring-[3px] ring-amber-400 shadow-[0_0_26px_rgba(251,191,36,.75)]" : "shadow-[0_6px_12px_-6px_rgba(0,0,0,.68)]"} />
                </motion.div>
              )}
            </AnimatePresence>
          </div>
        );
      })}
      <BiddingLedSuit trick={currentTrick} />
      {children}
    </div>
  );
}

const DEAL_TARGET = [{ x: 0, y: "38vh" }, { x: "36vw", y: "14vh" }, { x: "36vw", y: "-18vh" }, { x: 0, y: "-30vh" }, { x: "-36vw", y: "-18vh" }, { x: "-36vw", y: "14vh" }];

export function BiddingDealLayer({ flying, mySeat, dealing }) {
  return (
    <div className="pointer-events-none absolute left-1/2 top-1/2 z-30" data-testid="deal-layer">
      <AnimatePresence>
        {dealing && (
          <motion.div key="deck" className="absolute -ml-[22px] -mt-8" initial={{ opacity: 0, y: -20 }} animate={{ opacity: 1, y: 0 }} exit={{ opacity: 0, scale: 0.8 }} data-testid="deal-deck">
            {[0, 1, 2].map((i) => <CardBack key={i} size="sm" className="absolute" style={{ transform: `translate(${i * 1.5}px, ${-i * 1.5}px)` }} />)}
          </motion.div>
        )}
      </AnimatePresence>
      {flying.map((f) => {
        const rel = relSeat(f.seat, mySeat);
        return (
          <motion.div key={f.id} className="absolute -ml-[22px] -mt-8" data-testid="dealing-card"
            initial={{ x: 0, y: 0, rotate: 0, opacity: 1 }}
            animate={{ ...DEAL_TARGET[rel], rotate: rel * 60 + (Math.random() * 16 - 8), opacity: 0.95 }}
            transition={{ duration: 0.33, ease: [0.2, 0.7, 0.3, 1] }}>
            <CardBack size="sm" className="shadow-[0_10px_18px_-6px_rgba(0,0,0,.7)]" />
          </motion.div>
        );
      })}
    </div>
  );
}

// ---------- header ----------
// The match is won by a lead (points ahead of the other team), not a score: { team: leading team or null
// when level, lead: the difference }.
export function leadOf(scores) {
  const [a, b] = [Number(scores?.[0]) || 0, Number(scores?.[1]) || 0];
  return { team: a === b ? null : a > b ? 0 : 1, lead: Math.abs(a - b) };
}

export function LeadBadge({ st, compact = false, tiny = false }) {
  const { team, lead } = leadOf(st.scores);
  return (
    <div className={`flex flex-col items-center rounded-xl border px-2 sm:px-3 ${compact ? "py-0.5" : "py-1"} ${team === null ? "border-white/15 bg-black/30" : team === 0 ? "border-sky-300/50 bg-sky-400/15" : "border-amber-300/50 bg-amber-400/15"}`}
      data-testid="lead-badge" data-leading-team={team === null ? "none" : tl(team)}>
      <span className={`whitespace-nowrap text-[10px] font-black uppercase tracking-normal ${tiny ? "" : "sm:text-xs sm:tracking-wider"} ${team === null ? "text-white/80" : `text-team-${tl(team)}`}`} data-testid="lead-text">
        {team === null ? "Level · no lead" : `${TEAM_NAME[team]} leads by ${lead}`}
      </span>
      <span className="whitespace-nowrap text-[9px] text-white/60 sm:text-[10px]" data-testid="lead-target">
        Target Lead <b className="font-mono text-amber-200">{st.target}</b>
      </span>
    </div>
  );
}

// A team's tricks: "Tricks won/needed" once the bidding is over (just the count before), with a slim bar in
// the team's colour beneath. `progress` paces the newest trick (useBiddingTrickProgress); without it the
// server's count shows as it is.
function TrickCounter({ st, team, align, tiny, progress }) {
  const need = requiredTricks(st)?.[team] ?? null;
  const won = progress?.shown?.[team] ?? st.tricks_won[team];
  const pct = need ? Math.min(100, (won / need) * 100) : 0;
  const pulse = progress?.pulse?.team === team ? (progress.pulse.complete ? "complete" : "pulse") : null;
  return (
    <span className={`trick-counter relative inline-flex flex-col whitespace-nowrap ${align === "right" ? "items-end" : "items-start"} ${tiny ? "text-[9px]" : ""} text-white/60`}
      style={{ "--trick-glow": `var(--team-${tl(team)})` }} data-testid={`tricks-${tl(team)}`} data-won={won} data-required={need ?? undefined}
      data-pulse={pulse || undefined} title={need ? `${TEAM_NAME[team]}: ${won} of ${need} tricks needed` : undefined}>
      {/* Text and bar together take the old one-line height (15px), so the scoreboard never grows. In the */}
      {/* one-line landscape header the label sits above the count, no taller than the score beside it. */}
      {tiny
        ? <><span className="text-[8px] uppercase leading-[8px] tracking-tight text-white/50">Tricks</span>
          <span className={`leading-[11px] ${pulse ? `trick-count-${pulse}` : ""}`}><b className="font-mono text-[10px] text-white">{won}</b>{need ? <span className="font-mono text-white/55">/{need}</span> : null}</span></>
        : <span className={`leading-[11px] ${pulse ? `trick-count-${pulse}` : ""}`}>Tricks <b className="font-mono text-white">{won}</b>{need ? <span className="font-mono text-white/55">/{need}</span> : null}</span>}
      <span className={`mt-px block h-[3px] w-full ${tiny ? "min-w-[20px]" : "min-w-[34px]"} overflow-hidden rounded-full bg-white/10`} aria-hidden="true" data-testid={`trick-progress-${tl(team)}`}>
        <span className={`trick-progress-fill block h-full rounded-full bg-team-${tl(team)} ${align === "right" ? "ml-auto" : ""} ${pulse ? `trick-progress-${pulse}` : ""}`}
          style={{ width: `${pct}%` }} />
      </span>
    </span>
  );
}

function TeamTile({ st, team, mine, align = "left", spectator, tiny = false, progress = null }) {
  const bidderTeam = st.bidder !== null && st.bidder !== undefined && st.phase !== "bidding" ? st.bidder % 2 : null;
  const leading = leadOf(st.scores).team === team;
  return (
    <div className={`min-w-0 ${align === "right" ? "text-right" : ""}`} data-testid={`team-score-${tl(team)}`} data-leading={leading ? "true" : undefined}>
      <div className={`flex items-center gap-1 text-[9px] font-bold uppercase tracking-normal sm:gap-1.5 sm:text-[10px] ${tiny ? "" : "sm:tracking-wider"} ${align === "right" ? "justify-end" : ""} text-team-${tl(team)}`}>
        <span className="truncate">{TEAM_NAME[team]}{mine && !spectator ? " · You" : ""}</span>
        {bidderTeam === team && !tiny && <span className="shrink-0 rounded-full bg-amber-300/20 px-1.5 text-amber-200 max-sm:hidden">Bidding</span>}
      </div>
      <div className={`flex ${tiny ? "gap-x-1 flex-wrap items-center gap-y-0.5" : "gap-x-1.5 items-baseline"} ${align === "right" ? "justify-end" : ""}`}>
        <b className={`rounded-md font-mono text-lg leading-none sm:text-2xl ${leading ? "bg-amber-300/15 px-1.5 py-0.5 text-amber-200 ring-1 ring-amber-300/60 shadow-[0_0_14px_-2px_rgba(251,191,36,.6)]" : "text-white/80"}`}
          data-testid={`score-${tl(team)}`}>{st.scores[team]}</b>
        {leading && !tiny && <span className="text-[9px] font-bold uppercase tracking-wider text-amber-200" data-testid={`leading-${tl(team)}`}>Leading</span>}
        {tiny && <TrickCounter st={st} team={team} align={align} tiny progress={progress} />}
        {/* One-line header: beside the tricks, moving under them only when there is no room. */}
        {tiny && bidderTeam === team && <span className="whitespace-nowrap rounded-full bg-amber-300/20 px-1.5 text-[9px] font-bold uppercase leading-[14px] text-amber-200" data-testid={`bidding-${tl(team)}`}>Bidding</span>}
      </div>
      {!tiny && (
        <div className={`flex flex-wrap items-center gap-x-1 gap-y-0.5 text-[10px] text-white/60 ${align === "right" ? "justify-end" : ""}`}>
          <TrickCounter st={st} team={team} align={align} progress={progress} />
          {/* On phones the bidding mark sits beside the tricks, moving under them only when there is no room. */}
          {bidderTeam === team && <span className="sm:hidden"><span className="whitespace-nowrap rounded-full bg-amber-300/20 px-1.5 text-[9px] font-bold uppercase leading-[14px] text-amber-200" >Bidding</span></span>}
        </div>
      )}
    </div>
  );
}

// dense: short portrait screens. The round and trick go in the top row (the dealer has the D badge, the
// target lead is in the lead badge) and contract and trump share a line, so the table keeps its room.
export function BiddingHud({ st, players, left, right, roomCode, connected, spectator = false, compact = false, tiny = false, dense = false, progress = null }) {
  const myTeam = (st.my_seat ?? 0) % 2;
  const trick = Math.min(st.tricks_played + (st.trick.length ? 1 : 0), 8);
  const contract = st.phase === "bidding"
    ? `Highest ${st.high_bid}${st.high_bidder !== null && st.high_bidder !== undefined ? ` · ${briefName(playerName(players, st.high_bidder))}` : ""}`
    : st.contract ? `${st.hath_band ? "Hath Band" : `Bid ${st.contract}`} · ${briefName(playerName(players, st.bidder))}` : "—";
  const contractTitle = st.phase === "bidding"
    ? (st.high_bidder !== null && st.high_bidder !== undefined ? playerName(players, st.high_bidder) : "")
    : st.contract ? playerName(players, st.bidder) : "";
  const trumpText = st.hath_band ? "No trump" : st.trump ? SUIT_NAME[st.trump] : "Not called";
  const contractBadge = (
    <span className={`whitespace-nowrap rounded-full border py-0.5 text-[10px] font-bold ${tiny ? "block max-w-full truncate px-1.5 tracking-tight" : "inline-flex items-center gap-1 px-2 sm:text-xs"} ${st.hath_band ? "border-rose-300/50 bg-rose-400/15 text-rose-100" : "border-amber-300/40 bg-amber-300/10 text-amber-100"}`} title={contractTitle || undefined} data-testid="contract-badge">{contract}</span>
  );
  const trumpBadge = (
    <span className="inline-flex items-center gap-1 whitespace-nowrap text-[10px] text-white/70" data-testid="trump-badge">
      Trump <b className={st.trump ? (isRed(st.trump) ? "text-rose-300" : "text-white") : "text-white/60"}>{st.trump ? SUIT_SYMBOL[st.trump] : ""} {trumpText}</b>
    </span>
  );
  if (tiny) {
    // Landscape phones: one line, so the oval keeps its height (as Dehla Pakad's landscape header).
    return (
      <header className="relative z-20 shrink-0 px-2 pt-[max(4px,env(safe-area-inset-top))]" data-testid="match-scoreboard" data-density="tiny">
        <div className="mx-auto flex max-w-6xl items-center gap-2 rounded-2xl border border-amber-300/25 bg-gradient-to-b from-[#0e241a]/95 to-[#050d09]/95 px-2 py-1 text-white shadow-[inset_0_1px_0_rgba(251,191,36,.18),0_14px_40px_-18px_rgba(0,0,0,.9)]">
          {left}
          <div className="grid min-w-0 flex-1 grid-cols-[minmax(70px,1fr)_minmax(0,auto)_minmax(70px,1fr)] items-center gap-2">
            <TeamTile st={st} team={0} mine={myTeam === 0} spectator={spectator} tiny progress={progress} />
            <div className="flex min-w-0 items-center gap-1.5" data-testid="contract-info">
              <LeadBadge st={st} compact tiny />
              <div className="flex min-w-0 flex-col items-start gap-0.5">{contractBadge}{trumpBadge}</div>
            </div>
            <TeamTile st={st} team={1} mine={myTeam === 1} align="right" spectator={spectator} tiny progress={progress} />
          </div>
          <div className="flex shrink-0 items-center gap-1 text-[9px] font-medium text-white/65" data-testid="round-info">
            <span className="rounded-full bg-white/5 px-2 py-1" title={`${roomCode || ""} · round ${st.round_no}, trick ${st.phase === "bidding" ? 0 : trick} of 8 · Target Lead ${st.target}`}>
              <b className="text-white/90">R</b>{st.round_no} · <b className="text-white/90">T</b>{st.phase === "bidding" ? 0 : trick}/8
            </span>
            {!connected && <span className="inline-flex items-center rounded-full bg-amber-300/10 p-1 text-amber-200" data-testid="connection-lost" aria-label="Reconnecting"><WifiOff size={11} /></span>}
          </div>
          {right}
        </div>
      </header>
    );
  }
  return (
    <header className={`relative z-20 shrink-0 px-2 sm:px-5 ${compact ? "pt-[max(4px,env(safe-area-inset-top))]" : "pt-[max(8px,env(safe-area-inset-top))] sm:pt-3"}`} data-testid="match-scoreboard">
      <div className="mx-auto max-w-6xl rounded-2xl border border-amber-300/25 bg-gradient-to-b from-[#0e241a]/95 to-[#050d09]/95 px-2 py-1.5 text-white shadow-[inset_0_1px_0_rgba(251,191,36,.18),0_14px_40px_-18px_rgba(0,0,0,.9)] sm:px-4 sm:py-2.5">
        <div className="flex min-w-0 items-center justify-between gap-2">
          {left}
          <div className="flex min-w-0 flex-1 items-center justify-center gap-1 sm:gap-2">
            <span className="hidden font-display text-[11px] tracking-[0.22em] text-amber-300 sm:inline">BIDDING</span>
            <span className="max-w-[120px] truncate rounded-full border border-white/10 bg-white/5 px-1.5 py-1 font-mono sm:px-2 text-[9px] text-white/75 sm:max-w-none sm:text-[10px]" data-testid="room-id" title={roomCode}>
              {/^ROOM /.test(roomCode || "") ? <><span className="max-sm:hidden">ROOM </span>{roomCode.slice(5)}</> : roomCode}
            </span>
            {dense && (
              <span className="whitespace-nowrap rounded-full border border-white/10 bg-black/30 px-2 py-1 text-[9px] text-white/65" data-testid="round-info"
                title={`Round ${st.round_no}, trick ${st.phase === "bidding" ? 0 : trick} of 8 · Dealer ${playerName(players, st.dealer)} · Target Lead ${st.target}`}>
                <b className="text-white/90">R</b>{st.round_no} · <b className="text-white/90">T</b>{st.phase === "bidding" ? 0 : trick}/8
              </span>
            )}
            {!connected && <span className="inline-flex items-center gap-1 rounded-full bg-amber-300/10 px-2 py-1 text-[9px] text-amber-200" data-testid="connection-lost"><WifiOff size={11} /> Reconnecting</span>}
          </div>
          {right}
        </div>
        <div className={`grid grid-cols-[minmax(64px,1fr)_minmax(0,auto)_minmax(64px,1fr)] items-center gap-1.5 rounded-xl border border-white/10 bg-[linear-gradient(90deg,rgba(56,189,248,.08),rgba(0,0,0,.25)_35%,rgba(0,0,0,.25)_65%,rgba(245,158,11,.08))] px-1.5 sm:gap-4 sm:px-4 ${compact ? "mt-1 py-1" : "mt-1.5 py-1.5"}`}>
          <TeamTile st={st} team={0} mine={myTeam === 0} spectator={spectator} progress={progress} />
          <div className="flex min-w-0 flex-col items-center gap-0.5 text-center" data-testid="contract-info">
            <LeadBadge st={st} compact={compact} />
            {dense ? <div className="flex flex-wrap items-center justify-center gap-x-1.5 gap-y-0.5">{contractBadge}{trumpBadge}</div> : <>{contractBadge}{trumpBadge}</>}
          </div>
          <TeamTile st={st} team={1} mine={myTeam === 1} align="right" spectator={spectator} progress={progress} />
        </div>
        {!dense && (
          <div className={`flex flex-wrap items-center justify-center gap-1.5 text-[9px] text-white/60 sm:text-[10px] ${compact ? "mt-1" : "mt-1.5"}`} data-testid="round-info">
            <span className="rounded-full border border-white/10 bg-black/30 px-2 py-0.5">Round <b className="font-mono text-amber-100">{st.round_no}</b></span>
            <span className="rounded-full border border-white/10 bg-black/30 px-2 py-0.5">Trick <b className="font-mono text-amber-100">{st.phase === "bidding" ? 0 : trick}/8</b></span>
            <span className="rounded-full border border-white/10 bg-black/30 px-2 py-0.5">Dealer <b className="text-white/85" title={playerName(players, st.dealer)}>{seatName(players, st.dealer)}</b></span>
            <span className="rounded-full border border-white/10 bg-black/30 px-2 py-0.5">Target Lead <b className="font-mono text-amber-100">{st.target}</b></span>
          </div>
        )}
      </div>
    </header>
  );
}

// ---------- decisions ----------
export function DecisionTimer({ deadline, turnPhase, graceDeadline, duration, serverOffsetMs }) {
  if (!deadline) return null;
  return <TurnTimer deadline={deadline} phase={turnPhase} graceDeadline={graceDeadline} duration={duration} serverOffsetMs={serverOffsetMs} />;
}

// Bid 6, 7 or 8 (each higher than the current bid) or pass. A bid is confirmed before it is sent.
export function BidPanel({ st, players, onBid, onSkip, pending, timer }) {
  const [choice, setChoice] = useState(null);
  useEffect(() => { setChoice(null); }, [st.bid_turn, st.bids.length]);
  const iAmDealer = st.dealer === st.my_seat;
  const nobodyBid = st.high_bidder === st.dealer && st.high_bid === 5;
  const options = st.can_bid || [];
  return (
    <motion.div className="pointer-events-auto relative w-full max-w-[380px] rounded-2xl border border-amber-300/40 bg-[#0a1120]/95 p-3 sm:p-4 [@media(max-height:700px)]:p-2.5 [@media(max-height:500px)]:max-w-[460px] text-white shadow-[0_24px_50px_-16px_rgba(0,0,0,.95)] backdrop-blur"
      initial={{ opacity: 0, y: 16, scale: 0.96 }} animate={{ opacity: 1, y: 0, scale: 1 }} data-testid="bid-panel">
      <div className="flex items-center justify-between gap-2">
        <div>
          <p className="text-[10px] font-bold uppercase tracking-[0.2em] text-amber-200/80 [@media(max-height:600px)]:sr-only">Your bid</p>
          <p className="text-sm text-white/75" data-testid="bid-current">
            Highest: <b className="text-white">{st.high_bid}</b> · {nobodyBid ? "the dealer's automatic 5" : <span className="whitespace-nowrap" title={playerName(players, st.high_bidder)}>{seatName(players, st.high_bidder)}</span>}
          </p>
        </div>
        {timer}
      </div>
      {choice === null ? (
        <>
          <div className="mt-3 grid grid-cols-3 gap-2 max-sm:mt-2 max-sm:grid-cols-4 max-sm:gap-1.5 [@media(max-height:700px)]:mt-2 [@media(max-height:700px)]:grid-cols-4">
            {[6, 7, 8].map((value) => {
              const allowed = options.includes(value);
              return (
                <button key={value} type="button" disabled={!allowed || pending} onClick={() => setChoice(value)} data-testid={`bid-option-${value}`}
                  title={value === 8 ? "Hath Band: play alone for all eight tricks" : `${value} tricks`}
                  className={`rounded-xl border px-2 py-3 text-center font-display text-2xl font-bold max-sm:px-1 max-sm:py-1.5 max-sm:text-xl [@media(max-height:700px)]:py-1.5 [@media(max-height:700px)]:text-xl transition-transform enabled:hover:scale-[1.03] disabled:opacity-30 ${value === 8 ? "border-rose-300/50 bg-rose-400/10 text-rose-100" : "border-amber-300/40 bg-amber-300/10 text-amber-100"}`}>
                  {value}
                  <span className="block whitespace-nowrap text-[9px] font-sans font-bold uppercase tracking-wider text-white/60 max-sm:text-[8px] max-sm:tracking-normal [@media(max-height:600px)]:sr-only">{value === 8 ? "Hath Band" : `${value} tricks`}</span>
                </button>
              );
            })}
            <button type="button" className="btn-ghost col-span-3 mt-1 w-full max-sm:col-span-1 max-sm:mt-0 max-sm:px-1 max-sm:text-xs [@media(max-height:700px)]:col-span-1 [@media(max-height:700px)]:mt-0 [@media(max-height:700px)]:px-2 [@media(max-height:700px)]:text-xs" disabled={pending} onClick={onSkip} data-testid="bid-skip-btn">
              {iAmDealer && nobodyBid ? "Pass · keep the dealer's 5" : "Pass"}
            </button>
          </div>
        </>
      ) : (
        <div className="mt-3 rounded-xl border border-white/10 bg-black/30 p-3 max-sm:mt-2 max-sm:p-2 [@media(max-height:700px)]:mt-2 [@media(max-height:700px)]:p-2" data-testid="bid-confirm">
          <p className="text-sm max-sm:text-xs [@media(max-height:700px)]:text-xs">
            Bid <b className="text-amber-200">{choice}</b>{choice === 8
              ? <> — <b>Hath Band</b>: you play alone, your two teammates sit out, there is no trump, and you must win all eight tricks.</>
              : <> — your team must win {choice} of the eight tricks.</>}
          </p>
          <div className="mt-3 grid grid-cols-2 gap-2 max-sm:mt-2 [@media(max-height:700px)]:mt-2">
            <button type="button" className="btn-ghost" onClick={() => setChoice(null)} data-testid="bid-confirm-back">Back</button>
            <button type="button" className="btn-gold" disabled={pending} onClick={() => onBid(choice)} data-testid="bid-confirm-btn">Confirm bid {choice}</button>
          </div>
        </div>
      )}
    </motion.div>
  );
}

export function TrumpChooser({ onPick, pending, timer, caller }) {
  return (
    <motion.div className="pointer-events-auto relative w-full max-w-[380px] rounded-2xl border border-amber-300/40 bg-[#0a1120]/95 p-3 sm:p-4 [@media(max-height:700px)]:p-2.5 [@media(max-height:500px)]:max-w-[460px] text-white shadow-[0_24px_50px_-16px_rgba(0,0,0,.95)] backdrop-blur"
      initial={{ opacity: 0, y: 16, scale: 0.96 }} animate={{ opacity: 1, y: 0, scale: 1 }} data-testid="trump-chooser">
      <div className="flex items-center justify-between gap-2">
        <div className="min-w-0">
          <p className="text-[10px] font-bold uppercase tracking-[0.2em] text-amber-200/80 [@media(max-height:600px)]:sr-only">Choose trump</p>
          <p className="text-sm text-white/75 [@media(max-height:600px)]:text-xs [@media(max-height:500px)]:truncate" title={`${caller} called trump. Any suit may be chosen.`}>{briefName(caller)} called trump.<span className="[@media(max-height:500px)]:hidden"> Any suit may be chosen.</span></p>
        </div>
        {timer}
      </div>
      <div className="mt-3 grid grid-cols-4 gap-2 [@media(max-height:700px)]:mt-2">
        {SUITS.map((s) => (
          <button key={s} type="button" disabled={pending} onClick={() => onPick(s)} data-testid={`trump-option-${s}`}
            className="flex flex-col items-center rounded-xl border border-white/15 bg-white/95 py-2 [@media(max-height:700px)]:py-1 transition-transform enabled:hover:scale-105 disabled:opacity-50">
            <span className={`text-3xl leading-none [@media(max-height:500px)]:text-2xl ${isRed(s) ? "text-rose-600" : "text-slate-900"}`}>{SUIT_SYMBOL[s]}</span>
            <span className="mt-1 text-[10px] font-bold text-slate-700 max-sm:sr-only [@media(max-height:500px)]:sr-only">{SUIT_NAME[s]}</span>
          </button>
        ))}
      </div>
    </motion.div>
  );
}

export function WaitingBanner({ children, testId }) {
  return (
    <div className="pointer-events-none rounded-xl bg-black/70 px-4 py-2.5 text-center text-xs text-white backdrop-blur sm:text-sm" data-testid={testId}>{children}</div>
  );
}

export function HathBandBanner({ st, players, mySeat }) {
  if (!st.hath_band || !["playing", "round_over"].includes(st.phase)) return null;
  const sitting = isSittingOut(st, mySeat);
  return (
    <div className="pointer-events-none mx-auto w-fit max-w-[92vw] rounded-full border border-rose-300/50 bg-rose-950/70 px-3 py-1 text-center text-[10px] font-semibold text-rose-100 shadow-[0_0_24px_-6px_rgba(244,63,94,.7)] sm:text-xs" data-testid="hath-band-banner">
      <b className="uppercase tracking-wider">Hath Band</b> · <span title={playerName(players, st.bidder)}>{seatName(players, st.bidder)}</span> plays alone<span className="max-sm:hidden"> for all eight tricks · no trump</span>
      {sitting && <span className="ml-1 text-rose-200/90 max-sm:hidden" data-testid="sitting-out-note">· you sit out this round</span>}
    </div>
  );
}

// ---------- results ----------
function Modal({ children, testId, tone }) {
  return (
    <motion.div className="absolute inset-0 z-50 flex items-center justify-center bg-black/55 p-4 backdrop-blur-sm [@media(max-height:500px)]:p-2" data-testid={testId}
      initial={{ opacity: 0 }} animate={{ opacity: 1 }} transition={{ delay: 1.2 }}>
      <motion.div initial={{ opacity: 0, y: 24, scale: 0.96 }} animate={{ opacity: 1, y: 0, scale: 1 }} transition={{ delay: 1.2, duration: 0.45 }}
        className={`relative max-h-[90vh] w-full max-w-md overflow-y-auto rounded-2xl border bg-[#0b1a17]/95 p-6 text-white shadow-2xl [@media(max-height:500px)]:max-h-full [@media(max-height:500px)]:px-5 [@media(max-height:500px)]:py-3 ${tone === "loss" ? "border-rose-400/30" : "border-amber-400/30"}`}>
        {tone === "win" && <Burst />}
        {children}
      </motion.div>
    </motion.div>
  );
}

function useCountdown(at, serverOffsetMs = 0) {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (!at) return undefined;
    const t = setInterval(() => setNow(Date.now()), 250);
    return () => clearInterval(t);
  }, [at]);
  const end = Date.parse(at || "");
  return Number.isFinite(end) ? Math.max(0, Math.ceil((end - (now + serverOffsetMs)) / 1000)) : null;
}

export function roundHeadline(r, players) {
  const bidder = playerName(players, r.bidder);
  if (r.type === "hath_band") return r.made ? `${bidder} made Hath Band` : `${bidder}'s Hath Band was broken`;
  return r.made ? `${bidder}'s team made ${r.bid}` : `${bidder}'s team fell short of ${r.bid}`;
}

export function BiddingRoundResult({ st, players, mySeat, nextRoundAt, serverOffsetMs, spectator = false }) {
  const r = st.result;
  const left = useCountdown(nextRoundAt, serverOffsetMs);
  if (!r) return null;
  const myTeam = (mySeat ?? 0) % 2;
  const won = !spectator && r.winner_team === myTeam;
  return (
    <Modal testId="bidding-round-result" tone={spectator ? undefined : won ? "win" : "loss"}>
      <p className="text-[10px] font-bold uppercase tracking-[0.2em] text-amber-200/80">Round {st.round_no} · {r.type === "hath_band" ? "Hath Band" : "Normal"}</p>
      <h2 className="mt-1 font-display text-2xl" data-testid="round-result-title">{spectator ? `${TEAM_NAME[r.winner_team]} wins the round` : won ? "Your team wins the round" : "The opponents win the round"}</h2>
      <p className="mt-1 text-sm text-white/70" data-testid="round-result-detail">{roundHeadline(r, players)}</p>
      <div className="mt-4 grid grid-cols-3 gap-2 text-center text-xs">
        <div className="rounded-xl border border-white/10 bg-black/30 p-2"><div className="font-mono text-xl font-bold text-amber-200">+{r.points}</div><div className="text-white/55">{TEAM_NAME[r.winner_team]}</div></div>
        <div className="rounded-xl border border-white/10 bg-black/30 p-2"><div className="font-mono text-xl font-bold">{r.tricks_won?.[0] ?? 0}–{r.tricks_won?.[1] ?? 0}</div><div className="text-white/55">Tricks A–B</div></div>
        <div className="rounded-xl border border-white/10 bg-black/30 p-2"><div className="font-mono text-xl font-bold">{st.scores[0]}–{st.scores[1]}</div><div className="text-white/55">Score · lead {leadOf(st.scores).lead} of {st.target}</div></div>
      </div>
      <p className="mt-3 text-xs text-white/55">
        {r.trump ? <>Trump was <b className={isRed(r.trump) ? "text-rose-300" : "text-white"}>{SUIT_SYMBOL[r.trump]} {SUIT_NAME[r.trump]}</b>. </> : r.type === "hath_band" ? "No trump in Hath Band. " : "Trump was never called. "}
        Next dealer: <b className="text-white/85">{playerName(players, r.next_dealer)}</b>.
      </p>
      {left !== null && <p className="mt-3 text-center text-xs text-white/60" data-testid="next-round-countdown">Next round in {left}s</p>}
    </Modal>
  );
}

// Your result of a finished match, from the server (game_state.my_rewards and match_medals): coins, XP and
// the medals of its rounds; a practice match (any bot) has none.
export function BiddingRewards({ rewards, medals, practice }) {
  if (practice || rewards?.practice) {
    return <p className="mt-2 rounded-xl border border-sky-300/25 bg-sky-300/10 px-3 py-2 text-xs text-sky-100 [@media(max-height:500px)]:py-1" data-testid="match-practice-note">Practice match: no coins, XP, medals or statistics.</p>;
  }
  if (!rewards) return null;
  const coins = rewards.entry ? (rewards.coins || 0) - rewards.entry : null;
  const cells = [
    ["XP", `+${rewards.xp || 0}`, "text-sky-200", "reward-xp"],
    ["Medals", medals === null || medals === undefined ? "—" : `${medals > 0 ? "+" : medals < 0 ? "−" : ""}${Math.abs(medals)}`, medals < 0 ? "text-rose-300" : "text-amber-200", "reward-medals"],
  ];
  return (
    <div className="mt-3 rounded-xl border border-white/10 bg-black/30 p-3 text-xs [@media(max-height:500px)]:mt-2 [@media(max-height:500px)]:py-1.5" data-testid="match-rewards">
      <div className="grid grid-cols-3 gap-2 text-center">
        <div data-testid="reward-coins">
          <div className={`inline-flex items-center gap-1 font-mono text-lg font-bold ${coins === null ? "text-white/60" : coins >= 0 ? "text-emerald-300" : "text-rose-300"}`}>
            {coins === null ? "—" : <><CoinIcon size={13} />{coins > 0 ? "+" : coins < 0 ? "−" : ""}{formatCoins(Math.abs(coins))}</>}
          </div>
          <div className="text-white/55">{rewards.table || "Free table"}</div>
        </div>
        {cells.map(([label, value, tone, id]) => (
          <div key={id} data-testid={id}><div className={`font-mono text-lg font-bold ${tone}`}>{value}</div><div className="text-white/55">{label}</div></div>
        ))}
      </div>
      {rewards.entry ? (
        <p className="mt-2 text-center text-[11px] text-white/55" data-testid="reward-coin-detail">
          {rewards.forfeit
            ? rewards.won ? `Forfeit win: your ${formatCoins(rewards.entry)} entry back plus a share of the forfeited entry (no table fee).`
              : rewards.coins ? "Your team forfeited: your entry was returned." : "You left the match: your entry is lost."
            : rewards.won ? `Paid ${formatCoins(rewards.coins)} from the pot after the table fee.` : `Your ${formatCoins(rewards.entry)} entry went to the pot.`}
        </p>
      ) : null}
      {!rewards.settled && <p className="mt-1 text-center text-[10px] text-white/45" data-testid="reward-settling">Settling rewards…</p>}
    </div>
  );
}

export function BiddingMatchOver({ st, players, mySeat, spectator = false, spectatorLinks = null, rewards = null, medals = null, practice = false }) {
  const myTeam = (mySeat ?? 0) % 2;
  const won = !spectator && st.winner_team === myTeam;
  const forfeit = st.forfeited_by !== null && st.forfeited_by !== undefined;
  const winners = players.filter((p) => p.seat % 2 === st.winner_team);
  return (
    <Modal testId="bidding-match-over" tone={spectator ? undefined : won ? "win" : "loss"}>
      <div className="flex items-center gap-2 text-amber-200">{forfeit ? <Flag size={18} /> : <Trophy size={18} />}<span className="text-[10px] font-bold uppercase tracking-[0.2em]">Match over</span></div>
      <h2 className="mt-1 font-display text-3xl [@media(max-height:500px)]:mt-0 [@media(max-height:500px)]:text-2xl" data-testid="match-result-title">{spectator ? `${TEAM_NAME[st.winner_team]} wins` : won ? "Victory" : "Defeat"}</h2>
      <p className="mt-1 text-sm text-white/70" data-testid="match-result-detail">
        {forfeit ? `${playerName(players, st.forfeited_by)}'s team forfeited.` : `${TEAM_NAME[st.winner_team]} reached the Target Lead of ${st.target}, winning by ${leadOf(st.scores).lead} points.`}
      </p>
      <div className="mt-4 grid grid-cols-2 gap-2 text-center [@media(max-height:500px)]:mt-2">
        {[0, 1].map((team) => (
          <div key={team} className={`rounded-xl border p-3 [@media(max-height:500px)]:py-1.5 ${team === st.winner_team ? "border-amber-300/50 bg-amber-300/10" : "border-white/10 bg-black/30"}`}>
            <div className={`text-[10px] font-bold uppercase tracking-wider text-team-${tl(team)}`}>{TEAM_NAME[team]}</div>
            <div className="font-mono text-3xl font-bold" data-testid={`final-score-${tl(team)}`}>{st.scores[team]}</div>
          </div>
        ))}
      </div>
      <p className="mt-3 text-xs text-white/60 [@media(max-height:500px)]:mt-2">Winners: {winners.map((p) => p.display_name || p.username).join(", ")}</p>
      {!spectator && <BiddingRewards rewards={rewards} medals={medals} practice={practice} />}
      <div className="mt-4 grid grid-cols-2 gap-2 [@media(max-height:500px)]:mt-2">
        {spectatorLinks || <>
          <Link to="/home" className="btn-ghost" data-testid="match-over-home"><Home size={15} /> Home</Link>
          <Link to="/rooms/new" className="btn-gold" data-testid="match-over-new-room"><Plus size={15} /> New room</Link>
        </>}
      </div>
    </Modal>
  );
}

export function RoundHistoryList({ rounds, players }) {
  if (!rounds.length) return <p className="rounded-xl border border-border bg-card/60 p-4 text-sm text-muted-foreground" data-testid="round-history-empty">No completed rounds yet.</p>;
  return rounds.map((round, index) => (
    <article key={`${round.round ?? index}`} className="rounded-xl border border-border bg-card/60 p-3" data-testid={`round-history-item-${round.round ?? index + 1}`}>
      <div className="flex items-start justify-between gap-3">
        <div>
          <p className="text-xs font-bold uppercase tracking-wider text-muted-foreground">Round {round.round ?? index + 1}{round.type === "hath_band" ? " · Hath Band" : ""}</p>
          <h3 className="mt-1 font-semibold">{TEAM_NAME[round.winner_team]} wins</h3>
          <p className="mt-1 text-xs text-muted-foreground">{roundHeadline(round, players)}</p>
        </div>
        <span className="shrink-0 rounded-full bg-amber-400/15 px-2.5 py-1 font-mono text-sm font-bold text-amber-600 dark:text-amber-300">+{round.points}</span>
      </div>
      <div className="mt-2 flex flex-wrap gap-x-4 gap-y-1 text-xs text-muted-foreground">
        <span>Tricks <b className="font-mono text-foreground">{round.tricks_won?.[0] ?? "—"}–{round.tricks_won?.[1] ?? "—"}</b></span>
        <span>Trump <b className="text-foreground">{round.trump ? SUIT_NAME[round.trump] : "none"}</b></span>
      </div>
    </article>
  ));
}

