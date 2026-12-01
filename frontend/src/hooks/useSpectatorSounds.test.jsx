import React, { act } from "react";
import { createRoot } from "react-dom/client";
import { useSpectatorSounds } from "./useSpectatorSounds";

jest.mock("@/lib/sound", () => ({ sound: { play: jest.fn(), chime: jest.fn(), stopAll: jest.fn() } }));
jest.mock("@/lib/api", () => ({ cardRank: (c) => c.slice(0, -1), SUIT_NAME: {}, TEAM_NAME: ["Team A", "Team B"] }));

const { sound } = jest.requireMock("@/lib/sound");
global.IS_REACT_ACT_ENVIRONMENT = true;

let root;
let seq;

function Probe({ snapshot, connected }) {
  useSpectatorSounds(snapshot, connected);
  return null;
}

// Only public fields: a spectator never receives a hand, hand counts, deal_stage or my_seat.
const table = {
  phase: "playing", round_no: 2, trump: "S", turn: 1, tricks_played: 4, trick: [], last_trick: null,
  tens: [[], []], koth: null, gs_declared: null, rounds: [], winner_team: null,
};
const snap = (state = {}, extra = {}) => {
  seq += 1;
  return { game_id: "g1", status: "active", state: { ...table, seq, ...state }, ...extra };
};
const show = (snapshot, connected = true) => act(async () => { root.render(<Probe snapshot={snapshot} connected={connected} />); });
const wait = (ms) => act(async () => { jest.advanceTimersByTime(ms); });
const clear = () => { sound.play.mockClear(); sound.chime.mockClear(); sound.stopAll.mockClear(); };
const played = () => [...sound.play.mock.calls.map(([key]) => key), ...sound.chime.mock.calls.map(([key]) => `chime:${key}`)].sort();

// Every sound of one change, from a starting snapshot to the next one.
async function change(from, to) {
  await show(null);
  clear();
  await show(snap(from));
  expect(played()).toEqual([]);
  await show(snap(to));
  await wait(6000);
  return played();
}
const trick = (winner, cards = ["2H", "3H", "4H", "5H"]) => ({
  tricks_played: 5, trick: [], last_trick: { winner, cards: cards.map((card, seat) => [seat, card]) },
});
const threeDown = { trick: [[0, "2H"], [1, "3H"], [2, "4H"]] };

beforeEach(() => {
  jest.useFakeTimers();
  window.matchMedia = undefined;
  seq = 10;
  clear();
  root = createRoot(document.createElement("div"));
});

afterEach(() => {
  act(() => root.unmount());
  jest.useRealTimers();
});

test("a new round plays the shuffle and deal; with reduced motion only the deal", async () => {
  const from = { phase: "round_over", rounds: [{ type: "normal" }] };
  const to = { phase: "trump_select", round_no: 3, trump: null, tricks_played: 0, rounds: [{ type: "normal" }] };
  expect(await change(from, to)).toEqual(["cut", "deal_rapid", "deck_place", "shuffle"]);
  window.matchMedia = () => ({ matches: true });
  expect(await change(from, to)).toEqual(["deal_rapid"]);
});

test("choosing trump plays the trump, flip and deal sounds once", async () => {
  expect(await change({ phase: "trump_select", trump: null, tricks_played: 0 }, { trump: "H", tricks_played: 0 }))
    .toEqual(["deal_rapid", "flip", "trump"]);
});

test.each([0, 1, 2, 3])("a card from seat %i sounds the same as any other", async (seat) => {
  expect(await change({}, { trick: [[seat, "KH"]] })).toEqual(["place", "slide"]);
  expect(sound.play.mock.calls).toEqual([["slide", { gain: 0.6 }], ["place", { delay: 230, minGap: 0 }]]);
});

test("the fourth card is heard, then the trick is collected", async () => {
  expect(await change(threeDown, trick(3))).toEqual(["collect", "place", "slide"]);
});

test("cards of the finished trick and the next one are all heard when they arrive together", async () => {
  expect(await change(threeDown, { ...trick(3), trick: [[3, "KH"]] }))
    .toEqual(["collect", "place", "place", "slide", "slide"]);
});

test.each([0, 1])("tens captured by team %i: ten, then the third or fourth", async (team) => {
  const tens = (n) => {
    const captured = ["10S", "10D", "10C", "10H"].slice(0, n);
    return team === 0 ? [captured, []] : [[], captured];
  };
  const win = trick(team, ["2H", "10H", "4H", "5H"]);
  expect(await change({ ...threeDown, tens: tens(0) }, { ...win, tens: tens(1) })).toEqual(["collect", "place", "slide", "ten"]);
  expect(await change({ ...threeDown, tens: tens(2) }, { ...win, tens: tens(3) })).toEqual(["collect", "place", "slide", "ten", "third_ten"]);
  expect(await change({ ...threeDown, tens: tens(3) }, { ...win, tens: tens(4) })).toEqual(["collect", "fourth_ten", "place", "slide", "ten"]);
});

