import { useEffect, useState } from "react";
import { useParams } from "react-router-dom";
import { useApp } from "@/context/AppContext";
import GameTable from "@/pages/GameTable";
import BiddingTable from "@/pages/BiddingTable";
import { BIDDING, DEHLA_PAKAD, gameTypeOf, knownGameType, rememberGameType } from "@/lib/games";

// /game/:gameId opens the table of the match's game. The game is known at once when this tab started or
// opened the match before (lobby, refresh); otherwise it is read from the match itself. Each table then
// loads and follows the match as before.
export default function GameRoute() {
  const { gameId } = useParams();
  const { api } = useApp();
  const [found, setFound] = useState(() => ({ id: gameId, type: knownGameType(gameId) }));
  const type = found.id === gameId ? found.type : knownGameType(gameId);

  useEffect(() => {
    if (type) return undefined;
    let cancelled = false;
    api.get(`/games/${gameId}`)
      .then((r) => { const t = gameTypeOf(r.data); rememberGameType(gameId, t); if (!cancelled) setFound({ id: gameId, type: t }); })
      .catch(() => { if (!cancelled) setFound({ id: gameId, type: DEHLA_PAKAD }); }); // its table reports the error
    return () => { cancelled = true; };
  }, [api, gameId, type]);

  if (!type) return <div className="min-h-screen felt flex items-center justify-center text-white" data-testid="game-loading">Loading table…</div>;
  return type === BIDDING ? <BiddingTable key={gameId} /> : <GameTable key={gameId} />;
}
