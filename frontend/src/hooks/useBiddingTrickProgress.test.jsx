import React, { act } from "react";
import { createRoot } from "react-dom/client";
import { requiredTricks, useBiddingTrickProgress, PROGRESS_PULSE_MS, PROGRESS_COMPLETE_MS } from "./useBiddingTrickProgress";
import { TRICK_ARRIVE_MS } from "./useTableEffects";

jest.mock("@/lib/sound", () => ({ sound: { play: jest.fn(), chime: jest.fn(), stopAll: jest.fn() } }));
jest.mock("@/lib/api", () => ({
  cardRank: (c) => c.slice(0, -1),
  SUIT_NAME: { S: "Spades", H: "Hearts", D: "Diamonds", C: "Clubs" },
  TEAM_NAME: ["Team A", "Team B"],
}));

global.IS_REACT_ACT_ENVIRONMENT = true;

let root;
let container;
let out;
function Probe({ st }) { out = useBiddingTrickProgress(st); return null; }
const show = async (st) => { await act(async () => { root.render(<Probe st={st} />); }); };
const wait = async (ms) => { await act(async () => { jest.advanceTimersByTime(ms); }); };

// Bid 7 by seat 1, so Team B needs 7 and Team A needs 2.
const st = (won, extra = {}) => ({
  phase: "playing", round_no: 2, bidder: 1, contract: 7, hath_band: false,
  tricks_won: won, tricks_played: won[0] + won[1], ...extra,
});

beforeEach(() => {
  jest.useFakeTimers();
  window.matchMedia = jest.fn(() => ({ matches: false }));
  container = document.createElement("div");
  root = createRoot(container);
});
afterEach(async () => {
  await act(async () => { root.unmount(); });
  jest.useRealTimers();
  delete window.matchMedia;
});

describe("requiredTricks", () => {
  it("is empty until the bidding is over", () => {
    expect(requiredTricks(null)).toBeNull();
    expect(requiredTricks({ phase: "bidding", bidder: null, contract: null })).toBeNull();
  });

  it("gives the bidding team its bid and the other team the rest plus one", () => {
    expect(requiredTricks({ phase: "playing", bidder: 1, contract: 5 })).toEqual([4, 5]);
    expect(requiredTricks({ phase: "playing", bidder: 0, contract: 6 })).toEqual([6, 3]);
    expect(requiredTricks({ phase: "playing", bidder: 3, contract: 7 })).toEqual([2, 7]);
    expect(requiredTricks({ phase: "playing", bidder: 2, contract: 8, hath_band: true })).toEqual([8, 1]);
  });
});

describe("useBiddingTrickProgress", () => {
  it("shows the server's numbers at once on first load, with nothing pending", async () => {
    await show(st([1, 3]));
    expect(out).toEqual({ shown: [1, 3], pulse: null, pending: false });
  });

  it("holds a newly won trick until the cards reach the winner, then pulses that team only", async () => {
    await show(st([1, 3]));
    await show(st([1, 4]));
    expect(out.shown).toEqual([1, 3]);
    expect(out.pending).toBe(true);
    await wait(TRICK_ARRIVE_MS);
    expect(out.shown).toEqual([1, 4]);
    expect(out.pending).toBe(false);
    expect(out.pulse).toMatchObject({ team: 1, complete: false });
    await wait(PROGRESS_PULSE_MS);
    expect(out.pulse).toBeNull();
  });

  it("marks the trick that reaches a team's target as complete", async () => {
    await show(st([1, 6]));
    await show(st([1, 7], { phase: "round_over" }));
    expect(out.pending).toBe(true);
    await wait(TRICK_ARRIVE_MS);
    expect(out.pulse).toMatchObject({ team: 1, complete: true });
    await wait(PROGRESS_COMPLETE_MS);
    expect(out.pulse).toBeNull();
  });

  it("ignores duplicate updates of the same state", async () => {
    await show(st([1, 4]));
    await show(st([1, 5]));
    await wait(TRICK_ARRIVE_MS + PROGRESS_PULSE_MS);
    await show(st([1, 5]));
    expect(out).toEqual({ shown: [1, 5], pulse: null, pending: false });
  });

  it("snaps without animation when tricks were skipped (reconnect) or a new round starts", async () => {
    await show(st([1, 3]));
    await show(st([2, 5]));
    expect(out).toEqual({ shown: [2, 5], pulse: null, pending: false });
    await show({ phase: "bidding", round_no: 3, bidder: null, contract: null, tricks_won: [0, 0], tricks_played: 0 });
    expect(out).toEqual({ shown: [0, 0], pulse: null, pending: false });
  });

  it("does not animate when the player prefers reduced motion", async () => {
    window.matchMedia = jest.fn(() => ({ matches: true }));
    await show(st([1, 3]));
    await show(st([1, 4]));
    expect(out).toEqual({ shown: [1, 4], pulse: null, pending: false });
  });
});
