import React, { act } from "react";
import { createRoot } from "react-dom/client";
import { actingSeat, briefName, leadOf, BiddingHud, BiddingTrick, BiddingSeat, BidPanel, HathBandBanner, lastBidOf, nameForms, seatName, shortName, timerSeconds, TrumpChooser } from "./BiddingParts";

jest.mock("react-router-dom", () => {
  const ReactModule = jest.requireActual("react");
  return { Link: ({ to, children, ...props }) => ReactModule.createElement("a", { ...props, href: to }, children) };
});
jest.mock("framer-motion", () => {
  const ReactModule = jest.requireActual("react");
  const element = (tag) => ReactModule.forwardRef(({ initial, animate, exit, transition, ...props }, ref) =>
    ReactModule.createElement(tag, { ...props, ref }));
  return { motion: { div: element("div"), span: element("span") }, AnimatePresence: ({ children }) => children };
});
jest.mock("@/components/PlayingCard", () => ({ PlayingCard: ({ card, testId }) => <span data-testid={testId}>{card}</span>, CardBack: () => <span /> }));
jest.mock("@/components/PlayerAvatar", () => ({ PlayerAvatar: ({ user }) => <span>{user.username} avatar</span> }));
jest.mock("@/components/game/Effects", () => ({ Burst: () => null }));
jest.mock("@/components/game/TurnTimer", () => ({ TurnTimer: () => <span data-testid="turn-timer" /> }));
jest.mock("@/lib/sound", () => ({ sound: { play: jest.fn(), chime: jest.fn(), stopAll: jest.fn() } }));
jest.mock("@/lib/api", () => ({
  SUIT_SYMBOL: { S: "♠", H: "♥", D: "♦", C: "♣" },
  SUIT_NAME: { S: "Spades", H: "Hearts", D: "Diamonds", C: "Clubs" },
  TEAM_NAME: ["Team A", "Team B"],
  isRed: (suit) => suit === "H" || suit === "D",
  cardSuit: (card) => card.slice(-1),
}));

global.IS_REACT_ACT_ENVIRONMENT = true;

let root;
let container;
beforeEach(() => { container = document.createElement("div"); document.body.appendChild(container); root = createRoot(container); });
afterEach(() => { act(() => root.unmount()); container.remove(); });
const render = async (node) => { await act(async () => root.render(node)); };
const $ = (id) => container.querySelector(`[data-testid="${id}"]`);
const click = async (id) => { await act(async () => { $(id).dispatchEvent(new MouseEvent("click", { bubbles: true })); }); };

const players = [0, 1, 2, 3, 4, 5].map((seat) => ({ seat, team: seat % 2, username: `P${seat}`, online: true, user_id: `u${seat}` }));
const base = {
  phase: "bidding", round_no: 1, dealer: 5, target: 30, scores: [0, 0], my_seat: 0, hand: [], hand_counts: [8, 8, 8, 8, 8, 8],
  bids: [], bid_turn: 0, high_bid: 5, high_bidder: 5, bidder: null, contract: null, hath_band: false, active_seats: [0, 1, 2, 3, 4, 5],
  trump: null, trump_caller: null, turn: null, trick: [], last_trick: null, tricks_played: 0, tricks_won: [0, 0], legal: [],
  can_call_trump: false, can_bid: [6, 7, 8], result: null, rounds: [], winner_team: null, forfeited_by: null, seq: 1,
};

test("who acts and how long: bids and trump choice have 15 seconds, cards the host's timer", () => {
  expect(actingSeat(base, "normal")).toBe(0);
  expect(actingSeat(base, "dealing")).toBeNull();
  expect(actingSeat({ ...base, phase: "trump_choice", bidder: 3 }, "normal")).toBe(3);
  expect(actingSeat({ ...base, phase: "playing", turn: 4 }, "grace")).toBe(4);
  expect(actingSeat({ ...base, phase: "round_over" }, "normal")).toBeNull();
  expect(timerSeconds(base, 45)).toBe(15);
  expect(timerSeconds({ ...base, phase: "playing" }, 45)).toBe(45);
  expect(lastBidOf({ ...base, bids: [{ seat: 1, bid: 6 }, { seat: 2, bid: null }] }, 2)).toBe("pass");
});

test("a bid is confirmed before it is sent; lower bids are not offered", async () => {
  const onBid = jest.fn();
  const st = { ...base, high_bid: 6, high_bidder: 1, bids: [{ seat: 1, bid: 6 }], can_bid: [7, 8] };
  await render(<BidPanel st={st} players={players} onBid={onBid} onSkip={jest.fn()} pending={false} timer={null} />);
  expect($("bid-option-6").disabled).toBe(true);
  expect($("bid-current").textContent).toContain("P1");
  await click("bid-option-7");
  expect(onBid).not.toHaveBeenCalled();
  expect($("bid-confirm").textContent).toContain("must win 7");
  await click("bid-confirm-btn");
  expect(onBid).toHaveBeenCalledWith(7);
});

