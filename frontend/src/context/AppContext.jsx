import { createContext, useCallback, useContext, useEffect, useRef, useState } from "react";
import { useAuth } from "@clerk/react";
import { useApi, WS_URL } from "@/lib/api";
import {
  SESSION_REPLACED_CLOSE,
  SESSION_REPLACED_CODE,
  SESSION_REPLACED_EVENT,
  notifySessionReplaced,
  resetSessionReplacedNotice,
} from "@/lib/sessionReplaced";

const Ctx = createContext(null);
export const useApp = () => useContext(Ctx);

// Reconnection (v1.2.1): exponential backoff from 0.5 s with +/-25 % random spread, never more than 10 s, so
// browsers dropped together (a backend restart) do not all retry at the same instant and a long outage costs
// at most one attempt per browser every 6-10 s.
export const RECONNECT_BASE_DELAY_MS = 500;
export const RECONNECT_MAX_DELAY_MS = 10000;
export const RECONNECT_JITTER = 0.25;
// The backoff starts again only once a connection has stayed authenticated this long without a break and, with
// an active match, that match's state has arrived on it. A connection that authenticates and is then closed at
// once (an overloaded server closing with 1013, again and again) therefore keeps the delays growing.
export const STABLE_CONNECTION_MS = 10000;
// Closes after which retrying cannot help: 4428 = no player profile. 4401 (authentication refused) is retried
// once with a fresh token, then treated as final. 4409 (session replaced) is handled on its own.
export const TERMINAL_CLOSE_CODES = new Set([4428]);
export const AUTH_REFUSED_CLOSE = 4401;
export const MAX_AUTH_REFUSALS = 2;

/** The delay before reconnection attempt ``attempt`` (0-based); ``random`` is a number in [0, 1). */
export function reconnectDelay(attempt, random = Math.random()) {
  // The base stops growing where its largest spread value reaches the cap, so the spread is kept at the cap.
  const base = Math.min(RECONNECT_BASE_DELAY_MS * 2 ** Math.min(attempt, 10),
    RECONNECT_MAX_DELAY_MS / (1 + RECONNECT_JITTER));
  const spread = base * (1 + RECONNECT_JITTER * (2 * random - 1));
  return Math.round(Math.min(Math.max(spread, 0), RECONNECT_MAX_DELAY_MS));
}

