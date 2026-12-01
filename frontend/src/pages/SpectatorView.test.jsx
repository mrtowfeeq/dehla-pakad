import React, { act } from "react";
import { createRoot } from "react-dom/client";
import SpectatorView from "./SpectatorView";

jest.mock("react-router-dom", () => {
  const ReactModule = jest.requireActual("react");
  return {
    Link: ({ to, children, ...props }) => ReactModule.createElement("a", { href: to, ...props }, children),
    useParams: () => global.__spectatorRoute,
  };
});
jest.mock("@/context/AppContext", () => ({
  useApp: () => global.__spectatorContext,
  useSocketEvent: (handler) => { global.__spectatorEventHandler = handler; },
}));
jest.mock("@/lib/api", () => ({
  errMsg: (error) => error?.message || "Request failed", TEAM_NAME: ["Team A", "Team B"], SUIT_NAME: {},
  cardRank: (card) => card.slice(0, -1),
}));
jest.mock("@/lib/sound", () => {
  const listeners = new Set();
  const sound = {
    prefs: { muted: true }, unlocked: true, unlock: jest.fn(), play: jest.fn(), chime: jest.fn(), stopAll: jest.fn(),
    subscribe: (listener) => { listeners.add(listener); return () => listeners.delete(listener); },
    update: (patch) => { sound.prefs = { ...sound.prefs, ...patch }; listeners.forEach((listener) => listener(sound.prefs)); },
  };
  return { sound };
});
jest.mock("@/components/PlayerAvatar", () => ({ PlayerAvatar: ({ user }) => <span>{user.username}</span> }));
jest.mock("@/components/game/TurnTimer", () => ({ TurnTimer: () => null }));
jest.mock("@/components/game/TableLayout", () => ({
  Hud: ({ st, right }) => <><div data-testid="spectator-seq">{st.seq}</div>{right}</>,
  TrickSlots: ({ cards, currentTrick, winner }) => (
    <div data-testid="spectator-trick" data-shown={cards.map(([seat, card]) => `${seat}:${card}`).join(",")}
      data-winner={winner ?? ""}>{currentTrick.map(([, card]) => card).join(",")}</div>
  ),
}));
jest.mock("@/components/voice/VoicePanel", () => ({ VoicePanel: () => null }));
jest.mock("@/components/game/Overlays", () => ({ MatchOver: () => <div data-testid="spectator-results" /> }));
jest.mock("sonner", () => ({ toast: { error: jest.fn() } }));

global.IS_REACT_ACT_ENVIRONMENT = true;

function safeSnapshot(seq, trick = [[0, "AS"]]) {
  return {
    type: "spectator_state",
    game_id: "public-game-1",
    status: "active",
    is_public: true,
    spectator_count: 2,
    server_time: new Date().toISOString(),
    players: [0, 1, 2, 3].map((seat) => ({ seat, team: seat % 2, username: `player${seat}`, online: true })),
    state: {
      seq,
      phase: "playing",
      round_no: 1,
      target: 7,
      scores: [1, 0],
      tricks_won: [2, 1],
      tricks_played: 3,
      trick,
      current_suit: trick[0]?.[1]?.slice(-1) || null,
      last_trick: null,
      tricks: [],
      trump: "H",
      turn: 2,
      dealer: 0,
      tens: [[], []],
      koth: null,
      gs_declared: null,
      rounds: [],
      winner_team: null,
    },
  };
}

let root;
let container;

beforeEach(() => {
  global.__spectatorRoute = { gameId: "public-game-1" };
  global.__spectatorEventHandler = null;
  container = document.createElement("div");
  document.body.appendChild(container);
  root = createRoot(container);
});

afterEach(() => {
  if (root) act(() => root.unmount());
  container.remove();
  delete global.__spectatorRoute;
  delete global.__spectatorContext;
  delete global.__spectatorEventHandler;
});