test("bidding 8 explains Hath Band; the dealer may pass and keep the automatic 5", async () => {
  const onSkip = jest.fn();
  await render(<BidPanel st={{ ...base, my_seat: 5, bid_turn: 5 }} players={players} onBid={jest.fn()} onSkip={onSkip} pending={false} timer={null} />);
  expect($("bid-skip-btn").textContent).toContain("keep the dealer's 5");
  await click("bid-option-8");
  expect($("bid-confirm").textContent).toContain("Hath Band");
  await click("bid-confirm-back");
  await click("bid-skip-btn");
  expect(onSkip).toHaveBeenCalled();
});

test("the bidder picks any of the four suits", async () => {
  const onPick = jest.fn();
  await render(<TrumpChooser onPick={onPick} pending={false} timer={null} caller="P2" />);
  await click("trump-option-D");
  expect(onPick).toHaveBeenCalledWith("D");
  expect(container.querySelectorAll('[data-testid^="trump-option-"]')).toHaveLength(4);
});

test("seats show teammates and opponents, bids, the bidder and the two Hath Band teammates sitting out", async () => {
  const st = { ...base, phase: "playing", bidder: 2, contract: 8, hath_band: true, active_seats: [1, 2, 3, 5], turn: 2, bids: [{ seat: 2, bid: 8 }] };
  await render(<>{players.map((p) => <BiddingSeat key={p.seat} player={p} st={st} mySeat={0} acting={2} />)}</>);
  expect($("seat-relation-0").textContent).toBe("You");
  expect($("seat-relation-2").textContent).toBe("Teammate");
  expect($("seat-relation-1").textContent).toBe("Opponent");
  expect($("seat-bidder-2").textContent).toContain("Hath Band");
  expect($("player-seat-0").dataset.sittingOut).toBe("true");
  expect($("player-seat-4").dataset.sittingOut).toBe("true");
  expect($("seat-sitting-out-4")).not.toBeNull();
  expect($("player-seat-1").dataset.sittingOut).toBeUndefined();
  await render(<HathBandBanner st={st} players={players} mySeat={0} />);
  expect($("hath-band-banner").textContent).toContain("P2 plays alone");
  expect($("sitting-out-note")).not.toBeNull();
});

test("the header shows scores, target, contract, trump and tricks", async () => {
  const st = { ...base, phase: "playing", bidder: 3, contract: 7, trump: "H", scores: [12, 20], tricks_won: [2, 3], tricks_played: 5 };
  await render(<BiddingHud st={st} players={players} roomCode="ROOM X" connected left={null} right={null} />);
  expect($("score-a").textContent).toBe("12");
  expect($("score-b").textContent).toBe("20");
  expect($("tricks-b").textContent).toContain("3");
  expect($("contract-badge").textContent).toBe("Bid 7 · P3");
  expect($("trump-badge").textContent).toContain("Hearts");
  expect($("round-info").textContent).toContain("Target Lead 30");
  expect($("lead-text").textContent).toBe("Team B leads by 8");
  expect($("lead-target").textContent).toBe("Target Lead 30");
  expect($("team-score-b").dataset.leading).toBe("true");
  expect($("team-score-a").dataset.leading).toBeUndefined();
  expect($("leading-b")).not.toBeNull();
});

test("the one-line landscape header keeps the scores, lead, contract, trump and tricks", async () => {
  const st = { ...base, phase: "playing", bidder: 3, contract: 7, trump: "H", scores: [12, 20], tricks_won: [2, 3], tricks_played: 5 };
  await render(<BiddingHud st={st} players={players} roomCode="ROOM X" connected tiny left={null} right={null} />);
  expect($("match-scoreboard").dataset.density).toBe("tiny");
  // No room for the leading chip in one line: the centre badge says who leads.
  expect($("leading-b")).toBeNull();
  expect($("bidding-b").textContent).toBe("Bidding");
  expect($("team-score-b").dataset.leading).toBe("true");
  expect($("score-a").textContent).toBe("12");
  expect($("score-b").textContent).toBe("20");
  expect($("tricks-b").textContent).toContain("3");
  expect($("lead-text").textContent).toBe("Team B leads by 8");
  expect($("lead-target").textContent).toBe("Target Lead 30");
  expect($("contract-badge").textContent).toBe("Bid 7 · P3");
  expect($("trump-badge").textContent).toContain("Hearts");
  expect($("round-info").textContent).toBe("R1 · T5/8");
});

