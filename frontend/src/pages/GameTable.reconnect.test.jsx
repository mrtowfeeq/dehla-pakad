import React, { act } from "react";
import { createRoot } from "react-dom/client";
import GameTable from "./GameTable";

// The whole Dehla Pakad table, with the game connection dropping and coming back (restart recovery, step 4a).
jest.mock("react-router-dom", () => ({ useNavigate: () => global.__navigate, useParams: () => ({ gameId: "G1" }) }));
jest.mock("framer-motion", () => ({ MotionConfig: ({ children }) => children }));
jest.mock("next-themes", () => ({ useTheme: () => ({ resolvedTheme: "dark", setTheme: () => {} }) }));
jest.mock("sonner", () => ({ toast: Object.assign(jest.fn(), { error: jest.fn(), success: jest.fn() }) }));
jest.mock("@/components/ui/dropdown-menu", () => ({ DropdownMenu: () => null, DropdownMenuContent: () => null, DropdownMenuItem: () => null, DropdownMenuSeparator: () => null, DropdownMenuTrigger: () => null }));
jest.mock("@/components/ui/alert-dialog", () => ({ AlertDialog: () => null, AlertDialogAction: () => null, AlertDialogCancel: () => null, AlertDialogContent: () => null, AlertDialogDescription: () => null, AlertDialogFooter: () => null, AlertDialogHeader: () => null, AlertDialogTitle: () => null }));
jest.mock("@/components/ui/sheet", () => ({ Sheet: () => null, SheetContent: () => null, SheetHeader: () => null, SheetTitle: () => null }));
jest.mock("@/context/AppContext", () => ({ useApp: () => global.__app, useSocketEvent: (handler) => { global.__socket = handler; } }));
jest.mock("@/lib/api", () => ({ errMsg: () => "error", REASON_LABEL: {}, TEAM_NAME: ["Team A", "Team B"], VICTORY_LABEL: {} }));
jest.mock("@/components/voice/VoicePanel", () => ({ VoicePanel: () => <div data-testid="voice-panel" /> }));
jest.mock("@/components/Chat", () => ({ ChatPanel: () => null, ReactionBar: () => null }));
jest.mock("@/components/game/TableLayout", () => ({
  Hud: ({ right }) => <div>{right}</div>,
  // The seat panel shows the turn timer from the deadline it is given.
  SeatPanel: ({ player, turnDeadline, turnSeat }) => (turnDeadline && turnSeat === player.seat
    ? <span data-testid={`turn-timer-${player.seat}`} data-deadline={turnDeadline} /> : null),
  TrickSlots: ({ children }) => <div>{children}</div>,
  FanHand: ({ cards, myTurn, onPlay }) => <div data-testid="fan-hand" data-my-turn={myTurn ? "true" : "false"}>
    {cards.map((c) => <button key={c} data-testid={`hand-${c}`} onClick={() => onPlay(c)}>{c}</button>)}
  </div>,
}));
jest.mock("@/components/game/Effects", () => ({ DealLayer: () => null, TenFlights: () => null, TrickWinBurst: () => null, Announcement: () => null }));
jest.mock("@/components/game/Overlays", () => ({ Banner: ({ testId }) => <div data-testid={testId} />, TrumpSelector: () => <div data-testid="trump-selector" />, KothPrompt: () => <div data-testid="koth-prompt" />, GrandSlamPrompt: () => <div data-testid="gs-prompt" />, MatchOver: () => null }));
jest.mock("@/components/game/RoundResultScreen", () => ({ RoundResultScreen: ({ nextRoundAt }) => <div data-testid="round-result" data-next-round-at={nextRoundAt || ""} /> }));
jest.mock("@/components/PlayingCard", () => ({ PlayingCard: () => null }));
jest.mock("@/components/SoundSettings", () => ({ SoundSettings: () => null }));
jest.mock("@/hooks/useTableEffects", () => ({ useTableEffects: () => ({ pending: [0, 0, 0, 0], hidden: new Set(), dealing: false, flying: [], tenFlights: [], stop: () => {} }) }));
jest.mock("@/hooks/useTableDensity", () => ({ useTableDensity: () => ({ density: "regular", narrow: false }) }));
jest.mock("@/lib/sound", () => ({ sound: { play: jest.fn(), ambience: jest.fn(), stopAll: jest.fn() } }));

