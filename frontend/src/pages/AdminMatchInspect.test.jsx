import React, { act } from "react";
import { createRoot } from "react-dom/client";
import AdminMatchInspect, { inspectErrorMessage } from "./AdminMatchInspect";
import { AdminPrivateHands } from "@/components/admin/AdminPrivateHands";

jest.mock("react-router-dom", () => ({ Link: ({ to, children, ...props }) => <a href={to} {...props}>{children}</a> }));
jest.mock("@/context/AppContext", () => ({ useApp: () => global.__inspectContext }));
jest.mock("@/lib/api", () => ({
  errMsg: (e) => e?.message || "error", TEAM_NAME: ["Team A", "Team B"],
  cardRank: (card) => card.slice(0, -1), cardSuit: (card) => card.slice(-1), isRed: () => false,
  SUIT_SYMBOL: { S: "S", H: "H", D: "D", C: "C" },
}));
jest.mock("@/lib/games", () => ({ gameName: (type) => (type === "bidding" ? "Bidding" : "Dehla Pakad") }));
jest.mock("@/components/admin/PageHeader", () => ({
  PageHeader: ({ title, description, actions }) => <header><h1>{title}</h1><p>{description}</p>{actions}</header>,
}));

global.IS_REACT_ACT_ENVIRONMENT = true;

let root;
let container;
const tid = (id) => container.querySelector(`[data-testid="${id}"]`);

beforeEach(() => {
  jest.useFakeTimers();
  container = document.createElement("div");
  document.body.appendChild(container);
  root = createRoot(container);
});

afterEach(() => {
  act(() => root.unmount());
  container.remove();
  jest.useRealTimers();
});

const VIEW = {
  game_id: "g1", room_code: "ROOM01", game_type: "dehla_pakad", status: "active", is_public: false, spectators_enabled: false,
  stake: { name: "Chai", entry: 100 }, created_at: "2026-12-01T10:00:00Z", turn_duration: 30,
  turn_deadline: new Date(Date.now() + 12000).toISOString(), turn_phase: "normal", turn_seat: 1,
  server_time: new Date().toISOString(), last_action_at: "2026-12-01T10:05:00Z", next_round_at: null,
  players: [0, 1, 2, 3].map((seat) => ({ seat, team: seat % 2, display_name: `P${seat}`, is_bot: seat === 3,
    online: seat !== 2, cards_left: 13 - seat })),
  state: { phase: "playing", round_no: 2, target: 7, scores: [3, 1], tricks_won: [4, 2], tens_count: [1, 0], trump: "H",
    trick: [[0, "AS"]], last_trick: null },
  spectators: { ordinary: 2, admins: [{ display_name: "Ops" }] },
  voice: { participants: [{ display_name: "Ops", role: "spectator", administrator: true, muted: true, speaking: false }],
    total: 10, player_places: 6, spectator_places: 2, admin_places: 2, max_admins: 2, absolute_limit: 10 },
  events: [{ type: "play", seat: 0, at: "2026-12-01T10:05:00Z", data: { card: "AS" } }],
};

async function open(view = VIEW, me = { permissions: ["admin:spectate"] }) {
  const api = { get: jest.fn().mockResolvedValue({ data: view }) };
  global.__inspectContext = { api, me };
  await act(async () => { root.render(<AdminMatchInspect gameId="g1" />); });
  return api;
}

test("the inspection shows teams, cards left, connection, turn and timer, spectators and voice; nothing else", async () => {
  const api = await open();
  expect(api.get).toHaveBeenCalledWith("/admin/matches/g1/inspect");
  expect(tid("inspect-team-0").textContent).toContain("P0");
  expect(tid("inspect-team-0").textContent).toContain("P2");
  expect(tid("inspect-team-1").textContent).toContain("P1");
  expect(tid("inspect-cards-left-2").textContent).toBe("11 cards");
  expect(tid("inspect-player-2").querySelector('[aria-label="disconnected"]')).not.toBeNull();
  expect(tid("inspect-turn").textContent).toMatch(/P1 · 1[12]s/);
  expect(tid("inspect-score").textContent).toContain("3 – 1");
  expect(tid("inspect-spectators").textContent).toContain("2 spectators");
  expect(tid("inspect-spectators").textContent).toContain("spectators off in this room");
  expect(tid("inspect-spectators").textContent).toContain("Ops");
  expect(tid("inspect-voice").textContent).toContain("Administrator");
  expect(tid("inspect-voice").textContent).toContain("10 voice places: 6 players · 2 spectators · 2 administrators");
  expect(tid("inspect-events").textContent).toContain("play · P0 · AS");
  // Read only: no control that acts on the match.
  const buttons = [...container.querySelectorAll("button")].map((b) => b.textContent.trim());
  expect(buttons).toEqual(["Refresh"]);
});

