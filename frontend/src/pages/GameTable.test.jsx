import React, { act } from "react";
import { createRoot } from "react-dom/client";
import { PhaseLayer, tableTrick, turnState, useLastTrickFlash } from "./GameTable";

// GameTable pulls in the router, app context, sockets and Clerk; only its small helpers are tested here.
jest.mock("react-router-dom", () => ({ useNavigate: () => () => {}, useParams: () => ({}) }));
jest.mock("@/components/ui/dropdown-menu", () => ({ DropdownMenu: () => null, DropdownMenuContent: () => null, DropdownMenuItem: () => null, DropdownMenuSeparator: () => null, DropdownMenuTrigger: () => null }));
jest.mock("@/components/ui/alert-dialog", () => ({ AlertDialog: () => null, AlertDialogAction: () => null, AlertDialogCancel: () => null, AlertDialogContent: () => null, AlertDialogDescription: () => null, AlertDialogFooter: () => null, AlertDialogHeader: () => null, AlertDialogTitle: () => null }));
jest.mock("@/components/ui/sheet", () => ({ Sheet: () => null, SheetContent: () => null, SheetHeader: () => null, SheetTitle: () => null }));
jest.mock("@/context/AppContext", () => ({ useApp: () => ({}), useSocketEvent: () => {} }));
jest.mock("@/lib/api", () => ({ errMsg: () => "", REASON_LABEL: {}, TEAM_NAME: ["Team A", "Team B"], VICTORY_LABEL: {} }));
jest.mock("@/components/voice/VoicePanel", () => ({ VoicePanel: () => null }));
jest.mock("@/components/Chat", () => ({ ChatPanel: () => null, ReactionBar: () => null }));
jest.mock("@/components/game/TableLayout", () => ({ Hud: () => null, SeatPanel: () => null, TrickSlots: () => null, FanHand: () => null }));
jest.mock("@/components/game/Effects", () => ({ DealLayer: () => null, TenFlights: () => null, TrickWinBurst: () => null, Announcement: () => null }));
jest.mock("@/components/game/Overlays", () => ({ Banner: () => null, TrumpSelector: () => <div data-testid="trump-selector" />, KothPrompt: () => <div data-testid="koth-prompt" />, GrandSlamPrompt: () => <div data-testid="gs-prompt" />, MatchOver: () => null }));
jest.mock("@/components/game/RoundResultScreen", () => ({ RoundResultScreen: () => <div data-testid="round-result" /> }));
jest.mock("@/components/PlayingCard", () => ({ PlayingCard: () => null }));
jest.mock("@/components/SoundSettings", () => ({ SoundSettings: () => null }));
jest.mock("@/hooks/useTableEffects", () => ({ useTableEffects: () => ({}) }));
jest.mock("@/hooks/useGameSync", () => ({ useGameSync: () => {} }));
jest.mock("@/hooks/useTableDensity", () => ({ useTableDensity: () => ({ density: "regular", narrow: false }) }));
jest.mock("@/lib/sound", () => ({ sound: { play: jest.fn() } }));

global.IS_REACT_ACT_ENVIRONMENT = true;

const st = (over = {}) => ({ my_seat: 0, phase: "playing", hand: ["AS", "KH", "9D"], trick: [[3, "QS"]], tricks_played: 4, last_trick: null, ...over });

describe("tableTrick (instant card play)", () => {
  test("your tapped card joins the current trick straight away, before the server confirms it", () => {
    const r = tableTrick(st(), "AS", null);
    expect(r.mine).toBe("AS");
    expect(r.trickCards).toEqual([[3, "QS"], [0, "AS"]]);
    expect(r.winner).toBeNull();
  });

  test("once the server's state no longer has it in your hand, the server's trick is shown as is", () => {
    const confirmed = st({ hand: ["KH", "9D"], trick: [[3, "QS"], [0, "AS"]] });
    expect(tableTrick(confirmed, "AS", null)).toEqual({ mine: null, trickCards: [[3, "QS"], [0, "AS"]], winner: null });
  });

  test("leading while the previous trick is still flashed shows only your card, with no winner highlight", () => {
    const flash = { cards: [[0, "2S"], [1, "3S"], [2, "4S"], [3, "5S"]], winner: 3 };
    const r = tableTrick(st({ trick: [] }), "AS", flash);
    expect(r.trickCards).toEqual([[0, "AS"]]);
    expect(r.winner).toBeNull();
  });

  test("without a tapped card the finished trick is flashed with its winner", () => {
    const flash = { cards: [[0, "2S"], [1, "3S"], [2, "4S"], [3, "5S"]], winner: 3 };
    expect(tableTrick(st({ trick: [] }), null, flash)).toEqual({ mine: null, trickCards: flash.cards, winner: 3 });
  });

  test("outside play (e.g. trump selection) a tapped card is never shown", () => {
    expect(tableTrick(st({ phase: "trump_select" }), "AS", null).mine).toBeNull();
  });
});

