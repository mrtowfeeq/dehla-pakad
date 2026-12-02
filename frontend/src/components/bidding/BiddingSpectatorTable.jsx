import { TurnTimer } from "@/components/game/TurnTimer";
import {
  actingSeat, BiddingHud, BiddingRing, BiddingSeat, BiddingTrick, HathBandBanner, seatName, timerSeconds, WaitingBanner,
} from "@/components/bidding/BiddingParts";
import { relSeat } from "@/hooks/useBiddingEffects";
import { useTableDensity } from "@/hooks/useTableDensity";

// The six-seat table as a spectator sees it: public facts only (no hand is ever sent to a spectator). Seat 1
// sits at the bottom; seats follow anti-clockwise like the players' tables, on the same seat ring.
export function BiddingSpectatorTable({ snapshot, state, players, flash, serverOffsetMs, left, right, statusBar, info, footer, connected, label, progress = null }) {
  const { density } = useTableDensity();
  const landscape = density === "tiny";
  const st = { ...state, my_seat: 0, hand: [], legal: [], can_bid: [], can_call_trump: false };
  const liveTrick = st.trick || [];
  const cards = liveTrick.length ? liveTrick : flash ? flash.cards : [];
  const winner = !liveTrick.length && flash ? flash.winner : null;
  const active = snapshot.status === "active";
  const acting = active ? actingSeat(st, snapshot.turn_phase) : null;
  const duration = timerSeconds(st, snapshot.turn_duration);
  const seatAt = (rel, compact = landscape) => {
    const p = players.find((x) => relSeat(x.seat, 0) === rel);
    if (!p) return null;
    const timer = acting === p.seat && snapshot.turn_deadline
      ? <TurnTimer deadline={snapshot.turn_deadline} phase={snapshot.turn_phase} graceDeadline={snapshot.turn_grace_deadline} duration={duration} serverOffsetMs={serverOffsetMs} />
      : null;
    return <BiddingSeat player={{ ...p, user_id: undefined }} st={st} mySeat={0} acting={acting} highlight={winner === p.seat} compact={compact} timer={timer} spectator />;
  };
  let status = null;
  if (active && snapshot.turn_phase === "dealing") status = "Dealing eight cards each…";
  else if (st.phase === "bidding" && acting !== null) status = `${seatName(players, acting)} is bidding · highest ${st.high_bid}`;
  else if (st.phase === "trump_choice") status = `${seatName(players, st.trump_caller)} called trump · ${seatName(players, st.bidder)} is choosing`;
  else if (st.phase === "playing" && acting !== null) status = `${seatName(players, acting)} to play`;
  else if (st.phase === "round_over" && st.result) status = `Round ${st.round_no}: ${["Team A", "Team B"][st.result.winner_team] || "—"} +${st.result.points}`;
  return (
    <div className="game-shell fixed inset-0 flex select-none flex-col overflow-hidden text-white" data-testid="spectator-view" data-game-type="bidding">
      <BiddingHud st={st} players={players} roomCode={label} connected={connected} spectator compact tiny={landscape} dense={density === "short"} progress={progress} left={left} right={right} />
      {statusBar}
      {info}
      <div className="relative min-h-0 flex-1 px-1 py-1 sm:px-4 sm:py-2" data-testid="spectator-table-area">
        <div className="mx-auto flex h-full w-full max-w-5xl flex-col gap-1 sm:gap-2 min-[1800px]:max-w-6xl">
          <div className={`pointer-events-none empty:hidden ${landscape ? "absolute left-1 top-0 z-30 max-w-[calc(50%-72px)] [&>*]:mx-0 [&>*]:rounded-xl [&>*]:text-left" : "shrink-0 px-2"}`}><HathBandBanner st={st} players={players} mySeat={-1} /></div>
          <BiddingRing seatAt={(rel) => seatAt(rel, landscape || (rel === 3 && density !== "regular"))} landscape={landscape} topRow={density !== "regular"}>
            <div className="bidding-board relative z-10 h-full w-full" data-testid="spectator-table-board">
              <div className="table-rail absolute inset-0 rounded-[40%]" />
              <BiddingTrick cards={cards} currentTrick={st.trick} mySeat={0} winner={winner} inactiveSeats={st.hath_band ? [0, 1, 2, 3, 4, 5].filter((seat) => !(st.active_seats || []).includes(seat)) : []} />
            </div>
          </BiddingRing>
          <div className="flex min-w-0 flex-col items-center justify-center gap-1.5">
            {seatAt(0, true)}
            {status && <WaitingBanner testId="spectator-turn-indicator">{status}</WaitingBanner>}
          </div>
        </div>
      </div>
      {footer}
    </div>
  );
}
