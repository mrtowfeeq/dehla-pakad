import { useEffect, useState } from "react";
import { useNavigate } from "react-router-dom";
import { toast } from "sonner";
import { Check, LockKeyhole, Users } from "lucide-react";
import { useApp } from "@/context/AppContext";
import { usePlatform } from "@/context/PlatformContext";
import { BlockedHint } from "@/components/MaintenanceBanner";
import { blockMessage } from "@/lib/platform";
import { errMsg } from "@/lib/api";
import { TargetPicker } from "@/components/TargetPicker";
import { BIDDING, BIDDING_TARGETS, DEHLA_PAKAD, GAME_META } from "@/lib/games";

const TURN_DURATIONS = [15, 20, 30, 45, 60];

// One selectable game. available: false shows it locked ("coming soon").
function GameCard({ type, selected, available, devOnly, onSelect }) {
  const meta = GAME_META[type];
  return (
    <button type="button" onClick={onSelect} disabled={!available} aria-pressed={selected} data-testid={`game-option-${type}`}
      className={`group relative overflow-hidden rounded-3xl border-2 p-5 text-left transition-all disabled:cursor-not-allowed disabled:opacity-55 ${selected
        ? "border-amber-300 bg-gradient-to-br from-amber-300/15 via-[#16213a] to-[#0b1222] shadow-[0_0_0_4px_rgba(251,191,36,.15),0_20px_40px_-24px_rgba(0,0,0,.95)]"
        : "border-white/10 bg-gradient-to-br from-[#16213a] to-[#0b1222] hover:border-amber-300/50"}`}>
      <div className="pointer-events-none absolute -right-6 -top-6 h-28 w-28 rounded-full bg-[radial-gradient(circle,rgba(251,191,36,.22),transparent_65%)]" aria-hidden="true" />
      <div className="flex items-start justify-between gap-3">
        <div>
          <p className="text-[10px] font-bold uppercase tracking-[0.2em] text-amber-200/75">{meta.tagline}</p>
          <h2 className="mt-1 font-display text-2xl text-amber-50">{meta.name}</h2>
        </div>
        <span className={`flex h-7 w-7 shrink-0 items-center justify-center rounded-full border-2 ${selected ? "border-amber-200 bg-amber-300 text-slate-950" : "border-white/25"}`} aria-hidden="true">
          {selected && <Check size={14} strokeWidth={3} />}
        </span>
      </div>
      <p className="mt-3 text-sm text-white/65">{meta.summary}</p>
      <div className="mt-4 flex flex-wrap gap-2 text-[11px] font-semibold">
        <span className="inline-flex items-center gap-1 rounded-full border border-white/10 bg-black/25 px-2.5 py-1 text-white/75"><Users size={12} aria-hidden="true" /> {meta.seats} players</span>
        <span className="rounded-full border border-white/10 bg-black/25 px-2.5 py-1 text-white/75">{meta.seats / 2} vs {meta.seats / 2}</span>
        {devOnly && <span className="rounded-full border border-sky-300/40 bg-sky-300/10 px-2.5 py-1 text-sky-200" data-testid={`game-dev-badge-${type}`}>Local test</span>}
        {!available && <span className="inline-flex items-center gap-1 rounded-full border border-white/10 bg-black/25 px-2.5 py-1 text-white/55"><LockKeyhole size={11} aria-hidden="true" /> Coming soon</span>}
      </div>
    </button>
  );
}

