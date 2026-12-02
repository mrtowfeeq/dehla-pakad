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
| Bidding | `bidding` | 6 | 3 | 30 | Engine and bots implemented, **closed to players** |

A game is playable only when its rules are implemented, it is **open to players** and it is enabled.
Bidding is not open to players yet (its table, matchmaking and rewards come later), so normal users cannot
create, join, queue for or start it whatever `BIDDING_ENABLED` says. Only isolated local tests open it.
A Bidding match is still loaded, played by its timers and bots, and settled, because this release implements
it. Until its rewards exist, its settlement records the match history only: no Dehla Pakad totals, XP,
medals or coins.

### Local development switch (Bidding private rooms)

`BIDDING_DEV_ROOMS=true` lets Bidding be played in **private rooms without coins** on a development server,
so its table can be tried locally before it opens to players. It never applies on the live site
(`ENV == "live"`, a `pk_live_` Clerk key) and never opens public matchmaking, coin tables or rewards.
Leave it unset in production. `GET /api/games` tells the client which games a player may host
(`private_rooms`), and whether that is only the local switch (`local_development`).

- Bidding rooms have six seats in two alternating teams (seats 1, 3, 5 and 2, 4, 6), a target lead (points ahead) from 30 to
  54 points and the host's card timer; bidding and trump choice always have 15 seconds. The first dealer
  is chosen at random (the host does not choose it).
- A client joining by invite code lists the games it can show (`game_types`); a client without Bidding is
  asked to refresh.
- Spectators of a Bidding match receive only public facts: bids, contract, Hath Band, trump, the cards
  played, card counts and scores. A hand is never sent to a spectator.
- Voice keeps a place for each of Bidding's six players: spectators may use only the places left over
  (`VOICE_MAX_PARTICIPANTS`, at most 8). Dehla Pakad keeps its original rule.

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
2. Before another game is enabled in production, add a second service guard (separate approval), next to
   the existing settlement guard:

   ```text
   AssertPathExists=/opt/dehla-pakad/current/backend/game_types/__init__.py
   ```

   It stops a release without the game registry from starting, including after an automatic rollback.
3. Never roll back past this release once another game has been enabled, unless no record of that game
   exists in the database.

See also `deploy/README.md`, section 10.
