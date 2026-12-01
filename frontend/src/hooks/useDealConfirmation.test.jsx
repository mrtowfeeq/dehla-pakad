import React, { act } from "react";
import { createRoot } from "react-dom/client";
import { useDealConfirmation } from "./useDealConfirmation";
import { useTableEffects } from "./useTableEffects";

jest.mock("@/lib/sound", () => ({ sound: { play: jest.fn(), chime: jest.fn(), stopAll: jest.fn() } }));
jest.mock("@/lib/api", () => ({
  cardRank: (c) => c.slice(0, -1),
  SUIT_NAME: { S: "Spades", H: "Hearts", D: "Diamonds", C: "Clubs" },
  TEAM_NAME: ["Team A", "Team B"],
}));

const { sound } = jest.requireMock("@/lib/sound");
global.IS_REACT_ACT_ENVIRONMENT = true;

const FIVE = ["AS", "KS", "QS", "JS", "9S"];
const THIRTEEN = [...FIVE, "AH", "KH", "QH", "JH", "AD", "KD", "QD", "JD"];
// How long the cards dealt after trump (47) and a whole missed deal (52) take to show.
const AFTER_TRUMP_MS = 4156;
const WHOLE_DEAL_MS = 8350;

let root;
let fx;
let send;

// Seat 0 deals, so seat 1 chooses trump and leads.
const choosing = (my = 1, over = {}) => ({
  game_id: "g1", status: "active", players: [], turn_phase: "normal",
  state: {
    my_seat: my, dealer: 0, trump_selector: 1, round_no: 1, deal_stage: 0, phase: "trump_select", trump: null,
    hand: my === 1 ? FIVE : [], hand_counts: [0, 5, 0, 0], tricks_played: 0, trick: [], tens: [[], []], turn: null,
    koth: null, gs_declared: null, rounds: [], ...over,
  },
});
const dealing = (my = 1, over = {}) => ({
  ...choosing(my), turn_phase: "dealing",
  state: {
    ...choosing(my).state, deal_stage: 3, phase: "playing", trump: "H", hand: THIRTEEN,
    hand_counts: [13, 13, 13, 13], turn: 1, ...over,
  },
});
const started = (g) => ({ ...g, turn_phase: "normal", state: { ...g.state } });

// The same two hooks, in the same order, as GameTable.
function Probe({ g, connected }) {
  fx = useTableEffects(g);
  useDealConfirmation(g, fx.dealtRound, connected, send);
  return null;
}

const show = (g, connected = true) => act(async () => { root.render(<Probe g={g} connected={connected} />); });
const wait = (ms) => act(async () => { jest.advanceTimersByTime(ms); });
const confirmation = (round = 1, game = "g1") => [{ type: "deal_complete", game_id: game, round }];
const turnSounds = () => sound.play.mock.calls.filter(([k]) => k === "turn").length;

beforeEach(() => {
  jest.useFakeTimers();
  window.matchMedia = undefined;
  sound.play.mockClear();
  send = jest.fn(() => true);
  root = createRoot(document.createElement("div"));
});

afterEach(() => {
  act(() => root.unmount());
  jest.useRealTimers();
});

test.each([0, 1, 2, 3])("seat %i confirms once, only after its whole deal has been shown", async (seat) => {
  await show(choosing(seat));
  await wait(5000);
  expect(send).not.toHaveBeenCalled(); // the selector's five cards alone are not the deal

  await show(dealing(seat));
  expect(send).not.toHaveBeenCalled(); // not in the first render, where `dealing` is still false
  await wait(AFTER_TRUMP_MS - 10);
  expect(fx.dealing).toBe(true);
  expect(send).not.toHaveBeenCalled();
  await wait(20);
  expect(fx.dealing).toBe(false);
  expect(fx.pending).toEqual([0, 0, 0, 0]);
  expect(fx.hidden.size).toBe(0);
  expect(send.mock.calls).toEqual([confirmation()]);

  await show(dealing(seat)); // a presence update repeats the same state
  await wait(5000);
  expect(send).toHaveBeenCalledTimes(1);
});

