import React, { act } from "react";
import { createRoot } from "react-dom/client";
import {
  AppProvider,
  RECONNECT_MAX_DELAY_MS,
  STABLE_CONNECTION_MS,
  reconnectDelay,
  useApp,
  useSocketEvent,
} from "./AppContext";

jest.mock("@clerk/react", () => ({ useAuth: () => global.__dehlaAuth }));
jest.mock("@/lib/api", () => ({ useApi: () => global.__dehlaApi, WS_URL: "ws://dehla.test/api/ws" }));

global.IS_REACT_ACT_ENVIRONMENT = true;

class MockWebSocket {
  static CONNECTING = 0;
  static OPEN = 1;
  static CLOSING = 2;
  static CLOSED = 3;
  static instances = [];

  constructor(url) {
    this.url = url;
    this.readyState = MockWebSocket.CONNECTING;
    this.sent = [];
    this.closeCalls = 0;
    MockWebSocket.instances.push(this);
  }

  send(raw) {
    if (this.readyState !== MockWebSocket.OPEN) throw new Error("WebSocket is not open");
    this.sent.push(JSON.parse(raw));
  }

  open() {
    this.readyState = MockWebSocket.OPEN;
    this.onopen?.();
  }

  message(message) {
    this.onmessage?.({ data: JSON.stringify(message) });
  }

  serverClose(code) {
    this.readyState = MockWebSocket.CLOSED;
    this.onclose?.(code === undefined ? undefined : { code });
  }

  close() {
    this.closeCalls += 1;
    this.readyState = MockWebSocket.CLOSED;
    this.onclose?.();
  }
}

let root;
let container;
let currentApp;
let getToken;
let originalWebSocket;

function AppProbe() {
  currentApp = useApp();
  return null;
}

function EventListener({ handler }) {
  useSocketEvent(handler);
  return null;
}

async function renderApp(listener = null) {
  await act(async () => {
    root.render(
      <AppProvider>
        <AppProbe />
        {listener && <React.StrictMode>{listener}</React.StrictMode>}
      </AppProvider>,
    );
  });
  await act(async () => {
    await Promise.resolve();
    await Promise.resolve();
  });
}

async function waitForSocket() {
  await renderApp();
}

beforeEach(() => {
  MockWebSocket.instances = [];
  originalWebSocket = global.WebSocket;
  global.WebSocket = MockWebSocket;
  getToken = jest.fn().mockResolvedValue("session-token");
  global.__dehlaAuth = { isSignedIn: true, getToken };
  global.__dehlaApi = { get: jest.fn().mockResolvedValue({ data: { username: "player" } }) };
  container = document.createElement("div");
  document.body.appendChild(container);
  root = createRoot(container);
  currentApp = null;
});

afterEach(() => {
  if (root) act(() => root.unmount());
  root = null;
  container?.remove();
  jest.useRealTimers();
  delete global.__dehlaAuth;
  delete global.__dehlaApi;
  if (originalWebSocket === undefined) delete global.WebSocket;
  else global.WebSocket = originalWebSocket;
});

test("does not open a second socket while token retrieval is in flight", async () => {
  let resolveToken;
  getToken.mockReturnValue(new Promise((resolve) => { resolveToken = resolve; }));

  await waitForSocket();
  expect(getToken).toHaveBeenCalledTimes(1);
  act(() => {
    window.dispatchEvent(new Event("online"));
    window.dispatchEvent(new Event("online"));
  });
  expect(getToken).toHaveBeenCalledTimes(1);

  await act(async () => {
    resolveToken("session-token");
    await Promise.resolve();
    await Promise.resolve();
  });
  expect(MockWebSocket.instances).toHaveLength(1);
});

test("does not reconnect while the current socket is CONNECTING", async () => {
  await waitForSocket();
  expect(MockWebSocket.instances).toHaveLength(1);
  expect(MockWebSocket.instances[0].readyState).toBe(MockWebSocket.CONNECTING);

  act(() => {
    window.dispatchEvent(new Event("online"));
    window.dispatchEvent(new Event("online"));
  });
  expect(MockWebSocket.instances).toHaveLength(1);
});

