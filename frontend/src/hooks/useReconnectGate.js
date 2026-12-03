import { useCallback, useEffect, useRef, useState } from "react";

/**
 * True from the moment the game WebSocket drops until a fresh game state for this match has been received
 * on the new connection. While true, the table must not show a countdown from the old deadline nor accept
 * moves: only the server's state after the reconnect is authoritative. Nothing is ever extended locally.
 *
 * Returns [reconnecting, markSynced]; call markSynced when a game_state for this match arrives.
 * Before the first connection (the page is still loading) it stays false: the REST snapshot is shown.
 */
export function useReconnectGate(connected) {
  const wasConnected = useRef(false);
  const [waiting, setWaiting] = useState(false);
  useEffect(() => {
    if (connected) wasConnected.current = true;
    else if (wasConnected.current) setWaiting(true);
  }, [connected]);
  const markSynced = useCallback(() => setWaiting(false), []);
  // While disconnected the state is stale even before the effect above has run.
  return [waiting || (wasConnected.current && !connected), markSynced];
}
