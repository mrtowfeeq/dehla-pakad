import { useCallback, useEffect, useRef, useState } from "react";
import { toast } from "sonner";
import { useApp, useSocketEvent } from "@/context/AppContext";
import { useVerifiedRequest } from "@/hooks/useVerifiedRequest";
import { verificationErrorMessage } from "@/lib/adminAccess";
import { errMsg } from "@/lib/api";

const CLEARED_NOTE = {
  "match ended": "The match ended. The private cards were cleared.",
  "permission revoked": "Your permission to see private cards was removed.",
  "spectator access revoked": "Access to this match ended. The private cards were cleared.",
  "new connection": "This view reconnected. Show the private cards again if you still need them.",
  "switched match": "You opened another match. The private cards here were cleared.",
};

/**
 * An administrator's privileged tools in the admin spectator view (v1.2.0 Phase 2).
 *
 * The server gives this view a session id when it joins (admin_spectator_session). Showing private cards
 * and joining voice each ask the server for a grant bound to that session, after a recent sign-in. Private
 * hands are kept in memory only (never stored, never logged) and are dropped at once when they are hidden,
 * when the server ends the grant, when the connection drops, or when this view closes or changes match.
 * A reconnection gets a new session: nothing is shown again until the administrator asks again.
 */
export function useAdminSupervision({ gameId, enabled }) {
  const { api, connected } = useApp();
  const verifiedRequest = useVerifiedRequest(api);
  const [session, setSession] = useState(null);
  const [cardsWanted, setCardsWanted] = useState(false);
  const [hands, setHands] = useState(null);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState("");
  const wantedRef = useRef(false);

  const clearCards = useCallback((note = "") => {
    wantedRef.current = false;
    setCardsWanted(false);
    setHands(null);
    setNotice(note);
  }, []);

  useEffect(() => {
    clearCards();
    setSession(null);
  }, [gameId, clearCards]);

  useEffect(() => {
    if (connected) return;
    if (wantedRef.current) clearCards("The connection dropped. The private cards were cleared.");
    setSession(null);
  }, [connected, clearCards]);

  useEffect(() => () => { wantedRef.current = false; }, []);

  useSocketEvent((message) => {
    if (!enabled || message.game_id !== gameId) return;
    if (message.type === "admin_spectator_session") {
      // A new admin view: nothing privileged carries over from an earlier one.
      if (wantedRef.current) clearCards(CLEARED_NOTE["new connection"]);
      setSession(message);
    } else if (message.type === "admin_private_cards") {
      // Every message is the full current hands, pushed by the server after each change (no polling).
      if (wantedRef.current && Array.isArray(message.hands)) {
        const next = { seq: message.seq, phase: message.phase, round_no: message.round_no, hands: message.hands,
          active_seats: Array.isArray(message.active_seats) ? message.active_seats : null };
        setHands((current) => (current && Number.isFinite(current.seq) && Number.isFinite(next.seq)
          && next.seq < current.seq ? current : next));
      }
    } else if (message.type === "admin_private_cards_cleared") {
      clearCards(CLEARED_NOTE[message.reason] || "");
    } else if (message.type === "spectator_error" || message.type === "spectator_access_revoked") {
      clearCards();
      setSession(null);
    }
  });

  const showCards = useCallback(async () => {
    if (!session?.session_id || !session.can_view_cards || busy || wantedRef.current) return;
    wantedRef.current = true;
    setCardsWanted(true);  // the microphone is locked from this moment
    setNotice("");
    setBusy(true);
    try {
      await verifiedRequest({ method: "post", url: `/admin/matches/${encodeURIComponent(gameId)}/private-cards`,
        data: { session_id: session.session_id } });
    } catch (failure) {
      clearCards();
      if (failure?.code !== "reverification_cancelled") toast.error(verificationErrorMessage(failure) || errMsg(failure));
    } finally {
      setBusy(false);
    }
  }, [busy, clearCards, gameId, session, verifiedRequest]);

  const hideCards = useCallback(() => {
    clearCards();  // gone from the screen first, then the server ends the grant
    api.delete(`/admin/matches/${encodeURIComponent(gameId)}/private-cards`).catch(() => {
      toast.error("The server could not confirm that the cards were hidden. Leave this view to end access.");
    });
  }, [api, clearCards, gameId]);

  const requestVoice = useCallback(async () => {
    if (!session?.session_id || !session.can_use_voice) return false;
    try {
      await verifiedRequest({ method: "post", url: `/admin/matches/${encodeURIComponent(gameId)}/voice-access`,
        data: { session_id: session.session_id } });
      return true;
    } catch (failure) {
      if (failure?.code !== "reverification_cancelled") toast.error(verificationErrorMessage(failure) || errMsg(failure));
      return false;
    }
  }, [gameId, session, verifiedRequest]);

  const releaseVoice = useCallback(() => {
    api.delete(`/admin/matches/${encodeURIComponent(gameId)}/voice-access`).catch(() => {});
  }, [api, gameId]);

  return { session, hands, cardsWanted, busy, notice, showCards, hideCards, requestVoice, releaseVoice,
    dismissNotice: () => setNotice("") };
}