test("does not guess the route game from hello; reconnect exposes an authenticated socket", async () => {
  const handler = jest.fn();
  await renderApp(<EventListener handler={handler} />);
  const first = MockWebSocket.instances[0];

  act(() => {
    first.open();
    first.message({ type: "hello", active_game_id: "game-1" });
  });
  expect(first.sent).toContainEqual({ type: "auth", token: "session-token" });
  expect(first.sent).not.toContainEqual(expect.objectContaining({ type: "sync_game" }));
  expect(currentApp.connected).toBe(true);
  act(() => window.dispatchEvent(new Event("online")));
  expect(MockWebSocket.instances).toHaveLength(1);

  act(() => first.serverClose());
  expect(currentApp.connected).toBe(false);
  act(() => window.dispatchEvent(new Event("online")));
  await act(async () => { await Promise.resolve(); await Promise.resolve(); });
  expect(MockWebSocket.instances).toHaveLength(2);

  const reconnected = MockWebSocket.instances[1];
  act(() => {
    reconnected.open();
    reconnected.message({ type: "hello", active_game_id: "game-1" });
    reconnected.message({ type: "game_state", game_id: "game-1", state: { seq: 8, hand: ["AS"] } });
  });
  expect(reconnected.sent).not.toContainEqual(expect.objectContaining({ type: "sync_game" }));
  expect(handler).toHaveBeenCalledWith(expect.objectContaining({
    type: "game_state",
    game_id: "game-1",
    state: expect.objectContaining({ seq: 8, hand: ["AS"] }),
  }));
});

test("keeps one event subscription across rerenders and removes it on unmount", async () => {
  const firstHandler = jest.fn();
  const nextHandler = jest.fn();
  await renderApp(<EventListener handler={firstHandler} />);
  const ws = MockWebSocket.instances[0];
  act(() => { ws.open(); ws.message({ type: "hello", active_game_id: null }); });

  await renderApp(<EventListener handler={nextHandler} />);
  act(() => ws.message({ type: "custom_event" }));
  expect(firstHandler).not.toHaveBeenCalledWith({ type: "custom_event" });
  expect(nextHandler).toHaveBeenCalledTimes(1);

  await renderApp();
  act(() => ws.message({ type: "after_unmount" }));
  expect(nextHandler).toHaveBeenCalledTimes(1);
});

test("a medals message from the server updates the lifetime total; a malformed one is ignored", async () => {
  global.__dehlaApi = { get: jest.fn().mockResolvedValue({ data: { username: "player", medals: 10 } }) };
  await waitForSocket();
  const ws = MockWebSocket.instances[0];
  act(() => { ws.open(); ws.message({ type: "hello", active_game_id: null }); });
  expect(currentApp.me.medals).toBe(10);
  act(() => ws.message({ type: "medals", medals: 21, delta: 11, game_id: "g", round: 1 }));
  expect(currentApp.me.medals).toBe(21);
  act(() => ws.message({ type: "medals", medals: "lots" }));
  expect(currentApp.me.medals).toBe(21);
});
test("clears the active socket when the user logs out", async () => {
  await waitForSocket();
  const ws = MockWebSocket.instances[0];
  act(() => { ws.open(); ws.message({ type: "hello", active_game_id: null }); });

  global.__dehlaAuth = { isSignedIn: false, getToken };
  await renderApp();

  expect(ws.closeCalls).toBe(1);
  expect(currentApp.send({ type: "ping" })).toBe(false);
});

test("retries a temporarily suspended account only after its expiry", async () => {
  jest.useFakeTimers();
  await waitForSocket();
  const ws = MockWebSocket.instances[0];
  act(() => { ws.open(); ws.message({ type: "hello", active_game_id: null }); });
  const expiresAt = new Date(Date.now() + 5000).toISOString();

  act(() => ws.message({ type: "account_restricted", message: "Temporary suspension", expires_at: expiresAt }));
  expect(ws.closeCalls).toBe(1);
  expect(currentApp.connected).toBe(false);
  expect(MockWebSocket.instances).toHaveLength(1);

  await act(async () => {
    jest.advanceTimersByTime(5249);
    await Promise.resolve();
    await Promise.resolve();
  });
  expect(MockWebSocket.instances).toHaveLength(1);

  await act(async () => {
    jest.advanceTimersByTime(1);
    await Promise.resolve();
    await Promise.resolve();
  });
  expect(MockWebSocket.instances).toHaveLength(2);
});