test("a newer safe WebSocket update wins over an older REST snapshot and spectators remain read only", async () => {
  let resolveRest;
  const api = { post: jest.fn(() => new Promise((resolve) => { resolveRest = resolve; })) };
  const send = jest.fn(() => true);
  global.__spectatorContext = { api, send, connected: true };

  await act(async () => {
    root.render(<SpectatorView />);
    await Promise.resolve();
  });
  expect(send).toHaveBeenCalledWith({ type: "spectator_join", game_id: "public-game-1", invite: undefined });

  await act(async () => {
    global.__spectatorEventHandler(safeSnapshot(2, [[0, "AS"], [1, "KH"]]));
  });
  expect(container.querySelector('[data-testid="spectator-seq"]').textContent).toBe("2");
  expect(container.querySelector('[data-testid="spectator-trick"]').textContent).toBe("AS,KH");
  expect(container.querySelector('[data-testid="trick-card-AS"]')).toBeNull();

  await act(async () => {
    resolveRest({ data: safeSnapshot(1, [[0, "QS"]]) });
    await Promise.resolve();
  });
  expect(container.querySelector('[data-testid="spectator-seq"]').textContent).toBe("2");
  expect(container.querySelector('[data-testid="spectator-trick"]').textContent).toBe("AS,KH");
  expect(container.textContent).toContain("Watching · Read only");

  act(() => root.unmount());
  root = null;
  expect(send).toHaveBeenLastCalledWith({ type: "spectator_leave", game_id: "public-game-1" });
});

test("denied spectator access displays a safe unavailable state", async () => {
  global.__spectatorContext = {
    api: { post: jest.fn().mockRejectedValue(new Error("Match unavailable or spectator access denied")) },
    send: jest.fn(() => true),
    connected: false,
  };

  await act(async () => {
    root.render(<SpectatorView />);
    await Promise.resolve();
    await Promise.resolve();
  });

  expect(container.querySelector('[data-testid="spectator-access-error"]')).not.toBeNull();
  expect(container.textContent).toContain("This match cannot be watched");
});

test("admin spectator view uses its protected state route and clearly remains read only", async () => {
  const api = { post: jest.fn().mockResolvedValue({ data: safeSnapshot(4) }) };
  const send = jest.fn(() => true);
  global.__spectatorContext = { api, send, connected: true };

  await act(async () => {
    root.render(<SpectatorView adminSpectator />);
    await Promise.resolve();
    await Promise.resolve();
  });

  expect(api.post).toHaveBeenCalledWith("/admin/games/public-game-1/spectator-state", {});
  expect(send).toHaveBeenCalledWith({ type: "admin_spectator_join", game_id: "public-game-1" });
  expect(container.textContent).toContain("ADMIN SPECTATING");
  expect(container.textContent).toContain("Watching · Read only");
  expect(container.querySelector('[data-testid="spectator-return-list"]').getAttribute("href")).toBe("/admin/lobbies");
});

// Regression (v1.0.3): the update that completes a trick has an empty current trick and carries the four
// cards only in last_trick, so the spectator table never showed the fourth card.
function trickState(seq, { trick = [], tricksPlayed = 0, lastTrick = null, tricks = [] } = {}) {
  const snapshot = safeSnapshot(seq, trick);
  return { ...snapshot, state: { ...snapshot.state, trick, tricks_played: tricksPlayed, last_trick: lastTrick, tricks } };
}

const shown = () => container.querySelector('[data-testid="spectator-trick"]').getAttribute("data-shown");
const shownWinner = () => container.querySelector('[data-testid="spectator-trick"]').getAttribute("data-winner");

async function watchLive() {
  global.__spectatorContext = { api: { post: jest.fn(() => new Promise(() => {})) }, send: jest.fn(() => true), connected: true };
  await act(async () => {
    root.render(<SpectatorView />);
    await Promise.resolve();
  });
}

