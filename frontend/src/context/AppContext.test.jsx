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

test("the backoff starts again only after authentication and state synchronization", async () => {
  jest.useFakeTimers();
  randomSequence([]);  // 0.5 throughout: the delays are exactly 500, 1000, 2000, 4000 ...
  await waitForSocket();
  await expectNextAttemptAfter(500);
  await expectNextAttemptAfter(1000);
  await expectNextAttemptAfter(2000);

  // Authenticated, but the active match's state has not arrived yet: the backoff continues.
  let ws = MockWebSocket.instances[MockWebSocket.instances.length - 1];
  act(() => { ws.open(); ws.message({ type: "hello", active_game_id: "g1" }); });
  expect(currentApp.connected).toBe(true);
  await expectNextAttemptAfter(4000);

  // Authenticated and synchronized (the match state arrived): the next drop starts from 0.5 s.
  ws = MockWebSocket.instances[MockWebSocket.instances.length - 1];
  act(() => {
    ws.open();
    ws.message({ type: "hello", active_game_id: "g1" });
    ws.message({ type: "game_state", game_id: "g1", state: { seq: 3 } });
  });
  await expectNextAttemptAfter(500);
  await expectNextAttemptAfter(1000);

  // A state for another match does not count; staying connected long enough does.
  ws = MockWebSocket.instances[MockWebSocket.instances.length - 1];
  act(() => {
    ws.open();
    ws.message({ type: "hello", active_game_id: "g1" });
    ws.message({ type: "game_state", game_id: "other", state: { seq: 1 } });
  });
  await act(async () => { jest.advanceTimersByTime(STABLE_CONNECTION_MS); });
  await expectNextAttemptAfter(500);

  // Without an active match, hello is the whole synchronization.
  await expectNextAttemptAfter(1000);
  ws = MockWebSocket.instances[MockWebSocket.instances.length - 1];
  act(() => { ws.open(); ws.message({ type: "hello", active_game_id: null }); });
  await expectNextAttemptAfter(500);
});

test("when the active match never synchronizes, the 10 s fallback cannot cause rapid reconnections", async () => {
  jest.useFakeTimers();
  randomSequence(Array.from({ length: 400 }, () => 0));  // the shortest possible spread every time
  await waitForSocket();
  const openAndAuthenticate = () => {
    const ws = MockWebSocket.instances[MockWebSocket.instances.length - 1];
    // Authenticated with an active match, but its state never arrives (synchronization fails).
    act(() => { ws.open(); ws.message({ type: "hello", active_game_id: "g1" }); });
  };

  // Dropped before 10 s connected: the backoff keeps growing, it is never reset.
  for (const ms of [375, 750, 1500, 3000, 6000, 6000]) {
    openAndAuthenticate();
    await act(async () => { jest.advanceTimersByTime(STABLE_CONNECTION_MS - 1); });
    await expectNextAttemptAfter(ms);
  }

  // Worst case: each connection survives exactly 10 s, so the backoff resets every time. Even then each cycle
  // is at least 10 s connected plus the shortest delay: never more than one attempt per 10.375 s.
  const started = Date.now();
  const attemptsBefore = MockWebSocket.instances.length;
  for (let cycle = 0; cycle < 30; cycle += 1) {
    openAndAuthenticate();
    await act(async () => { jest.advanceTimersByTime(STABLE_CONNECTION_MS); });
    await expectNextAttemptAfter(375);
  }
  const attempts = MockWebSocket.instances.length - attemptsBefore;
  const minutes = (Date.now() - started) / 60000;
  expect(attempts).toBe(30);
  expect((Date.now() - started) / attempts).toBeGreaterThanOrEqual(STABLE_CONNECTION_MS + 375);
  expect(attempts / minutes).toBeLessThanOrEqual(6);

  // A connection's timer never outlives it: 9 s on one connection plus 1 s on the next is not 10 s connected.
  openAndAuthenticate();
  await act(async () => { jest.advanceTimersByTime(STABLE_CONNECTION_MS - 1000); });
  await expectNextAttemptAfter(750);  // second step after the last reset: no reset here
  openAndAuthenticate();
  await act(async () => { jest.advanceTimersByTime(1000); });  // 10 s after the previous hello, 1 s after this
  await expectNextAttemptAfter(1500);  // still growing: the earlier connection's timer was cancelled on close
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
  await expectNextAttemptAfter(500, 4401);  // a later refusal is again retried once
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