test("does not retry after a permanent account restriction", async () => {
  await waitForSocket();
  const ws = MockWebSocket.instances[0];
  act(() => { ws.open(); ws.message({ type: "hello", active_game_id: null }); });

  act(() => ws.message({ type: "account_restricted", message: "Permanent ban", expires_at: null }));
  act(() => window.dispatchEvent(new Event("online")));
  expect(ws.closeCalls).toBe(1);
  expect(MockWebSocket.instances).toHaveLength(1);
});

test("a session_replaced message signs this browser out and never reconnects", async () => {
  jest.useFakeTimers();
  const signOut = jest.fn().mockResolvedValue(undefined);
  global.__dehlaAuth = { isSignedIn: true, getToken, signOut };
  await waitForSocket();
  const ws = MockWebSocket.instances[0];
  act(() => { ws.open(); ws.message({ type: "hello", active_game_id: "game-1" }); });

  await act(async () => {
    ws.message({ type: "session_replaced", message: "Your account was logged in on another device." });
    await Promise.resolve();
    await Promise.resolve();
  });
  expect(currentApp.connected).toBe(false);
  expect(signOut).toHaveBeenCalledWith({ redirectUrl: "/sign-in" });
  expect(window.sessionStorage.getItem("dehla.authNotice")).toBe("Your account was logged in on another device.");

  await act(async () => {
    window.dispatchEvent(new Event("online"));
    jest.advanceTimersByTime(30000);
    await Promise.resolve();
  });
  expect(MockWebSocket.instances).toHaveLength(1);
  expect(currentApp.send({ type: "ping" })).toBe(false);
  window.sessionStorage.clear();
});

test("a 4409 close from the server stops reconnecting and signs out; other closes still reconnect", async () => {
  jest.useFakeTimers();
  const signOut = jest.fn().mockResolvedValue(undefined);
  global.__dehlaAuth = { isSignedIn: true, getToken, signOut };
  await waitForSocket();
  const first = MockWebSocket.instances[0];
  act(() => { first.open(); first.message({ type: "hello", active_game_id: null }); });

  // An ordinary drop reconnects as before.
  await act(async () => {
    first.readyState = MockWebSocket.CLOSED;
    first.onclose?.({ code: 1006 });
    jest.advanceTimersByTime(1000);
    await Promise.resolve();
    await Promise.resolve();
  });
  expect(MockWebSocket.instances).toHaveLength(2);
  expect(signOut).not.toHaveBeenCalled();

  const second = MockWebSocket.instances[1];
  act(() => { second.open(); second.message({ type: "hello", active_game_id: null }); });
  await act(async () => {
    second.readyState = MockWebSocket.CLOSED;
    second.onclose?.({ code: 4409 });
    jest.advanceTimersByTime(30000);
    await Promise.resolve();
    await Promise.resolve();
  });
  expect(MockWebSocket.instances).toHaveLength(2);
  expect(signOut).toHaveBeenCalledTimes(1);
  window.sessionStorage.clear();
});

test("closes the socket and removes reconnect listeners when the provider unmounts", async () => {
  await waitForSocket();
  const ws = MockWebSocket.instances[0];
  act(() => { ws.open(); ws.message({ type: "hello", active_game_id: null }); });
  const tokenCalls = getToken.mock.calls.length;

  act(() => root.unmount());
  root = null;
  expect(ws.closeCalls).toBe(1);
  expect(currentApp.send({ type: "ping" })).toBe(false);

  act(() => window.dispatchEvent(new Event("online")));
  expect(getToken).toHaveBeenCalledTimes(tokenCalls);
  expect(MockWebSocket.instances).toHaveLength(1);
});