describe("turnState", () => {
  test("while the server waits for the deal it is nobody's turn, and the server's state is not changed", () => {
    const g = { turn_phase: "dealing", state: st({ turn: 0 }) };
    expect(turnState(g)).toEqual({ ...g.state, turn: null });
    expect(g.state.turn).toBe(0);
  });

  test.each(["normal", "grace", null, undefined])("otherwise (turn phase %s) the state is used as it is", (turn_phase) => {
    const g = { turn_phase, state: st({ turn: 0 }) };
    expect(turnState(g)).toBe(g.state);
  });
});

describe("useLastTrickFlash", () => {
  let root;
  let container;
  const seen = [];
  function Probe({ state }) {
    seen.push(useLastTrickFlash(state));
    return null;
  }

  beforeEach(() => {
    jest.useFakeTimers();
    seen.length = 0;
    container = document.createElement("div");
    root = createRoot(container);
  });
  afterEach(() => {
    act(() => root.unmount());
    jest.useRealTimers();
  });

  test("the finished trick is shown from the very first render after it completes, then cleared", async () => {
    const lastTrick = { cards: [[0, "2S"], [1, "3S"], [2, "4S"], [3, "5S"]], winner: 3 };
    await act(async () => { root.render(<Probe state={st({ tricks_played: 4 })} />); });
    seen.length = 0;
    await act(async () => { root.render(<Probe state={st({ tricks_played: 5, trick: [], last_trick: lastTrick })} />); });
    // Every render after the trick completes shows it — no empty frame between.
    expect(seen.length).toBeGreaterThan(0);
    seen.forEach((f) => expect(f).toEqual(lastTrick));
    await act(async () => { jest.advanceTimersByTime(1500); });
    expect(seen[seen.length - 1]).toBeNull();
  });
});


describe("PhaseLayer while paused (Phase 2B)", () => {
  let root;
  let container;
  beforeEach(() => {
    container = document.createElement("div");
    document.body.appendChild(container);
    root = createRoot(container);
  });
  afterEach(() => {
    act(() => root.unmount());
    container.remove();
  });
  const g = { players: [], next_round_at: null };
  const render = (st, paused, center = false) => act(() => {
    root.render(<PhaseLayer g={g} st={st} act={() => {}} nameOf={() => ""} dealing={false} center={center} paused={paused} />);
  });
  const $ = (id) => container.querySelector(`[data-testid="${id}"]`);

  test("between rounds the pause notice is drawn above the round result, also during the resume countdown", () => {
    render(st({ phase: "round_over" }), { source: "administrator", sources: ["admin"], reason: "Checking a report" });
    expect($("round-result")).not.toBeNull();
    expect($("paused-overlay").className).toContain("z-[60]");
    expect($("round-result").compareDocumentPosition($("paused-overlay")) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    render(st({ phase: "round_over" }), { sources: [], resuming: true, resume_at: new Date(Date.now() + 3000).toISOString() });
    expect($("paused-countdown")).not.toBeNull();
    render(st({ phase: "round_over" }), null);
    expect($("paused-overlay")).toBeNull();
  });

  test("the trump, Koth and Grand Slam prompts give way to the pause notice", () => {
    render(st({ phase: "trump_select", trump_selector: 0 }), { sources: ["admin"] }, true);
    expect($("trump-selector")).toBeNull();
    render(st({ phase: "trump_select", trump_selector: 0 }), null, true);
    expect($("trump-selector")).not.toBeNull();
    render(st({ phase: "koth_decision", koth_decision: 0 }), { sources: ["maintenance"] });
    expect($("koth-prompt")).toBeNull();
    render(st({ phase: "gs_decision", gs_eligible: 0 }), { sources: ["admin"] });
    expect($("gs-prompt")).toBeNull();
    render(st({ phase: "gs_decision", gs_eligible: 0 }), null);
    expect($("gs-prompt")).not.toBeNull();
  });
});