test.each([0, 1])("Koth and Grand Slam decisions and declarations by team %i", async (team) => {
  expect(await change({}, { phase: "koth_decision" })).toEqual(["koth_available"]);
  expect(await change({ phase: "koth_decision" }, { koth: team })).toEqual(["koth_declared"]);
  expect(await change({}, { phase: "gs_decision" })).toEqual(["gs_available"]);
  expect(await change({ phase: "gs_decision" }, { gs_declared: team })).toEqual(["gs_declared"]);
});

test.each([0, 1])("round and match results sound the same when team %i wins", async (team) => {
  for (const [type, key] of [["normal", "normal_win"], ["koth", "koth_won"], ["grand_slam", "gs_won"]]) {
    const rounds = [{ type, winner_team: team }];
    expect(await change({}, { phase: "round_over", rounds })).toEqual([key]);
    expect(await change({}, { phase: "match_over", winner_team: team, rounds })).toEqual(["chime:victory", key]);
  }
  expect(await change({}, { phase: "match_over", winner_team: team })).toEqual(["chime:victory"]); // forfeit
});

test("a turn, a connection change and the viewer count make no sound", async () => {
  expect(await change({ turn: 1 }, { turn: 2 })).toEqual([]);
  const first = snap();
  await show(first);
  await show({ ...first, spectator_count: 9, players: [{ seat: 0, online: false }], turn_phase: "grace" });
  await wait(6000);
  expect(played()).toEqual([]);
});

test("a repeated or older update never repeats a sound, and one update may raise seq by several", async () => {
  await show(snap());
  seq += 3;
  const next = snap({ trick: [[1, "KH"]] });
  await show(next);
  expect(played()).toEqual(["place", "slide"]);
  await show({ ...next, state: { ...next.state } });
  await show({ ...next, state: { ...table, seq: next.state.seq - 2 } });
  await show({ ...next, state: { ...next.state } });
  await wait(6000);
  expect(played()).toEqual(["place", "slide"]);
});

test("joining after loading while offline never replays what already happened", async () => {
  await show(snap(), false);
  const old = snap({ trick: [[0, "2H"], [1, "3H"]] });
  await show(old, false);
  await show(old, true); // connected, but still showing the old snapshot
  await show(snap({ ...trick(1, ["2H", "10H", "4H", "5H"]), tens: [[], ["10H"]] }));
  await wait(6000);
  expect(played()).toEqual([]);
});

test("after a reconnect the first update is silent and later ones are heard", async () => {
  const before = snap();
  await show(before);
  await show(before, false);
  await show(before, true);
  const rounds = [{ type: "koth" }];
  await show(snap({ ...trick(2), phase: "round_over", rounds }));
  await wait(6000);
  expect(played()).toEqual([]);
  await show(snap({ phase: "trump_select", round_no: 3, trump: null, tricks_played: 0, rounds }));
  await wait(6000);
  expect(played()).toEqual(["cut", "deal_rapid", "deck_place", "shuffle"]);
});

test("missed tricks or rounds are skipped", async () => {
  expect(await change({}, { tricks_played: 6, last_trick: trick(1).last_trick, trick: [[1, "KH"]] })).toEqual([]);
  expect(await change({}, { round_no: 3, tricks_played: 2, trick: [[1, "KH"]], rounds: [{ type: "koth" }] })).toEqual([]);
  expect(await change({}, { round_no: 4, phase: "trump_select", trump: null, tricks_played: 0 })).toEqual([]);
});

test.each([
  ["access is removed", () => show(null)],
  ["the match is cancelled", () => show(snap({ phase: "cancelled" }, { status: "cancelled" }))],
  ["another match is opened", () => show(snap({ trick: [[0, "AS"]] }, { game_id: "g2" }))],
  ["the page is left", () => act(async () => { root.unmount(); })],
])("sounds stop when %s", async (_, leave) => {
  await show(snap(threeDown));
  await show(snap(trick(3)));
  clear();
  await leave();
  expect(sound.stopAll).toHaveBeenCalledTimes(1);
  await wait(6000);
  expect(played()).toEqual([]);
});

test("in React's development mode every sound still plays once", async () => {
  const strict = (snapshot) => act(async () => {
    root.render(<React.StrictMode><Probe snapshot={snapshot} connected /></React.StrictMode>);
  });
  await strict(snap(threeDown));
  await strict(snap(trick(3)));
  await wait(6000);
  expect(played()).toEqual(["collect", "place", "slide"]);
});