global.IS_REACT_ACT_ENVIRONMENT = true;
let root;
let container;
const $ = (id) => container.querySelector(`[data-testid="${id}"]`);
const players = [0, 1, 2, 3].map((seat) => ({ seat, team: seat % 2, username: `P${seat}`, online: true, user_id: `u${seat}`, is_bot: seat > 0 }));
const state = (extra = {}) => ({
  phase: "playing", my_seat: 0, turn: 0, hand: ["AS", "KH", "9D"], legal: ["AS", "KH", "9D"], trick: [[3, "QS"]], tricks_played: 4,
  last_trick: null, scores: [0, 0], target: 5, round_no: 1, tens: [[], []], tricks_won: [2, 2], rounds: [], seq: 20, ...extra,
});
const snapshot = (st, extra = {}) => ({
  type: "game_state", game_id: "G1", room_code: "ROOM01", status: "active", players, state: st, turn_duration: 15,
  turn_phase: "normal", turn_deadline: new Date(Date.now() + 9000).toISOString(), turn_seat: st.turn ?? null,
  server_time: new Date().toISOString(), ...extra,
});
const load = async (st, extra = {}) => {
  global.__app = { api: { get: jest.fn().mockResolvedValue({ data: snapshot(st, extra) }), post: jest.fn(), patch: jest.fn() },
    send: jest.fn().mockReturnValue(true), connected: true };
  await act(async () => { root.render(<GameTable />); });
};
const setConnected = async (connected) => {
  global.__app = { ...global.__app, connected };  // the same api object: no new REST load
  await act(async () => { root.render(<GameTable />); });
};
const serverSends = async (message) => { await act(async () => { global.__socket(message); }); };
const actions = () => global.__app.send.mock.calls.filter(([m]) => m.type === "game_action");

beforeEach(() => {
  global.__navigate = jest.fn();
  window.matchMedia = jest.fn().mockReturnValue({ matches: false });
  container = document.createElement("div");
  document.body.appendChild(container);
  root = createRoot(container);
});
afterEach(() => { act(() => root.unmount()); container.remove(); });

test("a dropped connection hides the old countdown, says it is reconnecting and allows no move", async () => {
  await load(state());
  expect($("turn-timer-0")).not.toBeNull();
  expect($("fan-hand").dataset.myTurn).toBe("true");
  await setConnected(false);
  expect($("reconnecting-notice").textContent).toContain("Reconnecting to server…");
  expect($("turn-timer-0")).toBeNull();
  expect($("fan-hand").dataset.myTurn).toBe("false");
  await act(async () => { $("hand-AS").click(); });
  expect(actions()).toEqual([]);
  expect($("voice-panel")).not.toBeNull();  // voice is not interrupted by the table
});

test("after reconnecting the timer comes back only with the server's new state and its deadline", async () => {
  await load(state());
  await setConnected(false);
  await setConnected(true);
  expect($("reconnecting-notice")).not.toBeNull();  // connected, but the match state has not arrived yet
  expect($("turn-timer-0")).toBeNull();
  expect($("fan-hand").dataset.myTurn).toBe("false");
  const restored = new Date(Date.now() + 11_000).toISOString();
  await serverSends(snapshot(state(), { turn_deadline: restored }));
  expect($("reconnecting-notice")).toBeNull();
  expect($("turn-timer-0").dataset.deadline).toBe(restored);  // exactly the server's deadline, never extended here
  expect($("fan-hand").dataset.myTurn).toBe("true");
  await act(async () => { $("hand-AS").click(); });
  expect(actions()).toEqual([[{ type: "game_action", game_id: "G1", action: "play", card: "AS" }]]);
});

test("decisions (trump, Koth, Grand Slam) are withheld while reconnecting", async () => {
  await load(state({ phase: "trump_select", trump_selector: 0, turn: null }));
  expect($("trump-selector")).not.toBeNull();
  await setConnected(false);
  expect($("trump-selector")).toBeNull();
  await setConnected(true);
  await serverSends(snapshot(state({ phase: "trump_select", trump_selector: 0, turn: null })));
  expect($("trump-selector")).not.toBeNull();
});

test("the next-round countdown is not run from old data while reconnecting", async () => {
  const at = new Date(Date.now() + 8000).toISOString();
  await load(state({ phase: "round_over", turn: null, result: { type: "normal", winner_team: 0 } }), { next_round_at: at, turn_deadline: null });
  expect($("round-result").dataset.nextRoundAt).toBe(at);
  await setConnected(false);
  expect($("round-result").dataset.nextRoundAt).toBe("");
  expect($("reconnecting-notice")).not.toBeNull();
});

test("a pause notice and its resume countdown stay shown while reconnecting", async () => {
  const paused = { source: "administrator", sources: ["admin"], reason: "Checking a reported problem", resuming: true,
    resume_at: new Date(Date.now() + 3000).toISOString() };
  await load(state(), { paused });
  await setConnected(false);
  expect($("paused-overlay")).not.toBeNull();
  expect($("paused-countdown")).not.toBeNull();
  expect($("reconnecting-notice")).not.toBeNull();
});

test("the first load before any connection shows no reconnecting notice", async () => {
  global.__app = { api: { get: jest.fn().mockResolvedValue({ data: snapshot(state()) }), post: jest.fn() }, send: jest.fn().mockReturnValue(false), connected: false };
  await act(async () => { root.render(<GameTable />); });
  expect($("reconnecting-notice")).toBeNull();
});
