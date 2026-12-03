import { EyeOff } from "lucide-react";
import { PlayingCard } from "@/components/PlayingCard";
import { TEAM_NAME } from "@/lib/api";

/** Every seat's held cards for an administrator, grouped by team. Read only; nothing here acts on the match. */
export function AdminPrivateHands({ data, players, bidding = false, onHide }) {
  const bySeat = new Map((players || []).map((player) => [player.seat, player]));
  const active = data.active_seats ? new Set(data.active_seats) : null;
  const teams = [0, 1].map((team) => data.hands.filter((hand) => (bySeat.get(hand.seat)?.team ?? hand.seat % 2) === team));
  return (
    <section aria-label="Private cards" data-testid="admin-private-hands"
      className="fixed inset-x-0 bottom-0 z-40 max-h-[45vh] overflow-y-auto border-t border-amber-200/25 bg-[#06110c]/95 px-3 pb-[max(10px,env(safe-area-inset-bottom))] pt-2 text-white shadow-2xl backdrop-blur-xl sm:inset-x-auto sm:bottom-3 sm:right-3 sm:w-[min(44rem,calc(100vw-1.5rem))] sm:rounded-2xl sm:border">
      <header className="sticky top-0 z-10 -mx-3 flex items-center justify-between gap-2 bg-[#06110c]/95 px-3 pb-2">
        <div className="min-w-0">
          <h2 className="text-xs font-bold uppercase tracking-wider text-amber-100">Private cards · administrators only</h2>
          <p className="text-[10px] text-white/50">Round {data.round_no ?? "—"} · {String(data.phase || "").replaceAll("_", " ")} · not shown to anyone else</p>
        </div>
        <button type="button" onClick={onHide} data-testid="admin-hide-cards-panel"
          className="inline-flex shrink-0 items-center gap-1 rounded-full border border-white/15 bg-white/5 px-3 py-1.5 text-xs font-semibold text-white hover:bg-white/10">
          <EyeOff size={13} /> Hide
        </button>
      </header>
      <div className="grid gap-2 sm:grid-cols-2">
        {teams.map((hands, team) => (
          <div key={team} className={`rounded-xl border p-2 ${team === 0 ? "border-sky-300/25" : "border-amber-300/25"}`} data-testid={`admin-hands-team-${team}`}>
            <h3 className={`mb-1 text-[10px] font-bold uppercase tracking-wider ${team === 0 ? "text-sky-300" : "text-amber-300"}`}>{TEAM_NAME[team]}</h3>
            <ul className="space-y-2">
              {hands.map(({ seat, cards }) => {
                const player = bySeat.get(seat);
                const out = active && !active.has(seat);
                return (
                  <li key={seat} className={out ? "opacity-50" : ""} data-testid={`admin-hand-seat-${seat}`}>
                    <div className="flex items-baseline justify-between gap-2 text-[11px]">
                      <span className="truncate font-semibold">{player?.display_name || player?.username || `Seat ${seat + 1}`}</span>
                      <span className="shrink-0 text-white/50">Seat {seat + 1} · {cards.length} card{cards.length === 1 ? "" : "s"}{out ? " · sitting out (Hath Band)" : ""}</span>
                    </div>
                    <div className="mt-1 flex flex-wrap gap-1">
                      {cards.length === 0
                        ? <span className="text-[10px] text-white/40">No cards</span>
                        : cards.map((card) => <PlayingCard key={card} card={card} size="xs" markTens={!bidding} testId={`admin-card-${seat}-${card}`} />)}
                    </div>
                  </li>
                );
              })}
            </ul>
          </div>
        ))}
      </div>
    </section>
  );
}