test("updates that arrive while the cards are moving do not confirm early", async () => {
  await show(choosing());
  await wait(5000);
  await show(dealing());
  for (let i = 0; i < 4; i++) {
    await wait(1000);
    await show(dealing());
    expect(send).not.toHaveBeenCalled();
  }
  await wait(200);
  expect(send).toHaveBeenCalledTimes(1);
});

test("if trump is chosen while the selector's cards are still moving, the whole queue is shown first", async () => {
  await show(choosing(2));
  await wait(1000);
  await show(dealing(2));
  await wait(AFTER_TRUMP_MS);
  expect(send).not.toHaveBeenCalled();
  await wait(2000);
  expect(send.mock.calls).toEqual([confirmation()]);
});

test("with reduced motion it confirms as soon as the cards are shown, and still not on arrival", async () => {
  window.matchMedia = () => ({ matches: true });
  await show(choosing());
  await wait(1000);
  await show(dealing());
  expect(send).not.toHaveBeenCalled();
  await wait(400);
  expect(send.mock.calls).toEqual([confirmation()]);
});

test("after a page refresh there is nothing to animate, so it confirms straight away", async () => {
  await show(null);
  await show(dealing());
  expect(fx.dealing).toBe(false);
  expect(send.mock.calls).toEqual([confirmation()]);
});

test("a reconnect or server restart sends it again while the server still waits, and not afterwards", async () => {
  await show(dealing());
  expect(send).toHaveBeenCalledTimes(1);
  await show(dealing(), false);
  await show(dealing(), true);
  expect(send.mock.calls).toEqual([confirmation(), confirmation()]);
  await show(started(dealing()));
  await show(started(dealing()), false);
  await show(started(dealing()), true);
  expect(send).toHaveBeenCalledTimes(2);
});

test("cards that finish moving while disconnected are confirmed after reconnecting", async () => {
  await show(choosing());
  await wait(5000);
  await show(dealing());
  await show(dealing(), false);
  await wait(AFTER_TRUMP_MS + 10);
  expect(send).not.toHaveBeenCalled();
  await show(dealing(), true);
  expect(send.mock.calls).toEqual([confirmation()]);
});

test("a player who reconnects after missing the trump choice sees the rest of the deal first", async () => {
  await show(choosing(3));
  await wait(5000);
  await show(choosing(3), false);
  await show(choosing(3), true);
  expect(send).not.toHaveBeenCalled(); // connected again, but the new state has not arrived
  await show(dealing(3));
  expect(send).not.toHaveBeenCalled();
  await wait(AFTER_TRUMP_MS + 10);
  expect(send.mock.calls).toEqual([confirmation()]);
});

test("each round is confirmed by its own deal, even when the whole selection was missed", async () => {
  await show(dealing());
  await show(started(dealing()));
  send.mockClear();
  await show(dealing(1, { round_no: 2 }));
  expect(send).not.toHaveBeenCalled();
  await wait(WHOLE_DEAL_MS - 10);
  expect(send).not.toHaveBeenCalled();
  await wait(20);
  expect(send.mock.calls).toEqual([confirmation(2)]);
});

test("nothing is sent once the fallback has started the turn, or when the match is over", async () => {
  await show(choosing());
  await wait(5000);
  await show(dealing());
  await wait(1000);
  await show(started(dealing()));
  await wait(AFTER_TRUMP_MS);
  expect(fx.dealtRound).toBe(1);
  await show({ ...dealing(), status: "cancelled" });
  expect(send).not.toHaveBeenCalled();
});

test("the 'your turn' sound plays when the server starts the turn, not when trump is chosen", async () => {
  await show(choosing());
  await wait(5000);
  sound.play.mockClear();
  await show(dealing());
  await wait(AFTER_TRUMP_MS + 1000);
  expect(turnSounds()).toBe(0);
  await show(started(dealing()));
  await wait(300);
  expect(turnSounds()).toBe(1);
  await show(started(dealing())); // a repeated state does not repeat it
  await wait(300);
  expect(turnSounds()).toBe(1);
});