test("it refreshes every five seconds", async () => {
  const api = await open();
  await act(async () => { jest.advanceTimersByTime(5000); });
  expect(api.get).toHaveBeenCalledTimes(2);
});

// Regression (Phase 2 manual check): a backend without the inspection route answered 404, and the page
// said "This match is not live, or you play in it" for a live match the Super Admin did not play in.
describe("each refusal has its own message", () => {
  const refused = (status, detail) => ({ response: { status, data: detail === undefined ? {} : { detail } } });
  test.each([
    ["match not live", refused(404, { code: "match_not_live", message: "This match is no longer in progress." }), "This match is no longer in progress."],
    ["seated administrator", refused(403, { code: "seated_administrator", message: "You play in this match, so you cannot supervise it." }), "You play in this match, so you cannot supervise it."],
    ["missing permission", refused(403, "Not allowed"), "Your role does not allow match inspection."],
    ["route missing (older backend)", refused(404, "Not Found"), "The server does not offer match inspection. It may be running an older version: restart or update the backend."],
    ["expired session", refused(401, "Unauthorized"), "Your session has expired. Sign in again."],
    ["server error", refused(500, "Internal Server Error"), "Unexpected server error (500). Try again; if it continues, check the server logs."],
    ["no connection", new Error("Network Error"), "The server could not be reached. Check your connection and try again."],
  ])("%s", async (_name, failure, message) => {
    expect(inspectErrorMessage(failure)).toBe(message);
    global.__inspectContext = { api: { get: jest.fn().mockRejectedValue(failure) }, me: {} };
    await act(async () => { root.render(<AdminMatchInspect gameId="g1" />); });
    expect(tid("inspect-error").textContent).toBe(message);
  });

  test.each([["dehla_pakad", 4], ["bidding", 6]])("a %s match opened from Live matches loads with its own id", async (gameType, seats) => {
    const view = { ...VIEW, game_id: "live-123", game_type: gameType,
      players: Array.from({ length: seats }, (_, seat) => ({ seat, team: seat % 2, display_name: `S${seat}`, online: true, cards_left: 8 })) };
    const api = { get: jest.fn().mockResolvedValue({ data: view }) };
    global.__inspectContext = { api, me: {} };
    await act(async () => { root.render(<AdminMatchInspect gameId="live-123" />); });
    expect(api.get).toHaveBeenCalledWith("/admin/matches/live-123/inspect");
    expect(tid("inspect-error")).toBeNull();
    expect(container.querySelectorAll('[data-testid^="inspect-player-"]')).toHaveLength(seats);
  });
});

test("bidding: six seats, contract and the seats sitting out of Hath Band", async () => {
  const view = { ...VIEW, game_type: "bidding",
    players: [0, 1, 2, 3, 4, 5].map((seat) => ({ seat, team: seat % 2, display_name: `B${seat}`, online: true, cards_left: 8 })),
    state: { ...VIEW.state, trump: null, hath_band: true, contract: "hath_band", bidder: 0, active_seats: [0, 1, 3, 5] } };
  await open(view);
  expect(tid("inspect-team-0").querySelectorAll("li")).toHaveLength(3);
  expect(container.textContent).toContain("None (Hath Band)");
  expect(tid("inspect-player-2").className).toContain("opacity-55");
});

test("private hands are grouped by team, and Hath Band seats sitting out are marked", () => {
  const onHide = jest.fn();
  const players = [0, 1, 2, 3, 4, 5].map((seat) => ({ seat, team: seat % 2, display_name: `B${seat}` }));
  const data = { round_no: 1, phase: "playing", active_seats: [0, 1, 3, 5],
    hands: players.map(({ seat }) => ({ seat, cards: seat === 4 ? [] : ["AS", "KD"] })) };
  act(() => { root.render(<AdminPrivateHands data={data} players={players} bidding onHide={onHide} />); });
  expect(tid("admin-hands-team-0").querySelectorAll("li")).toHaveLength(3);
  expect(tid("admin-hand-seat-2").textContent).toContain("sitting out (Hath Band)");
  expect(tid("admin-hand-seat-1").textContent).not.toContain("sitting out");
  expect(tid("admin-hand-seat-4").textContent).toContain("No cards");
  expect(tid("admin-card-0-AS")).not.toBeNull();
  act(() => tid("admin-hide-cards-panel").click());
  expect(onHide).toHaveBeenCalled();
});

test("administrator presence stays visible on the inspection page", async () => {
  await open({ ...VIEW, spectators: { ordinary: 0, admins: [{ display_name: "Ops" }, { display_name: "Boss" }] } });
  expect(tid("inspect-spectators").textContent).toContain("Ops");
  expect(tid("inspect-spectators").textContent).toContain("Boss");
  expect(tid("inspect-spectators").textContent).toContain("0 spectators");
});
