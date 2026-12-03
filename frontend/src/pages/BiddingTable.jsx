import { useEffect, useRef, useState } from "react";
import { useNavigate, useParams } from "react-router-dom";
import { toast } from "sonner";
import { Menu, MessageCircle, History as HistoryIcon, LogOut, Home, Volume2, Flag, SunMoon, Eye, EyeOff, Megaphone } from "lucide-react";
import { MotionConfig } from "framer-motion";
import { useTheme } from "next-themes";
import { DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuSeparator, DropdownMenuTrigger } from "@/components/ui/dropdown-menu";
import { AlertDialog, AlertDialogAction, AlertDialogCancel, AlertDialogContent, AlertDialogDescription, AlertDialogFooter, AlertDialogHeader, AlertDialogTitle } from "@/components/ui/alert-dialog";
import { Sheet, SheetContent, SheetHeader, SheetTitle } from "@/components/ui/sheet";
import { TrickWinBurst, Announcement } from "@/components/game/Effects";
import { FanHand } from "@/components/game/TableLayout";
import { TurnTimer } from "@/components/game/TurnTimer";
import { SoundSettings } from "@/components/SoundSettings";
import { ChatPanel, ReactionBar } from "@/components/Chat";
import { VoicePanel } from "@/components/voice/VoicePanel";
import { PausedOverlay } from "@/components/game/PausedOverlay";
import { ReconnectingNotice } from "@/components/game/ReconnectingNotice";
import { useReconnectGate } from "@/hooks/useReconnectGate";
import { PlayingCard } from "@/components/PlayingCard";
import {
  actingSeat, BiddingDealLayer, BiddingHud, BiddingMatchOver, BiddingRing, BiddingRoundResult, BiddingSeat, BiddingTrick, BidPanel,
  DecisionTimer, FitName, HathBandBanner, isSittingOut, playerName, RoundHistoryList, seatName, timerSeconds, TrumpChooser, WaitingBanner,
} from "@/components/bidding/BiddingParts";
import { relSeat, useBiddingEffects, useTimerWarning } from "@/hooks/useBiddingEffects";
import { useGameSync } from "@/hooks/useGameSync";
import { useDealConfirmation } from "@/hooks/useDealConfirmation";
import { useLastTrickFlash } from "@/hooks/useLastTrickFlash";
import { useBiddingTrickProgress } from "@/hooks/useBiddingTrickProgress";
import { useTableDensity } from "@/hooks/useTableDensity";
import { useApp, useSocketEvent } from "@/context/AppContext";
import { errMsg } from "@/lib/api";
import { isGameSnapshot, mergeGameSnapshot } from "@/lib/gameSnapshot";
import { sound } from "@/lib/sound";
import { formatCoins } from "@/components/coins/Coins";

export const OPTIMISTIC_TIMEOUT_MS = 6000;

// What the trick area shows: your just-tapped card while the server confirms it, the current trick, or the
// finished trick while it is flashed (its winner highlighted).
export function biddingTrick(st, optimistic, flash) {
  const mine = optimistic && st.phase === "playing" && st.hand.includes(optimistic) ? optimistic : null;
  const cards = mine ? [...st.trick, [st.my_seat, mine]] : st.trick.length ? st.trick : flash ? flash.cards : [];
  const winner = !mine && !st.trick.length && flash ? flash.winner : null;
  return { mine, cards, winner };
}

// What leaving costs (docs/bidding-rules.md, section 10), from the server's forfeit terms for this table.
export function exitTerms(g) {
  if (g?.practice) return "This is a practice match: no coins, XP or statistics are lost.";
  const t = g?.forfeit_terms;
  if (!t) return "You and your teammates take a loss and no XP; each opponent gets the win and 150 XP.";
  return `You lose your ${formatCoins(t.entry)}-coin entry and get no XP. Your teammates get their entry back; each opponent gets ${formatCoins(t.winner)}.`;
}

