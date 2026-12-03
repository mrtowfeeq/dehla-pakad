import React, { act } from "react";
import { createRoot } from "react-dom/client";
import BiddingTable, { biddingTrick, exitTerms } from "./BiddingTable";

jest.mock("react-router-dom", () => {
  const ReactModule = jest.requireActual("react");
  return {
    useNavigate: () => global.__navigate,
    useParams: () => ({ gameId: "G1" }),
    Link: ({ to, children, ...props }) => ReactModule.createElement("a", { ...props, href: to }, children),
  };
});
jest.mock("framer-motion", () => {
  const ReactModule = jest.requireActual("react");
  const element = (tag) => ReactModule.forwardRef(({ initial, animate, exit, transition, ...props }, ref) =>
    ReactModule.createElement(tag, { ...props, ref }));
  return { motion: { div: element("div"), span: element("span") }, AnimatePresence: ({ children }) => children, MotionConfig: ({ children }) => children };
});
jest.mock("next-themes", () => ({ useTheme: () => ({ resolvedTheme: "dark", setTheme: () => {} }) }));
jest.mock("sonner", () => ({ toast: { error: jest.fn(), success: jest.fn() } }));
jest.mock("@/components/ui/dropdown-menu", () => ({ DropdownMenu: () => null, DropdownMenuContent: () => null, DropdownMenuItem: () => null, DropdownMenuSeparator: () => null, DropdownMenuTrigger: () => null }));
jest.mock("@/components/ui/alert-dialog", () => ({ AlertDialog: () => null, AlertDialogAction: () => null, AlertDialogCancel: () => null, AlertDialogContent: () => null, AlertDialogDescription: () => null, AlertDialogFooter: () => null, AlertDialogHeader: () => null, AlertDialogTitle: () => null }));
jest.mock("@/components/ui/sheet", () => ({ Sheet: () => null, SheetContent: () => null, SheetHeader: () => null, SheetTitle: () => null }));
jest.mock("@/context/AppContext", () => ({ useApp: () => global.__app, useSocketEvent: (handler) => { global.__socket = handler; } }));
jest.mock("@/components/voice/VoicePanel", () => ({ VoicePanel: () => null }));
jest.mock("@/components/Chat", () => ({ ChatPanel: () => null, ReactionBar: () => null }));
jest.mock("@/components/SoundSettings", () => ({ SoundSettings: () => null }));
jest.mock("@/components/PlayerAvatar", () => ({ PlayerAvatar: () => null }));
jest.mock("@/components/PlayingCard", () => ({ PlayingCard: ({ card, testId }) => <span data-testid={testId}>{card}</span>, CardBack: () => null }));
jest.mock("@/components/game/TableLayout", () => ({
  FanHand: ({ cards, myTurn, legal, onPlay }) => <div data-testid="fan-hand" data-my-turn={myTurn ? "true" : "false"}>
    {cards.map((c) => <button key={c} data-testid={`hand-${c}`} disabled={!legal.includes(c)} onClick={() => onPlay(c)}>{c}</button>)}
  </div>,
}));
jest.mock("@/components/game/Effects", () => ({ TrickWinBurst: () => null, Announcement: () => null, Burst: () => null }));
jest.mock("@/components/game/TurnTimer", () => ({ TurnTimer: () => <span data-testid="turn-timer" /> }));
jest.mock("@/hooks/useTableDensity", () => ({ useTableDensity: () => ({ density: "regular", narrow: false }) }));
jest.mock("@/lib/sound", () => ({ sound: { play: jest.fn(), chime: jest.fn(), stopAll: jest.fn(), ambience: jest.fn() } }));
jest.mock("@/lib/api", () => ({
  errMsg: () => "error",
  cardRank: (c) => c.slice(0, -1),
  cardSuit: (c) => c.slice(-1),
  SUIT_SYMBOL: { S: "♠", H: "♥", D: "♦", C: "♣" },
  SUIT_NAME: { S: "Spades", H: "Hearts", D: "Diamonds", C: "Clubs" },
  TEAM_NAME: ["Team A", "Team B"],
  isRed: (suit) => suit === "H" || suit === "D",
}));