export function AppProvider({ children }) {
  const { isSignedIn, getToken, signOut } = useAuth();
  const api = useApi();
  const [me, setMe] = useState(null);
  const [meError, setMeError] = useState(null);
  const [connected, setConnected] = useState(false);
  const wsRef = useRef(null);
  const listeners = useRef(new Set());

  const refreshMe = useCallback(async () => {
    try {
      const { data } = await api.get("/me");
      setMe(data);
      setMeError(null);
      return data;
    } catch (e) {
      setMeError(e);
    }
  }, [api]);

  useEffect(() => {
    if (isSignedIn) refreshMe();
    else setMe(null);
  }, [isSignedIn, refreshMe]);

  // The latest refreshMe for the socket effect, without making the socket reconnect when it changes.
  const refreshMeRef = useRef(refreshMe);
  refreshMeRef.current = refreshMe;

  useEffect(() => {
    if (isSignedIn) resetSessionReplacedNotice();
  }, [isSignedIn]);

  // A newer login on another device replaced this session: drop the socket and sign this browser out.
  useEffect(() => {
    const onReplaced = () => {
      const ws = wsRef.current;
      wsRef.current = null;
      setConnected(false);
      try { ws?.close(); } catch { /* already closed by the server */ }
      setMe(null);
      const toSignIn = () => { try { window.location.assign("/sign-in"); } catch { /* non-browser test env */ } };
      if (typeof signOut !== "function") return toSignIn();
      Promise.resolve()
        .then(() => signOut({ redirectUrl: "/sign-in" }))
        .catch(toSignIn);
    };
    window.addEventListener(SESSION_REPLACED_EVENT, onReplaced);
    return () => window.removeEventListener(SESSION_REPLACED_EVENT, onReplaced);
  }, [signOut]);

  const send = useCallback((msg) => {
    const ws = wsRef.current;
    if (ws && ws.readyState === WebSocket.OPEN) {
      try { ws.send(JSON.stringify(msg)); return true; } catch { return false; }
    }
    return false;
  }, []);

  const subscribe = useCallback((fn) => {
    listeners.current.add(fn);
    return () => listeners.current.delete(fn);
  }, []);

  useEffect(() => {
    if (!isSignedIn || !me?.username) return;
    let stop = false;
    let retry = 0;
    let timer = null;
    let tokenRequestInFlight = false;
    let hellos = 0;
    let authRefusals = 0;
    // State of the current connection only (reset at its hello and when it closes):
    let stableTimer = null;
    let stable = false;       // authenticated and up for STABLE_CONNECTION_MS without a break
    let awaitingGame = null;  // the active match whose state must arrive before the backoff starts again

    const isConnectingOrOpen = (ws) => ws && (
      ws.readyState === WebSocket.CONNECTING || ws.readyState === WebSocket.OPEN
    );

    const clearRetryTimer = () => {
      if (timer !== null) {
        clearTimeout(timer);
        timer = null;
      }
    };

    const clearStableTimer = () => {
      if (stableTimer !== null) {
        clearTimeout(stableTimer);
        stableTimer = null;
      }
    };

    // The current connection ended (closed, replaced, refused): nothing it achieved carries over to the next.
    const forgetConnection = () => {
      clearStableTimer();
      stable = false;
      awaitingGame = null;
    };

    // Stable and synchronized: the next drop starts from the shortest delay again.
    const resetBackoffIfHealthy = () => {
      if (!stable || awaitingGame) return;
      retry = 0;
      authRefusals = 0;
    };

    // Final: no timer, no further attempt (until the page is loaded again).
    const stopForGood = () => {
      stop = true;
      clearRetryTimer();
      forgetConnection();
    };

    // Never overlapping: one timer at a time, and no attempt while a sign-in token is being fetched.
    const scheduleReconnect = (delay) => {
      if (stop || timer !== null) return;
      timer = setTimeout(() => {
        timer = null;
        void connect();
      }, delay);
    };

    const connect = async () => {
      if (stop || tokenRequestInFlight) return;

      const current = wsRef.current;
      if (isConnectingOrOpen(current)) return;
      if (current) {
        wsRef.current = null;
        setConnected(false);
      }

      tokenRequestInFlight = true;
      let token;
      try { token = await getToken(); } catch { token = null; }
      tokenRequestInFlight = false;
      if (stop) return;
      if (!token) { scheduleReconnect(reconnectDelay(retry++)); return; }

      const active = wsRef.current;
      if (isConnectingOrOpen(active)) return;

      let ws;
      try {
        ws = new WebSocket(WS_URL);
      } catch {
        scheduleReconnect(reconnectDelay(retry++));
        return;
      }
      wsRef.current = ws;
      ws.onopen = () => {
        if (stop || wsRef.current !== ws) return;
        try { ws.send(JSON.stringify({ type: "auth", token })); } catch { ws.close(); }
      };
      ws.onmessage = (e) => {
        if (stop || wsRef.current !== ws) return;
        let msg;
        try { msg = JSON.parse(e.data); } catch { return; }
        if (msg.type === SESSION_REPLACED_CODE) {
          stopForGood();
          setConnected(false);
          wsRef.current = null;
          try { ws.close(SESSION_REPLACED_CLOSE); } catch { /* the server closes it too */ }
          notifySessionReplaced(msg.message);
          return;
        }
        if (msg.type === "account_restricted") {
          clearRetryTimer();
          forgetConnection();
          setConnected(false);
          wsRef.current = null;
          try { ws.close(4423); } catch { /* the server may already have closed the restricted socket */ }
          const expiresAt = typeof msg.expires_at === "string" ? Date.parse(msg.expires_at) : NaN;
          if (Number.isFinite(expiresAt)) {
            scheduleReconnect(Math.max(250, expiresAt - Date.now() + 250));
          } else {
            stopForGood();
          }
        }
        if (msg.type === "hello") {
          // Authenticated, but not yet a reason to start the backoff again: that needs STABLE_CONNECTION_MS on
          // this connection without a break and, with an active match, that match's state on this connection.
          authRefusals = 0;
          setConnected(true);
          forgetConnection();
          awaitingGame = typeof msg.active_game_id === "string" && msg.active_game_id ? msg.active_game_id : null;
          stableTimer = setTimeout(() => {
            stableTimer = null;
            if (stop || wsRef.current !== ws) return;
            stable = true;
            resetBackoffIfHealthy();
          }, STABLE_CONNECTION_MS);
          // Reconnected: coin and medal updates sent while this browser was away (or to a connection the
          // server closed because it could not keep up) are re-read from the stored profile.
          if (hellos++ > 0) void refreshMeRef.current();
        }
        if (msg.type === "game_state" && awaitingGame && msg.game_id === awaitingGame) {
          awaitingGame = null;
          resetBackoffIfHealthy();
        }
        // The server sends the new balance after every coin change (stake, payout, daily reward…).
        if (msg.type === "wallet" && Number.isFinite(msg.coins)) {
          setMe((current) => (current ? { ...current, coins: msg.coins } : current));
        }
        // Lifetime medals after a round award (computed and stored only by the server).
        if (msg.type === "medals" && Number.isFinite(msg.medals)) {
          setMe((current) => (current ? { ...current, medals: msg.medals } : current));
        }
        listeners.current.forEach((fn) => fn(msg));
      };
      ws.onclose = (event) => {
        if (wsRef.current !== ws) return;
        wsRef.current = null;
        setConnected(false);
        forgetConnection();
        const code = event?.code;
        if (code === SESSION_REPLACED_CLOSE) {
          // Never reconnect a replaced session; the newer login owns the account now.
          stopForGood();
          notifySessionReplaced();
          return;
        }
        if (TERMINAL_CLOSE_CODES.has(code)) {
          stopForGood();
          return;
        }
        if (code === AUTH_REFUSED_CLOSE) {
          authRefusals += 1;
          if (authRefusals >= MAX_AUTH_REFUSALS) {
            // Refused again with a fresh token: final, not a reason to keep knocking.
            stopForGood();
            return;
          }
        }
        scheduleReconnect(reconnectDelay(retry++));
      };
    };

    void connect();
    const ping = setInterval(() => send({ type: "ping" }), 25000);
    const onOnline = () => {
      const ws = wsRef.current;
      if (isConnectingOrOpen(ws)) return;
      clearRetryTimer();
      retry = 0;
      void connect();
    };
    window.addEventListener("online", onOnline);
    return () => {
      stopForGood();
      clearInterval(ping);
      window.removeEventListener("online", onOnline);
      const ws = wsRef.current;
      wsRef.current = null;
      setConnected(false);
      ws?.close();
    };
  }, [isSignedIn, me?.username, getToken, send]);

  return (
    <Ctx.Provider value={{ me, meError, refreshMe, api, send, subscribe, connected }}>{children}</Ctx.Provider>
  );
}

export function useSocketEvent(handler) {
  const { subscribe } = useApp();
  const ref = useRef(handler);
  ref.current = handler;
  const listener = useRef(null);
  if (!listener.current) listener.current = (m) => ref.current(m);
  useEffect(() => subscribe(listener.current), [subscribe]);
}