describe("completed tricks on the spectator table", () => {
  beforeEach(() => jest.useFakeTimers());
  afterEach(() => jest.useRealTimers());

  test("every trick shows all four cards, including the fourth, for 1.5s before clearing", async () => {
    await watchLive();
    let seq = 1;
    const history = [];
    await act(async () => { global.__spectatorEventHandler(trickState(seq++)); });
    for (let number = 1; number <= 3; number += 1) {
      const cards = [[0, `${number + 1}S`], [1, `${number + 5}S`], [2, ["10H", "JH", "QH"][number - 1]], [3, `A${["S", "D", "C"][number - 1]}`]];
      for (let played = 1; played <= 3; played += 1) {
        await act(async () => {
          global.__spectatorEventHandler(trickState(seq++, { trick: cards.slice(0, played), tricksPlayed: number - 1, lastTrick: history.at(-1) || null, tricks: [...history] }));
        });
        expect(shown()).toBe(cards.slice(0, played).map(([s, c]) => `${s}:${c}`).join(","));
      }
      const done = { cards, winner: 3 };
      history.push(done);
      // The fourth card arrives in the update that completes the trick: current trick empty, cards in last_trick.
      await act(async () => {
        global.__spectatorEventHandler(trickState(seq++, { trick: [], tricksPlayed: number, lastTrick: done, tricks: [...history] }));
      });
      expect(shown()).toBe(cards.map(([s, c]) => `${s}:${c}`).join(","));
      expect(shown()).toContain(`3:${cards[3][1]}`);
      expect(shownWinner()).toBe("3");
      await act(async () => { jest.advanceTimersByTime(1499); });
      expect(shown()).toBe(cards.map(([s, c]) => `${s}:${c}`).join(","));
      await act(async () => { jest.advanceTimersByTime(1); });
      expect(shown()).toBe("");
      expect(shownWinner()).toBe("");
    }
  });

  test("the next trick's first card replaces the finished trick at once, as on the player table", async () => {
    await watchLive();
    const done = { cards: [[0, "2S"], [1, "3S"], [2, "4S"], [3, "5S"]], winner: 3 };
    await act(async () => { global.__spectatorEventHandler(trickState(1, { trick: done.cards.slice(0, 3) })); });
    await act(async () => { global.__spectatorEventHandler(trickState(2, { tricksPlayed: 1, lastTrick: done, tricks: [done] })); });
    expect(shown()).toBe("0:2S,1:3S,2:4S,3:5S");
    await act(async () => { global.__spectatorEventHandler(trickState(3, { trick: [[3, "KH"]], tricksPlayed: 1, lastTrick: done, tricks: [done] })); });
    expect(shown()).toBe("3:KH");
    expect(shownWinner()).toBe("");
  });

  test("joining or reconnecting mid-match shows the current table state without replaying an old trick", async () => {
    const done = { cards: [[0, "2S"], [1, "3S"], [2, "4S"], [3, "5S"]], winner: 3 };
    const api = { post: jest.fn().mockResolvedValue({ data: trickState(7, { trick: [[3, "KH"], [0, "QH"]], tricksPlayed: 1, lastTrick: done, tricks: [done] }) }) };
    global.__spectatorContext = { api, send: jest.fn(() => true), connected: true };
    await act(async () => {
      root.render(<SpectatorView />);
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(shown()).toBe("3:KH,0:QH");
    expect(container.querySelector('[data-testid="spectator-history-trick-1"]')).toBeNull(); // info panel closed
    act(() => root.unmount());

    root = createRoot(container);
    const between = { data: trickState(8, { trick: [], tricksPlayed: 1, lastTrick: done, tricks: [done] }) };
    global.__spectatorContext = { api: { post: jest.fn().mockResolvedValue(between) }, send: jest.fn(() => true), connected: true };
    await act(async () => {
      root.render(<SpectatorView />);
      await Promise.resolve();
      await Promise.resolve();
    });
    // Between tricks the table is empty, exactly as for a player who reloads; the trick is in the history.
    expect(shown()).toBe("");
  });
});

describe("spectator sounds", () => {
  const { sound } = jest.requireMock("@/lib/sound");
  const keys = () => sound.play.mock.calls.map(([key]) => key);

  beforeEach(() => {
    jest.useFakeTimers();
    [sound.play, sound.chime, sound.stopAll, sound.unlock].forEach((mock) => mock.mockClear());
  });
  afterEach(() => {
    jest.useRealTimers();
    sound.unlocked = true;
    sound.unlock.mockReset();
    sound.prefs = { muted: true };
  });

  test.each([false, true])("live cards are heard once, and stop when leaving (admin: %s)", async (admin) => {
    const api = { post: jest.fn().mockResolvedValue({ data: safeSnapshot(4, [[0, "AS"]]) }) };
    global.__spectatorContext = { api, send: jest.fn(() => true), connected: true };
    await act(async () => {
      root.render(<SpectatorView adminSpectator={admin} />);
      await Promise.resolve();
      await Promise.resolve();
    });
    await act(async () => { global.__spectatorEventHandler(safeSnapshot(4, [[0, "AS"]])); });
    expect(keys()).toEqual([]); // joining is silent

    const next = safeSnapshot(6, [[0, "AS"], [1, "KS"]]);
    await act(async () => { global.__spectatorEventHandler(next); });
    await act(async () => { global.__spectatorEventHandler({ ...next, spectator_count: 3 }); });
    expect(keys()).toEqual(["slide", "place"]);

    act(() => root.unmount());
    root = null;
    expect(sound.stopAll).toHaveBeenCalledTimes(1);
  });

  test("the end of the match is still heard on the result screen", async () => {
    await watchLive();
    await act(async () => { global.__spectatorEventHandler(safeSnapshot(1)); });
    const last = safeSnapshot(3);
    await act(async () => {
      global.__spectatorEventHandler({
        ...last, status: "finished",
        state: { ...last.state, phase: "match_over", winner_team: 1, rounds: [{ type: "koth", winner_team: 1 }] },
      });
    });
    expect(container.querySelector('[data-testid="spectator-results"]')).not.toBeNull();
    await act(async () => { jest.advanceTimersByTime(4000); });
    expect(keys()).toEqual(["koth_won"]);
    expect(sound.chime.mock.calls).toEqual([["victory"]]);
  });

  test("the mute button follows the saved setting and changes it", async () => {
    await watchLive();
    await act(async () => { global.__spectatorEventHandler(safeSnapshot(1)); });
    const button = () => container.querySelector('[data-testid="spectator-sound-toggle"]');
    expect(button().getAttribute("aria-label")).toBe("Unmute sound");
    await act(async () => { sound.update({ muted: false }); }); // the saved setting finishes loading
    expect(button().getAttribute("aria-label")).toBe("Mute sound");
    await act(async () => { button().click(); });
    expect(sound.prefs.muted).toBe(true);
    expect(sound.unlock).toHaveBeenCalled();
    expect(button().getAttribute("aria-label")).toBe("Unmute sound");
  });

  describe("before the browser allows sound", () => {
    const button = () => container.querySelector('[data-testid="spectator-sound-toggle"]');
    const hint = () => container.querySelector('[data-testid="spectator-sound-hint"]');
    const startAudio = () => { sound.unlocked = true; sound.update({}); }; // the audio engine announces it

    async function watchLocked(muted) {
      sound.unlocked = false;
      sound.prefs = { muted };
      await watchLive();
      await act(async () => { global.__spectatorEventHandler(safeSnapshot(1)); });
    }

    test("a hint is shown, and a tap anywhere turns sound on", async () => {
      await watchLocked(false);
      expect(hint().textContent).toContain("Tap anywhere for sound");
      expect(button().getAttribute("aria-label")).toBe("Unmute sound");
      await act(async () => { startAudio(); });
      expect(hint()).toBeNull();
      expect(button().getAttribute("aria-label")).toBe("Mute sound");
    });

    // A real press unlocks audio (SoundBridge, on window) before the button's click arrives.
    test.each([
      ["pointerdown", false], ["pointerdown", true], ["keydown", false], ["keydown", true],
    ])("the first press of the button (%s, saved as muted: %s) turns sound on, the next one mutes it", async (type, muted) => {
      await watchLocked(muted);
      expect(!!hint()).toBe(!muted);
      window.addEventListener(type, startAudio);
      const press = () => act(async () => {
        button().dispatchEvent(new Event(type, { bubbles: true }));
        await Promise.resolve();
        button().click();
      });
      await press();
      expect(sound.prefs.muted).toBe(false);
      expect(button().getAttribute("aria-label")).toBe("Mute sound");
      expect(hint()).toBeNull();
      await press();
      expect(sound.prefs.muted).toBe(true);
      expect(button().getAttribute("aria-label")).toBe("Unmute sound");
      window.removeEventListener(type, startAudio);
    });

    test("without a press event (assistive technology) the first click also turns sound on", async () => {
      await watchLocked(false);
      sound.unlock.mockImplementation(startAudio);
      await act(async () => { button().click(); });
      expect(sound.prefs.muted).toBe(false);
      expect(button().getAttribute("aria-label")).toBe("Mute sound");
    });
  });
});