// ---------------------------------------------------------------- reconnection strategy (v1.2.1)

const flushPromises = async () => { await act(async () => { await Promise.resolve(); await Promise.resolve(); }); };

// Deterministic randomness: Math.random returns these values in turn (then 0.5).
function randomSequence(values) {
  const queue = [...values];
  return jest.spyOn(Math, "random").mockImplementation(() => (queue.length ? queue.shift() : 0.5));
}

// The latest socket is refused (closed with ``code``); exactly one new attempt follows after exactly ``ms``.
async function expectNextAttemptAfter(ms, code) {
  const count = MockWebSocket.instances.length;
  const tokens = getToken.mock.calls.length;
  act(() => MockWebSocket.instances[count - 1].serverClose(code));
  await act(async () => { jest.advanceTimersByTime(ms - 1); });
  await flushPromises();
  expect(MockWebSocket.instances).toHaveLength(count);  // not a moment early
  await act(async () => { jest.advanceTimersByTime(1); });
  await flushPromises();
  expect(MockWebSocket.instances).toHaveLength(count + 1);  // exactly one new attempt
  expect(getToken.mock.calls.length).toBe(tokens + 1);  // one sign-in token per attempt
}

async function expectNoAttemptFor(ms) {
  const count = MockWebSocket.instances.length;
  await act(async () => { jest.advanceTimersByTime(ms); });
  await flushPromises();
  expect(MockWebSocket.instances).toHaveLength(count);
}

afterEach(() => { jest.restoreAllMocks(); });

test("the delay doubles from 0.5 s, is spread by +/-25 % and never exceeds 10 s", () => {
  const bases = [500, 1000, 2000, 4000, 8000, 8000, 8000];
  bases.forEach((base, attempt) => {
    expect(reconnectDelay(attempt, 0.5)).toBe(base);
    expect(reconnectDelay(attempt, 0)).toBe(base * 0.75);
    expect(reconnectDelay(attempt, 0.999999)).toBe(Math.round(base * 1.25 - base * 0.5 * 0.000001));
  });
  for (let attempt = 0; attempt < 60; attempt += 1) {
    for (const r of [0, 0.1, 0.5, 0.9, 0.999999]) {
      const delay = reconnectDelay(attempt, r);
      expect(delay).toBeGreaterThanOrEqual(375);
      expect(delay).toBeLessThanOrEqual(RECONNECT_MAX_DELAY_MS);
    }
  }
  // At the cap the spread is kept (6-10 s), so browsers in a long outage do not retry in step.
  expect(reconnectDelay(30, 0)).toBe(6000);
  expect(reconnectDelay(30, 0.999999)).toBe(10000);
});

test("after a backend restart each attempt waits its randomized backoff, one attempt at a time", async () => {
  jest.useFakeTimers();
  randomSequence([0, 0.999999, 0.5, 0.25, 0.75, 0, 0.999999]);
  await waitForSocket();
  // 500 x 0.75, 1000 x 1.25, 2000, 4000 x 0.875, 8000 x 1.125, 8000 x 0.75, capped 10 000
  for (const ms of [375, 1250, 2000, 3500, 9000, 6000, 10000]) await expectNextAttemptAfter(ms);
});

// Authenticates the latest socket (hello), optionally with an active match.
function authenticateLatest(activeGameId = null) {
  const ws = MockWebSocket.instances[MockWebSocket.instances.length - 1];
  act(() => { ws.open(); ws.message({ type: "hello", active_game_id: activeGameId }); });
  return ws;
}

async function stayConnected(ms) {
  await act(async () => { jest.advanceTimersByTime(ms); });
}