test("the lead is the difference between the scores, and level scores have no lead", async () => {
  expect(leadOf([30, 12])).toEqual({ team: 0, lead: 18 });
  expect(leadOf([45, 79])).toEqual({ team: 1, lead: 34 });
  expect(leadOf([50, 50])).toEqual({ team: null, lead: 0 });
  await render(<BiddingHud st={{ ...base, scores: [50, 50] }} players={players} roomCode="ROOM X" connected left={null} right={null} />);
  expect($("lead-text").textContent).toBe("Level · no lead");
  expect($("lead-badge").dataset.leadingTeam).toBe("none");
  expect(container.querySelector('[data-leading="true"]')).toBeNull();
});

test("six empty frames line up with the seats, and each played card sits in its player's frame", async () => {
  await render(<BiddingTrick cards={[]} mySeat={2} winner={null} />);
  const slots = [...container.querySelectorAll('[data-testid^="trick-card-slot-"]')];
  expect(slots).toHaveLength(6);
  expect($("trick-card-slot-2").dataset.rel).toBe("0"); // the viewer's frame is at the bottom
  expect($("trick-card-slot-3").dataset.rel).toBe("1");
  expect($("trick-card-slot-1").dataset.rel).toBe("5");
  expect(container.querySelector('[data-testid^="trick-card-"]:not([data-testid^="trick-card-slot"])')).toBeNull();

  await render(<BiddingTrick cards={[[4, "AS"], [2, "KH"]]} mySeat={2} winner={null} />);
  expect($("trick-card-slot-4").querySelector('[data-testid="trick-card-4"]').textContent).toBe("AS");
  expect($("trick-card-slot-2").querySelector('[data-testid="trick-card-2"]').textContent).toBe("KH");
  expect($("trick-card-slot-0").querySelector('[data-testid="trick-card-0"]')).toBeNull();

  await render(<BiddingTrick cards={[]} mySeat={2} winner={null} />);
  expect(container.querySelectorAll('[data-testid^="trick-card-slot-"]')).toHaveLength(6); // frames stay after collection
});

test("the two Hath Band teammates sitting out have dimmed frames", async () => {
  await render(<BiddingTrick cards={[]} mySeat={0} winner={null} inactiveSeats={[0, 4]} />);
  expect($("trick-card-slot-0").dataset.inactive).toBe("true");
  expect($("trick-card-slot-4").dataset.inactive).toBe("true");
  expect($("trick-card-slot-2").dataset.inactive).toBeUndefined();
});

test("long names have shorter forms; short names are left alone", () => {
  expect(shortName("Mohammed Towfeeq Ahmad")).toBe("Mohammed A.");
  expect(shortName("Rohan")).toBe("Rohan");
  expect(nameForms("Mohammed Towfeeq Ahmad")).toEqual(["Mohammed Towfeeq Ahmad", "Mohammed A.", "Mohammed"]);
  expect(nameForms("Priya")).toEqual(["Priya"]);
  expect(briefName("Priya Sharma")).toBe("Priya Sharma");
  expect(briefName("Abdul Rahman bin Khalid Al-Farsi")).toBe("Abdul A.");
  expect(briefName("SuperLongUsername20c")).toBe("SuperLongUser…");
  const players = [{ seat: 0, username: "abdul_r", display_name: "Abdul Rahman bin Khalid Al-Farsi" }];
  expect(seatName(players, 0)).toBe("Abdul A.");
  expect(seatName(players, 3)).toBe("Seat 4");
});

test("the suit led shows in the middle of the table, from the current trick only", async () => {
  await render(<BiddingTrick cards={[[4, "AS"], [2, "KH"]]} mySeat={2} winner={null} />);
  expect($("current-suit-symbol").textContent).toBe("♠");
  expect($("current-suit-symbol").getAttribute("aria-label")).toBe("Current suit ♠");
  await render(<BiddingTrick cards={[[1, "9D"]]} mySeat={0} winner={null} />);
  expect($("current-suit-symbol").textContent).toBe("♦");
  // no trick yet, or the finished trick flashing before it is cleared: no symbol
  await render(<BiddingTrick cards={[]} mySeat={0} winner={null} />);
  expect($("current-suit-indicator")).toBeNull();
  await render(<BiddingTrick cards={[[1, "9D"], [2, "AD"]]} currentTrick={[]} mySeat={0} winner={2} />);
  expect($("current-suit-indicator")).toBeNull();
});