global.IS_REACT_ACT_ENVIRONMENT = true;
let root;
let container;
const $ = (id) => container.querySelector(`[data-testid="${id}"]`);
const players = [0, 1, 2, 3, 4, 5].map((seat) => ({ seat, team: seat % 2, username: `P${seat}`, online: true, user_id: `u${seat}`, is_bot: seat > 0 }));
const hand = ["AS", "KS", "QH", "JH", "10D", "9D", "8C", "7C"];
const state = (extra = {}) => ({
  game_type: "bidding", phase: "bidding", round_no: 1, dealer: 5, target: 30, scores: [0, 0], my_seat: 0, hand,
  hand_counts: [8, 8, 8, 8, 8, 8], bids: [], bid_turn: 0, high_bid: 5, high_bidder: 5, bidder: null, contract: null,
  hath_band: false, active_seats: [0, 1, 2, 3, 4, 5], trump: null, trump_caller: null, turn: null, trick: [], last_trick: null,
  tricks_played: 0, tricks_won: [0, 0], legal: [], can_call_trump: false, can_bid: [6, 7, 8], result: null, rounds: [],
  winner_team: null, forfeited_by: null, seq: 5, ...extra,
});
const snapshot = (st) => ({
  type: "game_state", game_id: "G1", game_type: "bidding", room_code: "ROOM42", status: "active", players, state: st,
  turn_duration: 30, turn_phase: "normal", turn_deadline: "2099-01-01T00:00:00Z", turn_seat: 0, server_time: new Date().toISOString(),
});
const load = async (st, extra = {}) => {
  global.__app = { api: { get: jest.fn().mockResolvedValue({ data: { ...snapshot(st), ...extra } }), post: jest.fn() }, send: jest.fn().mockReturnValue(true), connected: true, me: { user_id: "u0" } };
  await act(async () => { root.render(<BiddingTable />); });
};

beforeEach(() => {
  global.__navigate = jest.fn();
  window.matchMedia = jest.fn().mockReturnValue({ matches: false });
  container = document.createElement("div");
  document.body.appendChild(container);
  root = createRoot(container);
});
afterEach(() => { act(() => root.unmount()); container.remove(); });

test("the table shows six seats, the bidding panel on your turn and sends a confirmed bid", async () => {
  await load(state());
  expect($("bidding-table")).not.toBeNull();
  for (let seat = 0; seat < 6; seat++) expect($(`player-seat-${seat}`)).not.toBeNull();
  // the five others sit around the oval (top, upper and lower on each side); you sit in the row below it
  for (const rel of [1, 2, 3, 4, 5]) expect($(`ring-seat-${rel}`).querySelector(`[data-testid="player-seat-${rel}"]`)).not.toBeNull();
  expect($("my-seat-row").querySelector('[data-testid="player-seat-0"]')).not.toBeNull();
  expect($("bidding-ring").querySelector('[data-testid="player-seat-0"]')).toBeNull();
  expect($("fan-hand").querySelectorAll("button")).toHaveLength(8);
  await act(async () => { $("bid-option-7").dispatchEvent(new MouseEvent("click", { bubbles: true })); });
  await act(async () => { $("bid-confirm-btn").dispatchEvent(new MouseEvent("click", { bubbles: true })); });
  expect(global.__app.send).toHaveBeenCalledWith({ type: "game_action", game_id: "G1", action: "bid", bid: 7 });
});

test("another player's bid shows who is bidding; call trump appears only when the server allows it", async () => {
  await load(state({ bid_turn: 2, can_bid: [] }));
  expect($("waiting-bid-banner").textContent).toContain("P2 is bidding");
  expect($("bid-panel")).toBeNull();
  act(() => root.unmount());
  root = createRoot(container);
  await load(state({ phase: "playing", bidder: 3, contract: 6, turn: 0, trick: [[5, "AH"]], legal: hand, can_call_trump: true, can_bid: [] }));
  expect($("call-trump-btn")).not.toBeNull();
  await act(async () => { $("call-trump-btn").dispatchEvent(new MouseEvent("click", { bubbles: true })); });
  expect(global.__app.send).toHaveBeenCalledWith({ type: "game_action", game_id: "G1", action: "call_trump" });
});

test("the bidder chooses trump after it is called; Hath Band dims the two teammates", async () => {
  await load(state({ phase: "trump_choice", bidder: 0, contract: 6, trump_caller: 3, turn: 3, trick: [[2, "AH"]], can_bid: [] }));
  await act(async () => { $("trump-option-S").dispatchEvent(new MouseEvent("click", { bubbles: true })); });
  expect(global.__app.send).toHaveBeenCalledWith({ type: "game_action", game_id: "G1", action: "choose_trump", suit: "S" });
  act(() => root.unmount());
  root = createRoot(container);
  await load(state({ phase: "playing", bidder: 2, contract: 8, hath_band: true, active_seats: [1, 2, 3, 5], turn: 2, can_bid: [] }));
  expect($("hath-band-banner")).not.toBeNull();
  expect($("hand-dock").dataset.sittingOut).toBe("true");
  expect($("player-seat-4").dataset.sittingOut).toBe("true");
  expect($("trick-card-slot-4").dataset.inactive).toBe("true");
  expect($("trick-card-slot-0").dataset.inactive).toBe("true");
  expect($("trick-card-slot-2").dataset.inactive).toBeUndefined();
});

