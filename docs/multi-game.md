# Multiple games on one platform

The platform runs more than one card game. Accounts, profiles, coins, XP, medals, leagues, friends,
notifications, chat, voice, spectating, the admin panel and crash-safe settlement are shared. Each game has
its own rules, rooms, matchmaking queues, bots, statistics, achievements and leaderboards.

Code: `backend/game_types/__init__.py` (the registry), `backend/game_types/base.py` (the interface between
the shared match service and a game's rules), `backend/game_types/dehla_pakad.py` (Dehla Pakad's adapter over
`engine.py` and `bots.py`) and `backend/game_types/bidding/` (Bidding's engine, bots and adapter). Rules of the
second game: `docs/bidding-rules.md`.

## Games

| Game | `game_type` | Seats | Winners | Public target | State in this release |
|---|---|---:|---:|---:|---|
| Dehla Pakad | `dehla_pakad` | 4 | 2 | 7 | Playable |
| Bidding | `bidding` | 6 | 3 | 30 | Implemented with its rewards, **off until `BIDDING_ENABLED=true`** |

A game is playable only when its rules are implemented, it is open to players and it is enabled. A Bidding
match that exists is always loaded, played by its timers and bots, and settled, because this release
implements it, whatever the switches below say.

### Production switch (`BIDDING_ENABLED`)

| Value | New rooms, joins, queues and starts | Shown to players | Existing matches |
|---|---|---|---|
| unset (or anything else) | refused (409) | no | played and settled |
| `true` | private rooms, public matchmaking and coin tables | yes | played and settled |
| `paused` | refused (409) | listed as paused (Leaderboard tab kept) | played and settled |

- Start with it **unset**. Set `true` only after the release has been verified in production, and
  `paused` to stop new Bidding matches without hiding anything (then restart the backend).
- Turning it off or pausing it never cancels, hides or blocks a match, its settlement, its recovery, its
  spectators, the deploy activity check or the settlement audit: all of them depend only on the game being
  implemented. A queued player whose game is switched off is never matched.
- `GET /api/games` returns `private_rooms`, `matchmaking`, `stakes`, `listed`, `paused` and
  `local_development` for each game.
- The local development switches below never apply on the live site. Never set them in production.

### Bidding rewards (docs/bidding-rules.md, sections 10 and 11)

- **Shared:** account, profile, coins, XP and level, lifetime medals, league and the overall medal ranking.
- **Bidding's own** (`users.game_stats.bidding`): matches, wins, losses, win rate, current and best win
  streak, achievements and the Bidding leaderboard. Dehla Pakad's `stats`, streaks and achievements are never
  changed by Bidding. XP from older Dehla Pakad matches that was never stored is kept: it is stored first.
- **Coin tables:** the same four tables, six entries per table, 10% table fee, three equal winner shares.
  A forfeit pays per player (see `docs/settlement.md`). Levels and balances are checked on the server.
- **Medals:** per completed round, from the winning bid (5: 1, 6: 2, 7: 3, 8: 4), for all three players of
  each team; never below zero. A round unfinished at a forfeit changes nothing.
- **Practice:** a match with any bot gives no coins, XP, medals, statistics, streaks, achievements or
  rankings; its history row says `practice: true`. Bots can only join free private rooms.
- **Rankings:** `GET /leaderboard?by=wins` (Dehla Pakad, unchanged), `by=bidding` (most Bidding wins, then
  fewer Bidding matches) and `by=medals` (lifetime medals, then wins in both games, then the account).

### Local development switch (Bidding private rooms)

`BIDDING_DEV_ROOMS=true` lets Bidding be played in **private rooms without coins** on a development server,
so its table can be tried locally before it opens to players. It never applies on the live site
(`ENV == "live"`, a `pk_live_` Clerk key) and never opens public matchmaking, coin tables or rewards.
Leave it unset in production. `GET /api/games` tells the client which games a player may host
(`private_rooms`), and whether that is only the local switch (`local_development`).

`BIDDING_DEV_COMPETITIVE=true` also opens Bidding's **coin tables and matchmaking** (free and stake queues) on a
development server, so its rewards can be tried locally. Like the other switch it never applies on the live
site or when the environment is unknown. Leave it unset in production.

- Bidding rooms have six seats in two alternating teams (seats 1, 3, 5 and 2, 4, 6), a target lead (points ahead) from 30 to
  54 points and the host's card timer; bidding and trump choice always have 15 seconds. The first dealer
  is chosen at random (the host does not choose it).
- A client joining by invite code lists the games it can show (`game_types`); a client without Bidding is
  asked to refresh.
- Spectators of a Bidding match receive only public facts: bids, contract, Hath Band, trump, the cards
  played, card counts and scores. A hand is never sent to a spectator.
- Voice keeps a place for each of Bidding's six players and two for administrators, so with eight places
  (the v1.2.0 default) a Bidding match has no spectator place; see docs/voice-chat.md, "Capacity".

## Records

- Rooms, games, match-history rows and settlement plans store `game_type`.
- **A record without `game_type` is Dehla Pakad.** No existing record is rewritten. Queries for Dehla
  Pakad use `{"game_type": {"$in": [null, "dehla_pakad"]}}`, which also matches records without the field.
- A request without a game type (every existing client) means Dehla Pakad.
- A client that does not name a room's game cannot join a room of another game: it is asked to refresh.
- Dehla Pakad's statistics, streaks and medals are calculated from Dehla Pakad matches only.

## Matchmaking

Each game has its own queues: one free queue and one per stake table. Dehla Pakad keeps its existing
queues. A player is in at most one queue of any game and in at most one active match. A public table is
formed when as many players as the game has seats are waiting. The deploy activity check and the restart
drain include every queue.

## A game this release cannot run

A record of a game whose rules this release does not implement (for example after rolling back from a newer
release) is never treated as Dehla Pakad:

- an active match of that game is **not loaded** at startup and is logged; it stays in the database;
- it is **not shown** to players or spectators and does not appear in the public spectator list;
- its settlement plan is **not carried out**: it stays pending, untouched, for a release that can run it;
- no room of that game can be created, joined, started or matched.

The settlement audit still counts such a pending plan, so it blocks a rollback (exit code 3).

## Rollback safeguards

This release is the **oldest release that may run while any match, room or settlement of a game other than
Dehla Pakad exists**. Older releases know only Dehla Pakad: they would load such a match with Dehla Pakad's
rules, or count its result in Dehla Pakad's totals.

1. Deploy this release, with every other game switched off, **before** any other game is enabled anywhere.
2. Before Bidding is enabled in production, add a second service guard (separate approval), next to
   the existing settlement guard:

   ```text
   AssertPathExists=/opt/dehla-pakad/current/backend/release_guards/bidding_settlement.txt
   ```

   The marker file exists only from the release that pays Bidding's rewards and has the production switch.
   It stops every older release from starting, including after an automatic rollback: releases without
   the game registry (Bidding read as Dehla Pakad) and the earlier Bidding development commits (Bidding
   history recorded without its coins, XP or medals). Never delete or rename the file.
3. Never roll back past this release once Bidding has been enabled, unless no Bidding room, match or
   settlement exists in the database. Any rollback still needs no active match and an audit exit code of 0.

See also `deploy/README.md`, section 10.