test("the backoff starts again only after 10 s of stable authenticated connection, and with a match its state", async () => {
  jest.useFakeTimers();
  randomSequence([]);  // 0.5 throughout: the delays are exactly 500, 1000, 2000, 4000 ...
  await waitForSocket();
  await expectNextAttemptAfter(500);
  await expectNextAttemptAfter(1000);

  // Lobby: hello alone does not reset; 10 s connected without a break does.
  authenticateLatest(null);
  expect(currentApp.connected).toBe(true);
  await stayConnected(STABLE_CONNECTION_MS - 1);
  await expectNextAttemptAfter(2000);
  authenticateLatest(null);
  await stayConnected(STABLE_CONNECTION_MS);
  await expectNextAttemptAfter(500);
  await expectNextAttemptAfter(1000);

  // Active match: its state arrived at once, but the connection was short: no reset.
  let ws = authenticateLatest("g1");
  act(() => ws.message({ type: "game_state", game_id: "g1", state: { seq: 3 } }));
  await stayConnected(STABLE_CONNECTION_MS - 1);
  await expectNextAttemptAfter(2000);

  // Active match: 10 s connected, but its state never arrived (a state for another match does not count).
  ws = authenticateLatest("g1");
  act(() => ws.message({ type: "game_state", game_id: "other", state: { seq: 1 } }));
  await stayConnected(STABLE_CONNECTION_MS * 3);
  await expectNextAttemptAfter(4000);

  // Active match: state arrived and 10 s connected (either order): reset.
  ws = authenticateLatest("g1");
  act(() => ws.message({ type: "game_state", game_id: "g1", state: { seq: 4 } }));
  await stayConnected(STABLE_CONNECTION_MS);
  await expectNextAttemptAfter(500);
  ws = authenticateLatest("g1");
  await stayConnected(STABLE_CONNECTION_MS);
  await expectNextAttemptAfter(1000);  // stable but not yet synchronized
  ws = authenticateLatest("g1");
  await stayConnected(STABLE_CONNECTION_MS + 5000);
  act(() => ws.message({ type: "game_state", game_id: "g1", state: { seq: 5 } }));
  await expectNextAttemptAfter(500);
});

test("repeated short-lived authenticated lobby connections keep the backoff growing", async () => {
  jest.useFakeTimers();
  randomSequence(Array.from({ length: 400 }, () => 0));  // the shortest possible spread every time
  await waitForSocket();
  const started = Date.now();
  const attemptsBefore = MockWebSocket.instances.length;
  const delays = [375, 750, 1500, 3000, 6000, 6000, 6000, 6000];
  for (const ms of delays) {
    authenticateLatest(null);  // the server accepted the sign-in ...
    await stayConnected(STABLE_CONNECTION_MS - 1);  // ... and closed the connection just before it was stable
    await expectNextAttemptAfter(ms);
  }
  expect(MockWebSocket.instances.length - attemptsBefore).toBe(delays.length);
  // Each cycle is almost 10 s connected plus a growing delay: never a tight loop.
  expect((Date.now() - started) / delays.length).toBeGreaterThan(STABLE_CONNECTION_MS);

  // Time is never carried over: 9 s on one connection plus 1 s on the next is not 10 s connected.
  authenticateLatest(null);
  await stayConnected(STABLE_CONNECTION_MS - 1000);
  await expectNextAttemptAfter(6000);
  authenticateLatest(null);
  await stayConnected(1000);
  await expectNextAttemptAfter(6000);  // still at the cap: the earlier connection's timer was cancelled on close
});

test("repeated 1013 closes right after authentication back off to the cap, in the lobby and in a match", async () => {
  jest.useFakeTimers();
  randomSequence(Array.from({ length: 400 }, () => 0));
  await waitForSocket();
  const started = Date.now();
  let attempts = 0;
  const series = [
    [null, [375, 750, 1500, 3000, 6000, 6000, 6000]],
    // After the stable connection's own drop (375 below), the next series continues from the second step.
    ["g1", [750, 1500, 3000, 6000, 6000, 6000]],
  ];
  for (const [activeGameId, steps] of series) {
    for (const ms of steps) {
      const ws = authenticateLatest(activeGameId);
      if (activeGameId) act(() => ws.message({ type: "game_state", game_id: activeGameId, state: { seq: 1 } }));
      await stayConnected(50);  // an overloaded server closes the new connection at once
      await expectNextAttemptAfter(ms, 1013);
      attempts += 1;
    }
    // A stable connection (here: 10 s in the lobby) starts the next series from the shortest delay again.
    authenticateLatest(null);
    await stayConnected(STABLE_CONNECTION_MS);
    await expectNextAttemptAfter(375, 1013);
    attempts += 1;
  }
  // expectNextAttemptAfter checked every delay exactly (no attempt a moment early): once at the cap, at most one
  // attempt per 6 s even with the shortest spread, i.e. 10 per minute, never a tight loop.
  expect(attempts).toBe(15);  // 7 + 6 overloaded attempts and two stable connections
  expect(Date.now() - started).toBeGreaterThan(375 + 750 + 1500 + 3000 + 6000 * 3 + 375 + 750 + 1500 + 3000 + 6000 * 3);
});

