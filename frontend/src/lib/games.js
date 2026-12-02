// The card games on this platform, as the client shows them. The server decides which games may be played
// (GET /api/games); this file only describes them.

export const DEHLA_PAKAD = "dehla_pakad";
export const BIDDING = "bidding";
// Every game this client can show. Sent when joining by invite code, because a code does not say which
// game its room is for.
export const SUPPORTED_GAME_TYPES = [DEHLA_PAKAD, BIDDING];

export const GAME_META = {
  [DEHLA_PAKAD]: {
    name: "Dehla Pakad",
    seats: 4,
    tagline: "Capture the tens",
    summary: "Four players, two teams of two. Capture the four tens, chase Koth and go for 13 Mann.",
    defaultTarget: 7,
  },
  [BIDDING]: {
    name: "Bidding",
    seats: 6,
    tagline: "Bid, call trump, take tricks",
    summary: "Six players, two teams of three. Eight cards each: bid for the contract, call trump when you can't follow, and win the tricks you promised.",
    defaultTarget: 30,
  },
};

export const BIDDING_TARGETS = { min: 30, max: 54, presets: [30, 36, 42, 48, 54] };

export const gameTypeOf = (value) => value?.game_type || DEHLA_PAKAD;
export const gameName = (type) => GAME_META[type]?.name || "Card game";

// The game of a match, remembered for this tab so the table route can open the right table at once.
const KEY = "dp.gameType.";
export function rememberGameType(gameId, type) {
  try { if (gameId && type) window.sessionStorage.setItem(KEY + gameId, type); } catch { /* storage unavailable */ }
}
export function knownGameType(gameId) {
  try { return gameId ? window.sessionStorage.getItem(KEY + gameId) : null; } catch { return null; }
}
