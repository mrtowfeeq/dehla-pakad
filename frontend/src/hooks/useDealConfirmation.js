import { useEffect } from "react";

// Tells the server this player has finished seeing the deal. The server starts the first turn (and its
// timer) once every player has confirmed, or at its own safety limit; nothing here carries a time.
// dealtRound: the round whose whole deal has been shown (useTableEffects), or null.
// Sent again after a reconnect while the server is still waiting; the server ignores repeats.
export function useDealConfirmation(g, dealtRound, connected, send) {
  const gameId = g?.game_id;
  const round = g?.state?.round_no;
  const ready = g?.status === "active" && g.turn_phase === "dealing" && dealtRound === round;

  useEffect(() => {
    if (connected && ready) send({ type: "deal_complete", game_id: gameId, round });
  }, [connected, ready, gameId, round, send]);
}