export default function BiddingTable() {
  const { gameId } = useParams();
  const { api, send, connected, me } = useApp();
  const navigate = useNavigate();
  const [g, setG] = useState(null);
  const [pending, setPending] = useState(false);
  const [optimistic, setOptimistic] = useState(null);
  const [chatOpen, setChatOpen] = useState(false);
  const [unread, setUnread] = useState(0);
  const [reactions, setReactions] = useState({});
  const [showLast, setShowLast] = useState(false);
  const [historyOpen, setHistoryOpen] = useState(false);
  const [soundOpen, setSoundOpen] = useState(false);
  const [exitOpen, setExitOpen] = useState(false);
  const [exiting, setExiting] = useState(false);
  const wsRevision = useRef(0);
  const serverOffsetMs = useRef(0);
  const lastServerTimeMs = useRef(0);
  const st = g?.state;
  const flash = useLastTrickFlash(st);
  const progress = useBiddingTrickProgress(st);
  const { resolvedTheme, setTheme } = useTheme();
  const fx = useBiddingEffects(g, { localPlays: true });
  useGameSync(gameId, connected, send);
  // From a dropped connection until the server's state arrives again: no countdown from the old deadline, no moves.
  const [reconnecting, markSynced] = useReconnectGate(connected);
  useDealConfirmation(g, fx.dealtRound, connected, send);
  const { density, narrow } = useTableDensity();
  const tiny = density === "tiny";
  const acting = st ? actingSeat(st, g.turn_phase) : null;
  const paused = g?.status === "active" ? g.paused || null : null;
  const myDecision = !!st && g.status === "active" && !paused && !reconnecting && acting === st.my_seat && !fx.dealing;
  useTimerWarning(g?.turn_phase === "grace" ? g?.turn_grace_deadline : g?.turn_deadline, myDecision, serverOffsetMs.current);

  useEffect(() => {
    let cancelled = false;
    const requestWsRevision = wsRevision.current;
    const requestStartedAt = Date.now();
    setG(null);
    api.get(`/games/${gameId}`).then((r) => {
      if (cancelled) return;
      const receivedAt = Date.now();
      if (!isGameSnapshot(r.data, gameId)) throw new Error("Invalid game state response");
      const serverTime = Date.parse(r.data.server_time || "");
      if (Number.isFinite(serverTime) && serverTime >= lastServerTimeMs.current) {
        lastServerTimeMs.current = serverTime;
        serverOffsetMs.current = serverTime - ((requestStartedAt + receivedAt) / 2);
      }
      setG((current) => mergeGameSnapshot(current, r.data, { source: "rest", requestWsRevision, currentWsRevision: wsRevision.current }));
    }).catch((e) => {
      if (cancelled) return;
      toast.error(errMsg(e));
      navigate("/home");
    });
    return () => { cancelled = true; };
  }, [api, gameId, navigate]);
  useEffect(() => { sound.ambience(true); return () => { sound.ambience(false); sound.stopAll(); }; }, []);

  useSocketEvent((m) => {
    if (m.type === "game_state" && m.game_id === gameId) {
      if (!isGameSnapshot(m, gameId)) return;
      markSynced();
      const serverTime = Date.parse(m.server_time || "");
      if (Number.isFinite(serverTime) && serverTime >= lastServerTimeMs.current) {
        lastServerTimeMs.current = serverTime;
        serverOffsetMs.current = serverTime - Date.now();
      }
      wsRevision.current += 1;
      setG((current) => mergeGameSnapshot(current, m, { source: "websocket" }));
      setPending(false);
    }
    else if (m.type === "error") { setPending(false); setOptimistic(null); sound.play("invalid"); toast.error(m.message); }
    else if (m.type === "chat" && g && m.message.room_code === g.room_code && !chatOpen) setUnread((u) => u + 1);
    else if (m.type === "reaction" && g && m.room_code === g.room_code) {
      const id = Date.now();
      setReactions((r) => ({ ...r, [m.user_id]: { emoji: m.emoji, id } }));
      setTimeout(() => setReactions((r) => (r[m.user_id]?.id === id ? { ...r, [m.user_id]: null } : r)), 2200);
    }
  });

  useEffect(() => {
    if (optimistic && st && !st.hand.includes(optimistic)) setOptimistic(null);
  }, [st, optimistic]);
  useEffect(() => {
    if (!optimistic) return undefined;
    const t = setTimeout(() => { setOptimistic(null); setPending(false); }, OPTIMISTIC_TIMEOUT_MS);
    return () => clearTimeout(t);
  }, [optimistic]);

  if (!g || !st) return <div className="min-h-screen felt flex items-center justify-center text-white" data-testid="game-loading">Loading table…</div>;

  const my = st.my_seat;
  const act = (payload) => {
    if (paused) { toast.error(paused.resuming ? "The match is resuming. Play continues in a moment." : "The match is paused."); return false; }
    if (reconnecting) { toast.error("Reconnecting to server… try again in a moment"); return false; }
    if (!send({ type: "game_action", game_id: gameId, ...payload })) { toast.error("Reconnecting… try again in a moment"); return false; }
    setPending(true);
    return true;
  };
  const playCard = (card) => {
    if (!act({ action: "play", card })) return;
    setOptimistic(card);
    sound.play("place", { delay: 110, minGap: 0 });
  };
  const exitMatch = async () => {
    setExiting(true);
    try { await api.post(`/games/${gameId}/exit`); setExitOpen(false); navigate("/home"); }
    catch (e) { toast.error(errMsg(e)); }
    setExiting(false);
  };
  const toggleSpectatorAccess = async () => {
    try {
      const { data } = await api.patch(`/rooms/${g.room_code}/spectator-access`, { enabled: !g.spectators_enabled });
      setG((current) => current && { ...current, spectators_enabled: data.enabled });
      toast.success(data.enabled ? "Private spectator access enabled" : "Spectator access revoked");
    } catch (error) { toast.error(errMsg(error)); }
  };
  const copySpectatorInvite = async () => {
    try {
      const { data } = await api.post(`/rooms/${g.room_code}/spectator-invite`);
      const inviteUrl = `${window.location.origin}/spectate/${encodeURIComponent(data.game_id)}#invite=${encodeURIComponent(data.invite)}`;
      await navigator.clipboard.writeText(inviteUrl);
      toast.success("Private spectator invitation copied");
    } catch (error) { toast.error(errMsg(error)); }
  };

  const active = g.status === "active";
  const compact = density !== "regular";
  const { mine, cards: trickCards, winner } = biddingTrick(st, optimistic, flash);
  const myTurn = active && !paused && !reconnecting && st.phase === "playing" && acting === my && !fx.dealing;
  const duration = timerSeconds(st, g.turn_duration);
  const timerFor = (seat) => (active && !reconnecting && acting === seat && g.turn_deadline && !fx.dealing
    ? <TurnTimer deadline={g.turn_deadline} phase={g.turn_phase} graceDeadline={g.turn_grace_deadline} duration={duration} serverOffsetMs={serverOffsetMs.current} />
    : null);
  const seatAt = (rel, compactSeat = density === "tiny") => {
    const p = g.players.find((x) => relSeat(x.seat, my) === rel);
    if (!p) return null;
    return <BiddingSeat player={p} st={st} mySeat={my} acting={active && !fx.dealing ? acting : null}
      pending={fx.pending[p.seat] + (mine && p.seat === my ? 1 : 0)} highlight={winner !== null && winner === p.seat}
      reaction={reactions[p.user_id]} compact={compactSeat} timer={timerFor(p.seat)} />;
  };
  const decisionTimer = <DecisionTimer deadline={active && !reconnecting ? g.turn_deadline : null} turnPhase={g.turn_phase} graceDeadline={g.turn_grace_deadline}
    duration={duration} serverOffsetMs={serverOffsetMs.current} />;

  // The centre of the table: bidding panel, trump choice, or who is deciding.
  let centre = null;
  if (active && !paused && !reconnecting && !fx.dealing && g.turn_phase !== "dealing") {
    if (st.phase === "bidding") {
      centre = st.bid_turn === my
        ? <BidPanel st={st} players={g.players} pending={pending} timer={decisionTimer}
          onBid={(value) => act({ action: "bid", bid: value })} onSkip={() => act({ action: "skip" })} />
        : <WaitingBanner testId="waiting-bid-banner">{seatName(g.players, st.bid_turn)} is bidding… highest {st.high_bid}</WaitingBanner>;
    } else if (st.phase === "trump_choice") {
      centre = st.bidder === my
        ? <TrumpChooser caller={playerName(g.players, st.trump_caller)} pending={pending} timer={decisionTimer} onPick={(suit) => act({ action: "choose_trump", suit })} />
        : <WaitingBanner testId="waiting-trump-banner">{seatName(g.players, st.trump_caller)} called trump · {seatName(g.players, st.bidder)} is choosing…</WaitingBanner>;
    }
  } else if (active && (fx.dealing || g.turn_phase === "dealing")) {
    centre = <WaitingBanner testId="dealing-banner">Dealing eight cards each…</WaitingBanner>;
  }
  const sittingOut = isSittingOut(st, my);
  const callTrump = st.can_call_trump && myTurn ? (
    <button type="button" onClick={() => act({ action: "call_trump" })} disabled={pending} data-testid="call-trump-btn"
      className="pointer-events-auto inline-flex items-center gap-1.5 rounded-full border-2 border-amber-100/80 bg-gradient-to-r from-amber-300 to-amber-500 px-4 py-2 text-xs font-black uppercase tracking-wider text-slate-950 shadow-[0_0_22px_rgba(251,191,36,.6)] transition-transform hover:scale-105 disabled:opacity-60">
      <Megaphone size={14} aria-hidden="true" /> Call trump
    </button>
  ) : null;
  const turnPill = (
    <div className={`shrink-0 text-center text-[11px] font-semibold sm:text-xs ${callTrump ? "max-sm:hidden" : ""}`} data-testid="turn-indicator">
      {sittingOut && st.phase === "playing"
        ? <span className="inline-block rounded-full border border-white/15 bg-black/50 px-3 py-1 text-white/75">Sitting out</span>
        : myTurn ? <span className="inline-block rounded-full border border-amber-100/70 bg-gradient-to-r from-amber-300 to-amber-500 px-3 py-1 font-bold text-slate-950 shadow-[0_0_18px_rgba(251,191,36,.55)]">Your turn</span>
          : st.phase === "playing" && acting !== null ? <span className="inline-block max-w-[130px] rounded-full border border-white/15 bg-black/50 px-3 py-1 align-middle text-white/85"><FitName text={playerName(g.players, acting)} /></span> : null}
    </div>
  );
  const lastTrickButton = st.last_trick ? (
    <button onClick={() => setShowLast((v) => !v)} className="game-hud-btn inline-flex h-8 shrink-0 items-center gap-1 rounded-full px-2.5 text-[11px] font-semibold" data-testid="last-trick-btn" aria-label="Last trick">
      <HistoryIcon size={13} /><span className="hidden sm:inline">Last trick</span>
    </button>
  ) : <span className="w-8 shrink-0" />;

  return (
    <MotionConfig reducedMotion="user">
      <div className="game-shell fixed inset-0 flex select-none flex-col overflow-hidden" data-testid="bidding-table" data-game-type="bidding">
        <BiddingHud st={st} players={g.players} roomCode={`ROOM ${g.room_code}`} connected={connected} compact={compact} tiny={tiny} dense={density === "short"} progress={progress}
          left={
            <DropdownMenu onOpenChange={(o) => sound.play(o ? "menu_open" : "menu_close")}>
              <DropdownMenuTrigger asChild>
                <button className="game-hud-btn flex h-9 w-9 shrink-0 items-center justify-center rounded-full" data-testid="game-menu-btn" data-sound="none" aria-label="Game menu"><Menu size={18} /></button>
              </DropdownMenuTrigger>
              <DropdownMenuContent align="start" className="w-64" data-testid="game-menu">
                <DropdownMenuItem onSelect={() => navigate("/home")} data-testid="menu-back-home"><Home size={15} className="mr-2" /> Back to dashboard (keep seat)</DropdownMenuItem>
                <DropdownMenuItem onSelect={() => setHistoryOpen(true)} data-testid="menu-round-history"><HistoryIcon size={15} className="mr-2" /> Round history</DropdownMenuItem>
                <DropdownMenuItem onSelect={() => setSoundOpen(true)} data-testid="menu-sound-settings"><Volume2 size={15} className="mr-2" /> Sound settings</DropdownMenuItem>
                <DropdownMenuItem onSelect={() => setTheme(resolvedTheme === "light" ? "dark" : "light")} data-testid="menu-theme-toggle"><SunMoon size={15} className="mr-2" /> Toggle light / dark</DropdownMenuItem>
                {active && g.can_manage_spectators && !g.is_public && <>
                  <DropdownMenuSeparator />
                  <DropdownMenuItem onSelect={toggleSpectatorAccess} data-testid="menu-toggle-spectators">
                    {g.spectators_enabled ? <EyeOff size={15} className="mr-2" /> : <Eye size={15} className="mr-2" />}
                    {g.spectators_enabled ? "Revoke spectator access" : "Enable spectator access"}
                  </DropdownMenuItem>
                  {g.spectators_enabled && <DropdownMenuItem onSelect={copySpectatorInvite} data-testid="menu-copy-spectator-invite"><Eye size={15} className="mr-2" /> Copy spectator invitation</DropdownMenuItem>}
                </>}
                {st.phase !== "match_over" && active && <>
                  <DropdownMenuSeparator />
                  <DropdownMenuItem onSelect={() => { if (window.confirm("Forfeit this match? Your team will lose.")) act({ action: "forfeit" }); }} data-testid="menu-forfeit"><Flag size={15} className="mr-2" /> Forfeit (your team loses)</DropdownMenuItem>
                  <DropdownMenuItem disabled={!!paused} onSelect={() => setExitOpen(true)} className="font-semibold text-rose-500 focus:text-rose-500" data-testid="menu-exit-match"><LogOut size={15} className="mr-2" /> {paused ? "Exit match (not while paused)" : "Exit match"}</DropdownMenuItem>
                </>}
              </DropdownMenuContent>
            </DropdownMenu>
          }
          right={
            <div className="flex items-center gap-2">
              {active && <VoicePanel gameId={gameId} eligible={active} />}
              <button onClick={() => { setChatOpen(true); setUnread(0); sound.play("menu_open"); }} data-sound="none" data-testid="open-chat-btn" aria-label="Open chat"
                className="game-hud-btn relative flex h-9 w-9 shrink-0 items-center justify-center rounded-full">
                <MessageCircle size={18} />
                {unread > 0 && <span className="absolute -right-1 -top-1 h-4 min-w-4 rounded-full border-2 border-[#0a1120] bg-rose-500 px-1 text-[10px] font-bold leading-[12px] text-white" data-testid="chat-unread-badge">{unread}</span>}
              </button>
            </div>
          } />

        <div className={`relative min-h-0 flex-1 px-1 sm:px-4 ${compact ? "pt-3 pb-1" : "py-1 sm:py-2"}`} data-testid="table-area">
          <PausedOverlay paused={paused} serverOffsetMs={serverOffsetMs.current} />
          <ReconnectingNotice show={reconnecting && active} />
          <div className="mx-auto flex h-full w-full max-w-5xl flex-col gap-1 sm:gap-2 min-[1800px]:max-w-6xl">
            {/* Above the oval (in the flow), so it never covers the top seat. */}
            {/* On landscape phones it sits in the free corner beside the top seat, so the oval keeps its height. */}
            {/* On short screens (640px tall or less) it is left out: there the oval needs that room for the side */}
            {/* seats, and the header's rose "Hath Band" badge and the seats' "Sitting out" labels say the same. */}
            <div className={`pointer-events-none empty:hidden ${tiny ? "absolute left-1 top-0 z-30 max-w-[calc(50%-72px)] [&>*]:mx-0 [&>*]:rounded-xl [&>*]:text-left" : "shrink-0 px-2 [@media(max-height:640px)]:hidden"}`}><HathBandBanner st={st} players={g.players} mySeat={my} /></div>
            {/* The five other players around the oval; you in the row below it (beside the hand on landscape phones). */}
            <BiddingRing seatAt={(rel) => seatAt(rel, tiny || (rel === 3 && compact))} landscape={tiny} topRow={compact}
              overlay={<div className="bidding-ring-overlay pointer-events-none absolute inset-0 z-40 flex justify-center">{centre}</div>}>
              <div className="bidding-board relative z-10 h-full w-full" data-testid="game-table-board">
                <div className="table-rail absolute inset-0 rounded-[40%]" />
                <BiddingTrick cards={trickCards} currentTrick={mine ? trickCards : st.trick} mySeat={my} winner={winner} inactiveSeats={st.hath_band ? [0, 1, 2, 3, 4, 5].filter((seat) => !(st.active_seats || []).includes(seat)) : []}>
                  <BiddingDealLayer flying={fx.flying} mySeat={my} dealing={fx.dealing} />
                </BiddingTrick>
              </div>
            </BiddingRing>
            {!tiny && <div className="grid min-w-0 grid-cols-[minmax(0,1fr)_auto_minmax(0,1fr)] items-center gap-2 sm:gap-4" data-testid="my-seat-row">
              <div className="flex min-w-0 justify-end">{lastTrickButton}</div>
              {seatAt(0, true)}
              <div className="flex min-w-0 items-center justify-start gap-2">{callTrump}{turnPill}</div>
            </div>}
          </div>
          {showLast && st.last_trick && (
            <div className="absolute bottom-12 left-2 z-40 flex gap-1 rounded-xl border border-amber-300/30 bg-[#0a1120]/95 p-2 shadow-[0_14px_30px_-12px_rgba(0,0,0,.95)] sm:left-4" data-testid="last-trick-panel">
              {st.last_trick.cards.map(([s, c]) => (
                <div key={c} className="text-center"><PlayingCard card={c} size="sm" markTens={false} testId={`last-trick-card-${c}`} className={s === st.last_trick.winner ? "ring-2 ring-amber-400" : ""} /><div className="mx-auto mt-0.5 max-w-[44px] text-[9px] text-white/70"><FitName text={playerName(g.players, s)} /></div></div>
              ))}
            </div>
          )}
        </div>

        <div className={sittingOut ? "opacity-50" : ""} data-testid="hand-dock" data-sitting-out={sittingOut ? "true" : undefined}>
          <FanHand cards={st.hand.filter((c) => !fx.hidden.has(c) && c !== mine)} legal={st.legal} myTurn={myTurn} pending={pending}
            onPlay={playCard} markTens={false}
            sideStart={tiny ? <>{lastTrickButton}{seatAt(0, true)}</> : null}
            sideEnd={tiny ? <>{callTrump}{turnPill}</> : null}
            sideReserve={tiny ? (narrow ? 150 : 200) : 0}
            onInvalid={() => toast.error(st.trump_caller === my && st.trump ? "You called trump: play a trump" : "You must follow the suit led")} />
        </div>
        <TrickWinBurst win={fx.trickWin} />
        <Announcement a={fx.announce} />
        {/* The result waits for the last trick's cards and progress bar, so its animation is seen first. */}
        {st.phase === "round_over" && !progress.pending && <BiddingRoundResult key={st.round_no} st={st} players={g.players} mySeat={my} nextRoundAt={reconnecting ? null : g.next_round_at} serverOffsetMs={serverOffsetMs.current} />}
        {st.phase === "round_over" && <PausedOverlay paused={paused} serverOffsetMs={serverOffsetMs.current} layer="z-[60]" />}
        {st.phase === "match_over" && !progress.pending && <BiddingMatchOver st={st} players={g.players} mySeat={my}
          rewards={g.my_rewards} practice={!!g.practice} medals={g.match_medals?.eligible ? (g.match_medals.totals?.[me?.user_id] ?? 0) : null} />}

        <Sheet open={soundOpen} onOpenChange={(o) => { setSoundOpen(o); sound.play(o ? "menu_open" : "menu_close"); }}>
          <SheetContent side="left" className="w-[92vw] sm:max-w-sm" data-testid="sound-settings-drawer">
            <SheetHeader><SheetTitle className="font-display">Sound</SheetTitle></SheetHeader>
            <div className="mt-6"><SoundSettings /></div>
          </SheetContent>
        </Sheet>
        <Sheet open={historyOpen} onOpenChange={setHistoryOpen}>
          <SheetContent side="left" className="w-[92vw] sm:max-w-md" data-testid="round-history-drawer">
            <SheetHeader>
              <SheetTitle className="font-display">Round history</SheetTitle>
              <p className="text-sm text-muted-foreground">Completed rounds in this match</p>
            </SheetHeader>
            <div className="mt-5 max-h-[calc(100dvh-120px)] space-y-2 overflow-y-auto pr-1"><RoundHistoryList rounds={st.rounds} players={g.players} /></div>
          </SheetContent>
        </Sheet>
        <AlertDialog open={exitOpen} onOpenChange={setExitOpen}>
          <AlertDialogContent data-testid="exit-match-dialog">
            <AlertDialogHeader>
              <AlertDialogTitle>Exit match?</AlertDialogTitle>
              <AlertDialogDescription data-testid="exit-match-dialog-text">Leaving ends the match for everyone: your team forfeits and the other team wins.</AlertDialogDescription>
              <p className="text-sm text-rose-200" data-testid="exit-match-forfeit-terms">{exitTerms(g)}</p>
            </AlertDialogHeader>
            <AlertDialogFooter>
              <AlertDialogCancel data-testid="exit-match-cancel-btn">Cancel</AlertDialogCancel>
              <AlertDialogAction data-testid="exit-match-confirm-btn" disabled={exiting || !!paused} onClick={(e) => { e.preventDefault(); exitMatch(); }}
                className="bg-rose-600 text-white hover:bg-rose-500">{exiting ? "Exiting…" : "Exit match"}</AlertDialogAction>
            </AlertDialogFooter>
          </AlertDialogContent>
        </AlertDialog>
        <Sheet open={chatOpen} onOpenChange={(o) => { setChatOpen(o); sound.play(o ? "menu_open" : "menu_close"); if (o) setUnread(0); }}>
          <SheetContent side="right" className="flex w-[92vw] flex-col sm:max-w-sm" data-testid="chat-drawer">
            <SheetHeader><SheetTitle className="font-display">Table chat</SheetTitle></SheetHeader>
            <ReactionBar roomCode={g.room_code} />
            <ChatPanel roomCode={g.room_code} className="mt-2 flex-1" compact />
          </SheetContent>
        </Sheet>
      </div>
    </MotionConfig>
  );
}