test("round and match results are shown", async () => {
  const result = { winner_team: 1, type: "normal", made: false, points: 12, bid: 6, bidder: 0, dealer: 5, next_dealer: 5, tricks_won: [2, 3], trump: null };
  await load(state({ phase: "round_over", bidder: 0, contract: 6, result, rounds: [{ round: 1, ...result }], scores: [0, 12], can_bid: [] }));
  expect($("round-result-detail").textContent).toContain("fell short of 6");
  act(() => root.unmount());
  root = createRoot(container);
  await load(state({ phase: "match_over", winner_team: 1, forfeited_by: 2, scores: [6, 12], can_bid: [] }));
  expect($("match-result-detail").textContent).toContain("P2's team forfeited");
  act(() => root.unmount());
  root = createRoot(container);
  await load(state({ phase: "match_over", winner_team: 0, scores: [72, 42], can_bid: [] }), { practice: true });
  expect($("match-result-detail").textContent).toBe("Team A reached the Target Lead of 30, winning by 30 points.");
  expect($("match-practice-note")).not.toBeNull();
  expect($("match-rewards")).toBeNull();
});

test("a competitive match shows your coins, XP and medals", async () => {
  const rewards = { won: true, forfeit: false, practice: false, competitive: true, settled: true, coins: 900, entry: 500, table: "City Table", xp: 150 };
  await load(state({ phase: "match_over", winner_team: 0, scores: [72, 42], can_bid: [] }),
    { practice: false, my_rewards: rewards, match_medals: { eligible: true, rounds: [], totals: { u0: 5 } } });
  expect($("match-practice-note")).toBeNull();
  expect($("reward-coins").textContent).toContain("+400");
  expect($("reward-coins").textContent).toContain("City Table");
  expect($("reward-xp").textContent).toContain("+150");
  expect($("reward-medals").textContent).toContain("+5");
  expect($("reward-settling")).toBeNull();
  act(() => root.unmount());
  root = createRoot(container);
  const left = { ...rewards, won: false, forfeit: true, coins: 0, xp: 0, settled: false };
  await load(state({ phase: "match_over", winner_team: 1, forfeited_by: 0, scores: [6, 12], can_bid: [] }),
    { my_rewards: left, match_medals: { eligible: true, rounds: [], totals: { u0: -2 } } });
  expect($("reward-coins").textContent).toContain("−500");
  expect($("reward-coin-detail").textContent).toContain("entry is lost");
  expect($("reward-medals").textContent).toContain("−2");
  expect($("reward-settling")).not.toBeNull();
});

test("the exit warning states what leaving costs", () => {
  expect(exitTerms({ practice: true })).toContain("practice match");
  expect(exitTerms({ forfeit_terms: null })).toContain("no XP");
  expect(exitTerms({ forfeit_terms: { entry: 2500, winner: 3333, teammate: 2500, exiting: 0, table: 1 } }))
    .toBe("You lose your 2,500-coin entry and get no XP. Your teammates get their entry back; each opponent gets 3,333.");
});

test("the trick shows your just-played card at once", () => {
  const st = state({ phase: "playing", trick: [[5, "AH"]] });
  expect(biddingTrick(st, "QH", null).cards).toEqual([[5, "AH"], [0, "QH"]]);
  expect(biddingTrick({ ...st, trick: [] }, null, { cards: [[1, "2S"]], winner: 1 }).winner).toBe(1);
});

test("a paused match keeps the cards visible, shows the reason and offers no move until it resumes", async () => {
  const paused = { source: "administrator", sources: ["admin"], reason: "Checking a reported problem", resuming: false, remaining_seconds: 21 };
  await load(state(), { paused });
  expect($("paused-overlay")).not.toBeNull();
  expect($("paused-reason").textContent).toBe("Checking a reported problem");
  expect($("fan-hand").querySelectorAll("button")).toHaveLength(8);  // the hand stays on the table
  expect($("bid-panel")).toBeNull();  // it would be your bid, but nothing can be decided while paused
  act(() => root.unmount());
  root = createRoot(container);
  await load(state({ phase: "playing", bidder: 3, contract: 6, turn: 0, trick: [[5, "AH"]], legal: hand, can_call_trump: true, can_bid: [] }),
    { paused: { ...paused, resuming: true, resume_at: new Date(Date.now() + 3000).toISOString() } });
  expect($("paused-countdown")).not.toBeNull();
  expect($("fan-hand").dataset.myTurn).toBe("false");
  expect($("call-trump-btn")).toBeNull();  // the server allows it, but not while the match is paused
  expect(global.__app.send.mock.calls.filter(([m]) => m.type === "game_action")).toEqual([]);
});