export default function CreateRoom() {
  const { api } = useApp();
  const blocked = blockMessage(usePlatform().status);
  const navigate = useNavigate();
  const [gameType, setGameType] = useState(DEHLA_PAKAD);
  const [games, setGames] = useState(null);
  const [target, setTarget] = useState(GAME_META[DEHLA_PAKAD].defaultTarget);
  const [turnDuration, setTurnDuration] = useState(30);
  const [busy, setBusy] = useState(false);

  // Which games the server lets this player host. Without an answer only Dehla Pakad is offered.
  useEffect(() => {
    let cancelled = false;
    Promise.resolve().then(() => api.get("/games"))
      .then((r) => { if (!cancelled && Array.isArray(r?.data)) setGames(r.data); })
      .catch(() => {});
    return () => { cancelled = true; };
  }, [api]);
  const info = (type) => games?.find((g) => g.game_type === type);
  const available = (type) => type === DEHLA_PAKAD || !!info(type)?.private_rooms;
  const bidding = gameType === BIDDING;

  const pick = (type) => {
    if (type === gameType) return;
    setGameType(type);
    setTarget(GAME_META[type].defaultTarget);
  };

  const create = async () => {
    setBusy(true);
    try {
      // Dehla Pakad keeps the request older servers know (no game type means Dehla Pakad).
      const body = bidding ? { game_type: BIDDING, target, turn_duration: turnDuration } : { target, turn_duration: turnDuration };
      const { data } = await api.post("/rooms", body);
      navigate(`/room/${data.code}`);
    } catch (e) { toast.error(errMsg(e)); setBusy(false); }
  };

  return (
    <div className="max-w-3xl" data-testid="create-room-page">
      <p className="eyebrow">Private room</p>
      <h1 className="font-display text-4xl mt-3">Host a table</h1>
      <p className="text-muted-foreground mt-3">Choose a game. You'll get an invite code to share; in the lobby you arrange seats and teams, choose the dealer and start when everyone is ready.</p>
      <div className="mt-8 grid gap-4 sm:grid-cols-2" role="group" aria-label="Game" data-testid="game-selection">
        {[DEHLA_PAKAD, BIDDING].map((type) => (
          <GameCard key={type} type={type} selected={gameType === type} available={available(type)}
            devOnly={type !== DEHLA_PAKAD && !!info(type)?.local_development} onSelect={() => pick(type)} />
        ))}
      </div>
      {bidding && (
        <p className="mt-4 rounded-2xl border border-sky-300/30 bg-sky-300/10 px-4 py-3 text-sm text-sky-100" data-testid="bidding-practice-note">
          {info(BIDDING)?.local_development ? "Bidding is in local testing. " : ""}With six players and no bots, wins, XP and medals count{info(BIDDING)?.stakes ? "; choose a coin table in the lobby" : ""}. Any bot makes it a practice match with no rewards.
        </p>
      )}
      <div className="mt-10 max-w-lg">
        <div className="font-semibold mb-3">{bidding ? "Target Lead" : "Match target"}</div>
        {bidding
          ? <TargetPicker key="bidding" value={target} onChange={setTarget} presets={BIDDING_TARGETS.presets} min={BIDDING_TARGETS.min} max={BIDDING_TARGETS.max} />
          : <TargetPicker key="dehla" value={target} onChange={setTarget} />}
        {bidding && <p className="mt-2 text-sm text-muted-foreground">The points a team must be ahead of the other team to win: any lead from {BIDDING_TARGETS.min} to {BIDDING_TARGETS.max}.</p>}
      </div>
      <div className="mt-6 max-w-lg">
        <label htmlFor="room-turn-duration" className="mb-2 block font-semibold">{bidding ? "Card timer" : "Turn duration"}</label>
        <select id="room-turn-duration" data-testid="create-room-turn-duration" value={turnDuration}
          onChange={(event) => setTurnDuration(Number(event.target.value))}
          className="w-full rounded-xl border border-input bg-background px-4 py-3 outline-none focus:ring-2 focus:ring-ring">
          {TURN_DURATIONS.map((seconds) => <option key={seconds} value={seconds}>{seconds} seconds</option>)}
        </select>
        <p className="mt-2 text-sm text-muted-foreground">
          {bidding ? "Time for each card, plus 5 extra seconds. Bidding and choosing trump have 15 seconds each." : "All players will share the same server-timed turn deadline."}
        </p>
      </div>
      <button className="btn-gold mt-10 px-8 py-3" onClick={create} disabled={busy || !available(gameType) || !!blocked} data-testid="create-room-submit-btn">
        {busy ? "Creating…" : `Create ${GAME_META[gameType].name} room`}
      </button>
      <BlockedHint message={blocked} />
    </div>
  );
}