test("simultaneous reconnect signals give one attempt, and the new connection must earn its own stability", async () => {
  jest.useFakeTimers();
  randomSequence([]);
  await waitForSocket();
  authenticateLatest(null);
  await stayConnected(STABLE_CONNECTION_MS);  // stable: the backoff is at its start
  // The backend restarts: the close, a duplicate close and the browser's "online" event arrive together.
  const first = MockWebSocket.instances[0];
  act(() => {
    first.serverClose(1012);
    first.serverClose(1006);
    window.dispatchEvent(new Event("online"));
    window.dispatchEvent(new Event("online"));
  });
  await flushPromises();
  await stayConnected(60000);
  await flushPromises();
  expect(MockWebSocket.instances).toHaveLength(2);  // one attempt, the retry timer cleared rather than doubled
  expect(getToken).toHaveBeenCalledTimes(2);
  // The new connection authenticates; it does not inherit the earlier connection's stability.
  authenticateLatest(null);
  await stayConnected(STABLE_CONNECTION_MS - 1);
  await expectNextAttemptAfter(500);  // retry 0 came from "online"; this drop counts as the first step
  authenticateLatest(null);
  await stayConnected(STABLE_CONNECTION_MS - 1);
  await expectNextAttemptAfter(1000);  // and the next one grows
});

test("a prolonged outage keeps one attempt at a time, at most every 10 s, and recovers at once", async () => {
  jest.useFakeTimers();
  randomSequence(Array.from({ length: 200 }, (_, i) => (i * 0.37) % 1));
  await waitForSocket();
  const opened = [];
  const started = Date.now();
  // Ten minutes of refused attempts.
  while (Date.now() - started < 10 * 60 * 1000) {
    const count = MockWebSocket.instances.length;
    act(() => MockWebSocket.instances[count - 1].serverClose(1006));
    let waited = 0;
    while (MockWebSocket.instances.length === count) {
      await act(async () => { jest.advanceTimersByTime(250); });
      await flushPromises();
      waited += 250;
      expect(waited).toBeLessThanOrEqual(RECONNECT_MAX_DELAY_MS + 250);
    }
    expect(MockWebSocket.instances).toHaveLength(count + 1);
    opened.push(waited);
    // Never two sockets connecting at once.
    const live = MockWebSocket.instances.filter((w) => w.readyState !== MockWebSocket.CLOSED);
    expect(live).toHaveLength(1);
  }
  expect(opened.length).toBeLessThan(10 * 60 / 6 + 6);  // about one attempt per 6-10 s once at the cap
  expect(Math.max(...opened.slice(5))).toBeGreaterThan(Math.min(...opened.slice(5)));  // spread kept at the cap
  // The backend is back: the waiting attempt connects, and the state is synchronized.
  const ws = MockWebSocket.instances[MockWebSocket.instances.length - 1];
  act(() => { ws.open(); ws.message({ type: "hello", active_game_id: null }); });
  expect(currentApp.connected).toBe(true);
  expect(ws.sent).toContainEqual({ type: "auth", token: "session-token" });
});