test("a pause between rounds is shown above the round result", async () => {
  const result = { type: "normal", winner_team: 0, points: 1, bidder: 0, contract: 6, tricks_won: [6, 2] };
  await load(state({ phase: "round_over", result, rounds: [result] }), { next_round_at: null,
    paused: { source: "maintenance", sources: ["maintenance"], reason: "Server upgrade in progress", resuming: false } });
  expect($("paused-overlay")).not.toBeNull();
  expect($("paused-source").textContent).toBe("Paused for maintenance");
});


// ---------- the game connection drops (restart recovery, step 4a) ----------

const setConnected = async (connected) => {
  global.__app = { ...global.__app, connected };  // the same api object: no new REST load
  await act(async () => { root.render(<BiddingTable />); });
};
const serverSends = async (message) => { await act(async () => { global.__socket(message); }); };
const playing = () => state({ phase: "playing", bidder: 3, contract: 6, turn: 0, trick: [[5, "AH"]], legal: hand, can_call_trump: true, can_bid: [] });

test("a dropped connection hides the old countdown, says it is reconnecting and allows no move", async () => {
  await load(playing());
  expect($("turn-timer")).not.toBeNull();
  expect($("fan-hand").dataset.myTurn).toBe("true");
  await setConnected(false);
  expect($("reconnecting-notice").textContent).toContain("Reconnecting to server…");
  expect($("turn-timer")).toBeNull();  // no countdown from the deadline received before the drop
  expect($("fan-hand").dataset.myTurn).toBe("false");
  expect($("call-trump-btn")).toBeNull();
  await act(async () => { $("hand-AS").click(); });
  expect(global.__app.send.mock.calls.filter(([m]) => m.type === "game_action")).toEqual([]);
});

test("after reconnecting the timer comes back only with the server's new state, with its deadline", async () => {
  await load(playing());
  await setConnected(false);
  await setConnected(true);
  // Connected again, but the match state has not arrived yet: still no timer and no move.
  expect($("reconnecting-notice")).not.toBeNull();
  expect($("turn-timer")).toBeNull();
  expect($("fan-hand").dataset.myTurn).toBe("false");
  const restored = new Date(Date.now() + 11_000).toISOString();
  await serverSends({ ...snapshot(playing()), turn_deadline: restored, server_time: new Date().toISOString() });
  expect($("reconnecting-notice")).toBeNull();
  expect($("turn-timer")).not.toBeNull();
  expect($("fan-hand").dataset.myTurn).toBe("true");
  await act(async () => { $("hand-AS").click(); });
  expect(global.__app.send).toHaveBeenCalledWith({ type: "game_action", game_id: "G1", action: "play", card: "AS" });
});

test("a state for another match does not end the reconnecting notice", async () => {
  await load(playing());
  await setConnected(false);
  await setConnected(true);
  await serverSends({ ...snapshot(playing()), game_id: "OTHER" });
  expect($("reconnecting-notice")).not.toBeNull();
});

test("the bidding panel is withheld while reconnecting", async () => {
  await load(state());
  expect($("bid-panel")).not.toBeNull();
  await setConnected(false);
  expect($("bid-panel")).toBeNull();
  await setConnected(true);
  await serverSends(snapshot(state()));
  expect($("bid-panel")).not.toBeNull();
});

test("a pause notice and its resume countdown stay shown while reconnecting", async () => {
  const paused = { source: "administrator", sources: ["admin"], reason: "Checking a reported problem", resuming: true,
    resume_at: new Date(Date.now() + 3000).toISOString() };
  await load(playing(), { paused });
  await setConnected(false);
  expect($("paused-overlay")).not.toBeNull();
  expect($("paused-countdown")).not.toBeNull();
  expect($("reconnecting-notice")).not.toBeNull();
});

test("the next-round countdown is not run from old data while reconnecting", async () => {
  const result = { type: "normal", winner_team: 0, points: 1, bidder: 0, contract: 6, tricks_won: [6, 2] };
  await load(state({ phase: "round_over", result, rounds: [result] }), { next_round_at: new Date(Date.now() + 8000).toISOString() });
  expect($("next-round-countdown")).not.toBeNull();
  await setConnected(false);
  expect($("next-round-countdown")).toBeNull();
});

test("the first load before any connection shows no reconnecting notice", async () => {
  global.__app = { api: { get: jest.fn().mockResolvedValue({ data: snapshot(playing()) }), post: jest.fn() }, send: jest.fn().mockReturnValue(false), connected: false, me: { user_id: "u0" } };
  await act(async () => { root.render(<BiddingTable />); });
  expect($("reconnecting-notice")).toBeNull();
});
