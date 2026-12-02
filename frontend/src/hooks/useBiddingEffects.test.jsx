import React, { act } from "react";
import { createRoot } from "react-dom/client";
import { relSeat, useBiddingEffects } from "./useBiddingEffects";
import { useBiddingSpectatorSounds } from "./useBiddingSpectatorSounds";

jest.mock("@/lib/sound", () => ({ sound: { play: jest.fn(), chime: jest.fn(), stopAll: jest.fn() } }));
jest.mock("@/lib/api", () => ({
  cardRank: (c) => c.slice(0, -1),
  SUIT_NAME: { S: "Spades", H: "Hearts", D: "Diamonds", C: "Clubs" },
  TEAM_NAME: ["Team A", "Team B"],
}));

const { sound } = jest.requireMock("@/lib/sound");
global.IS_REACT_ACT_ENVIRONMENT = true;
const DEHLA_ONLY = ["ten", "third_ten", "fourth_ten", "koth_available", "koth_declared", "koth_won", "koth_lost", "gs_available", "gs_declared", "gs_won", "gs_lost"];

let root;
let container;
let fx;
function Probe({ g }) { fx = useBiddingEffects(g); return null; }
function SpectatorProbe({ snapshot }) { useBiddingSpectatorSounds(snapshot, true); return null; }

const hand = ["AS", "KS", "QH", "JH", "10D", "9D", "8C", "7C"];
const state = (extra = {}) => ({
  phase: "bidding", round_no: 1, dealer: 5, my_seat: 0, hand, hand_counts: [8, 8, 8, 8, 8, 8], bids: [], bid_turn: 0,
  high_bid: 5, high_bidder: 5, bidder: null, contract: null, hath_band: false, trump: null, trick: [], last_trick: null,
  tricks_played: 0, tricks_won: [0, 0], rounds: [], winner_team: null, seq: 1, ...extra,
});
const game = (st, extra = {}) => ({ game_id: "G1", status: "active", turn_phase: "normal", players: [], state: st, ...extra });
const step = async (g) => { await act(async () => { root.render(<Probe g={g} />); }); };
const played = () => [...sound.play.mock.calls.map(([key]) => key), ...sound.chime.mock.calls.map(([key]) => key)];

beforeEach(() => {
  jest.useFakeTimers();
  sound.play.mockClear();
  sound.chime.mockClear();
  window.matchMedia = jest.fn().mockReturnValue({ matches: false });
  container = document.createElement("div");
  root = createRoot(container);
});
afterEach(() => { act(() => root.unmount()); jest.useRealTimers(); });

test("seats relative to the viewer go anti-clockwise", () => {
  expect([0, 1, 2, 3, 4, 5].map((s) => relSeat(s, 4))).toEqual([2, 3, 4, 5, 0, 1]);
});

test("the deal is shown card by card before the server is told it was seen", async () => {
  await step(game(state(), { turn_phase: "dealing" }));
  expect(fx.dealing).toBe(true);
  expect(fx.dealtRound).toBeNull();
  expect(fx.hidden.size).toBe(8);
  await act(async () => { jest.advanceTimersByTime(1000); });
  expect(played()).toContain("shuffle");
  await act(async () => { jest.advanceTimersByTime(8000); });
  expect(played().filter((k) => k === "deal")).toHaveLength(48);
  expect(fx.dealing).toBe(false);
  expect(fx.hidden.size).toBe(0);
  expect(fx.dealtRound).toBe(1);
});

test("a refresh in the middle of a round shows no deal", async () => {
  await step(game(state({ phase: "playing", tricks_played: 3, bids: [{ seat: 0, bid: 6 }] })));
  expect(fx.dealing).toBe(false);
  expect(fx.dealtRound).toBe(1);
});

test("bids, passes, Hath Band, trump calls and round results use Bidding's sounds only", async () => {
  await step(game(state()));
  await step(game(state({ bids: [{ seat: 0, bid: 6 }, { seat: 1, bid: null }], bid_turn: 2, seq: 3 })));
  await step(game(state({ bids: [{ seat: 0, bid: 6 }, { seat: 1, bid: null }, { seat: 2, bid: 8 }], phase: "playing", bidder: 2, contract: 8, hath_band: true, turn: 2, seq: 4 })));
  await act(async () => { jest.advanceTimersByTime(1000); });
  expect(fx.announce?.kind).toBe("hath_band");
  expect(played()).toEqual(expect.arrayContaining(["ready", "toggle", "match_start"]));
  const round = { round: 1, winner_team: 0, type: "hath_band", made: true, points: 8, bid: 8, bidder: 2, tricks_won: [8, 0] };
  await step(game(state({ phase: "round_over", bidder: 2, contract: 8, hath_band: true, rounds: [round], result: round, scores: [8, 0], seq: 30 })));
  await act(async () => { jest.advanceTimersByTime(4000); });
  expect(played()).toContain("normal_win");
  expect(played().filter((k) => DEHLA_ONLY.includes(k))).toEqual([]);
});

test("a called trump and the chosen suit are announced", async () => {
  const playing = state({ phase: "playing", bidder: 3, contract: 6, turn: 1, trick: [[0, "AS"]], seq: 10 });
  await step(game(playing));
  await step(game({ ...playing, phase: "trump_choice", trump_caller: 1, seq: 11 }));
  expect(played()).toContain("notify");
  await step(game({ ...playing, trump: "H", trump_caller: 1, seq: 12 }));
  expect(played()).toContain("trump");
  expect(fx.announce?.kind).toBe("trump");
});

test("spectators hear public Bidding sounds only", async () => {
  const snap = (st) => ({ game_id: "G1", status: "active", state: st });
  const watch = async (st) => { await act(async () => { root.render(<SpectatorProbe snapshot={snap(st)} />); }); };
  await watch(state({ my_seat: undefined, hand: [] }));
  await watch(state({ hand: [], bids: [{ seat: 0, bid: 7 }], seq: 2 }));
  await watch(state({ hand: [], bids: [{ seat: 0, bid: 7 }, { seat: 1, bid: 8 }], phase: "playing", hath_band: true, seq: 3 }));
  await act(async () => { jest.advanceTimersByTime(1000); });
  expect(played()).toEqual(expect.arrayContaining(["ready", "match_start"]));
  expect(played()).not.toContain("turn");
  expect(played().filter((k) => DEHLA_ONLY.includes(k))).toEqual([]);
});