test("terminal authorization failures stop retrying; one refused token is retried once", async () => {
  jest.useFakeTimers();
  randomSequence([]);
  await waitForSocket();
  // 4401 once: a fresh token is tried.
  await expectNextAttemptAfter(500, 4401);
  // 4401 again: final.
  act(() => MockWebSocket.instances[1].serverClose(4401));
  await expectNoAttemptFor(120000);
  act(() => window.dispatchEvent(new Event("online")));
  await flushPromises();
  expect(MockWebSocket.instances).toHaveLength(2);
});

test("a connection refused for a missing profile (4428) is never retried", async () => {
  jest.useFakeTimers();
  await waitForSocket();
  act(() => MockWebSocket.instances[0].serverClose(4428));
  await expectNoAttemptFor(120000);
  expect(MockWebSocket.instances).toHaveLength(1);
});

test("a successful connection clears an earlier refusal", async () => {
  jest.useFakeTimers();
  randomSequence([]);
  await waitForSocket();
  await expectNextAttemptAfter(500, 4401);
  const ws = MockWebSocket.instances[1];
  act(() => { ws.open(); ws.message({ type: "hello", active_game_id: null }); });
  // A later refusal is again retried once (hello cleared the refusal count). The delay keeps growing, because
  // this connection was not stable for STABLE_CONNECTION_MS.
  await expectNextAttemptAfter(1000, 4401);
  await expectNextAttemptAfter(2000, 1006);  // retried: one refusal is not final
});

test("a pending retry is cancelled on logout and on unmount", async () => {
  jest.useFakeTimers();
  await waitForSocket();
  act(() => MockWebSocket.instances[0].serverClose(1006));  // a retry is now waiting
  global.__dehlaAuth = { isSignedIn: false, getToken };
  await renderApp();
  await expectNoAttemptFor(60000);
  expect(MockWebSocket.instances).toHaveLength(1);

  global.__dehlaAuth = { isSignedIn: true, getToken };
  await renderApp();
  const count = MockWebSocket.instances.length;
  act(() => MockWebSocket.instances[count - 1].serverClose(1006));
  act(() => root.unmount());
  root = null;
  await expectNoAttemptFor(60000);
  expect(MockWebSocket.instances).toHaveLength(count);
});

test("simultaneous drop signals never start a second attempt or timer", async () => {
  jest.useFakeTimers();
  randomSequence([]);
  await waitForSocket();
  act(() => {
    MockWebSocket.instances[0].serverClose(1006);
    window.dispatchEvent(new Event("online"));
    window.dispatchEvent(new Event("online"));
  });
  await flushPromises();
  await act(async () => { jest.advanceTimersByTime(60000); });
  await flushPromises();
  // The "online" event started one attempt at once; the pending timer was cleared, not doubled.
  expect(MockWebSocket.instances).toHaveLength(2);
  expect(getToken).toHaveBeenCalledTimes(2);
});

test("after a reconnect the stored coins and medals are read again; the first connection does not re-read", async () => {
  await renderApp();
  const api = global.__dehlaApi;
  const first = MockWebSocket.instances[0];
  act(() => {
    first.open();
    first.message({ type: "hello", active_game_id: null });
  });
  await act(async () => { await Promise.resolve(); });
  expect(api.get).toHaveBeenCalledTimes(1); // only the sign-in read

  // The server closed a connection that could not keep up (1013): a coin update may have been lost.
  api.get.mockResolvedValue({ data: { username: "player", coins: 750, medals: 12 } });
  act(() => first.serverClose());
  act(() => window.dispatchEvent(new Event("online")));
  await act(async () => { await Promise.resolve(); await Promise.resolve(); });
  const reconnected = MockWebSocket.instances[1];
  await act(async () => {
    reconnected.open();
    reconnected.message({ type: "hello", active_game_id: null });
    await Promise.resolve();
    await Promise.resolve();
  });
  expect(api.get).toHaveBeenCalledTimes(2);
  expect(api.get).toHaveBeenLastCalledWith("/me");
  expect(currentApp.me).toEqual(expect.objectContaining({ coins: 750, medals: 12 }));
  expect(MockWebSocket.instances).toHaveLength(2); // re-reading the profile never reconnects the socket
});
