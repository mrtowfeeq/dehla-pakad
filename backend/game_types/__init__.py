"""The games on this platform: one registry, shared by rooms, matchmaking, matches and settlement.

Every room, game and match-history row carries ``game_type``. A record without one was created before this
registry existed and is Dehla Pakad, so no existing record needs to be rewritten. An unknown type (one added
by a newer release) is never treated as Dehla Pakad: this release refuses to load, play or settle it.

A game is *playable* (new rooms, matchmaking and coin tables) only when its rules are implemented in this
release, it is open to players and it is enabled. Bidding is controlled in production by ``BIDDING_ENABLED``
(docs/multi-game.md, Production switch):

* unset, empty or anything else: off. Nobody can create, join, queue for or start a Bidding match, and it is
  not offered anywhere (the state of the first deployment).
* ``true``: open to everyone: private rooms, public matchmaking and coin tables.
* ``paused``: no new Bidding rooms, joins, queues or starts, but it stays listed (history, statistics and its
  leaderboard), for taking it out of service after it was open.

Whatever the switch says, a Bidding match that already exists is still loaded, played (timers, bots,
reconnection), spectated and settled, because that depends only on ``implemented``: switching Bidding off can
never hide, abandon or block the settlement of an existing match.
"""

import os
from dataclasses import dataclass
from typing import Optional

DEHLA_PAKAD = "dehla_pakad"
BIDDING = "bidding"
DEFAULT_GAME_TYPE = DEHLA_PAKAD

# Shared by every game: one balance of each per player, on the user document. Lifetime medals also decide
# the player's league and the overall medal ranking; XP decides the level (and which coin tables unlock).
SHARED_PROFILE_FIELDS = ("coins", "medals", "league", "league_level", "highest_league_rank", "progression.xp")


class UnsupportedGame(Exception):
    """A game type this release cannot run, or one that is not enabled."""


@dataclass(frozen=True)
class GameDefinition:
    id: str
    name: str
    seats: int            # players at the table, in two alternating teams
    winners: int          # players on the winning team
    public_target: int    # match target of public (matchmaking) tables
    implemented: bool     # its rules and engine exist in this release (it is loaded, shown and settled)
    # Where this game's own statistics, win streaks and achievement dates live on the user document. They
    # are never shared: a game only ever reads and writes its own. (Dehla Pakad keeps its original fields;
    # its streaks sit in "progression" next to the shared "progression.xp".)
    stats_field: str
    streaks_field: str
    achievements_field: str
    enable_setting: Optional[str] = None  # environment switch ("true", "paused"); None means always enabled
    open_to_players: bool = True  # False: rooms, matchmaking and starts refuse it whatever the switch says
    # Local development only: when this environment switch is "true" and the server is not the live site, a
    # game that is not open to players may still be played in private rooms without coins (never in public
    # matchmaking or at stake tables). It never applies when ENV is "live".
    dev_rooms_setting: Optional[str] = None
    # Local development only, like dev_rooms_setting: this switch also opens the game's coin tables and
    # matchmaking (free and stake queues), so its rewards can be tried before it opens to players. Never on
    # the live site.
    dev_competitive_setting: Optional[str] = None
    # A forfeit is settled per player (docs/bidding-rules.md, section 10): the exiting player loses their
    # entry, their teammates get theirs back and each winner gets their own entry plus an equal share of the
    # exiting player's, rounded down, with no table fee. False: winners are paid as for a completed match.
    forfeit_shares_entry: bool = False

    def _setting(self) -> str:
        return os.environ.get(self.enable_setting or "", "").strip().lower()

    @property
    def enabled(self) -> bool:
        """New rooms, matchmaking and coin tables are allowed."""
        if self.enable_setting is None:
            return True
        return self._setting() == "true"

    @property
    def listed(self) -> bool:
        """Shown to players (history, statistics, leaderboard), even when paused for new matches."""
        if not (self.implemented and self.open_to_players):
            return False
        return self.enable_setting is None or self._setting() in ("true", "paused")

    @property
    def playable(self) -> bool:
        return self.implemented and self.open_to_players and self.enabled


GAMES = {
    DEHLA_PAKAD: GameDefinition(id=DEHLA_PAKAD, name="Dehla Pakad", seats=4, winners=2, public_target=7,
                                implemented=True, stats_field="stats", streaks_field="progression",
                                achievements_field="achievement_unlocks"),
    BIDDING: GameDefinition(id=BIDDING, name="Bidding", seats=6, winners=3, public_target=30,
                            implemented=True, stats_field="game_stats.bidding.stats",
                            streaks_field="game_stats.bidding.progression",
                            achievements_field="game_stats.bidding.achievement_unlocks",
                            enable_setting="BIDDING_ENABLED", dev_rooms_setting="BIDDING_DEV_ROOMS",
                            dev_competitive_setting="BIDDING_DEV_COMPETITIVE", forfeit_shares_entry=True),
}


def game_type_of(doc) -> str:
    """The game of a room, game, match row or settlement plan. Missing (older records) is Dehla Pakad."""
    value = (doc or {}).get("game_type")
    return DEFAULT_GAME_TYPE if value is None else value


def definition(game_type) -> Optional[GameDefinition]:
    return GAMES.get(game_type)


def is_playable(game_type) -> bool:
    game = definition(game_type)
    return bool(game and game.playable)


def _switch_on(name) -> bool:
    return bool(name) and os.environ.get(name, "").strip().lower() == "true"


def dev_private_rooms(game_type, env) -> bool:
    """True when a game that is not open to players may be played in private, coin-free rooms because the
    local-development switch is on. Never on the live site (or when the environment is unknown)."""
    game = definition(game_type)
    return bool(game and game.implemented and env and env != "live" and _switch_on(game.dev_rooms_setting))


def dev_competitive(game_type, env) -> bool:
    """True when a game that is not open to players may use its coin tables, matchmaking and rewards because
    the local-development switch is on. Never on the live site (or when the environment is unknown)."""
    game = definition(game_type)
    return bool(game and game.implemented and env and env != "live" and _switch_on(game.dev_competitive_setting))


def matchmaking_open(game_type, env) -> bool:
    """Public matchmaking (free and stake queues): playable games, or the local-development switch."""
    return is_playable(game_type) or dev_competitive(game_type, env)


def can_start(game_type, *, is_public, stake, env) -> bool:
    """Whether a room of this kind may be created, joined or started: any room of a playable game; any room
    of a game opened for local competitive testing; or a private room without a stake of a game opened for
    local development."""
    if is_playable(game_type) or dev_competitive(game_type, env):
        return True
    return not is_public and not stake and dev_private_rooms(game_type, env)


def require_startable(room, env) -> GameDefinition:
    """The game of ``room``, or UnsupportedGame when this room may not be played here."""
    game_type = game_type_of(room)
    if not can_start(game_type, is_public=bool(room.get("is_public")), stake=room.get("stake_tier"), env=env):
        game = definition(game_type)
        raise UnsupportedGame(f"{game.name if game else 'This game'} isn't available yet")
    return definition(game_type)


def require_playable(game_type) -> GameDefinition:
    game = definition(game_type)
    if not game or not game.playable:
        name = game.name if game else "This game"
        raise UnsupportedGame(f"{name} isn't available yet")
    return game


def runs_here(doc) -> bool:
    """True when this release can load and play the record's game (its rules are implemented)."""
    game = definition(game_type_of(doc))
    return bool(game and game.implemented)


def of_game(game_type) -> dict:
    """Query fragment selecting one game's records. Dehla Pakad also matches records without a game type."""
    if game_type == DEFAULT_GAME_TYPE:
        return {"game_type": {"$in": [None, DEFAULT_GAME_TYPE]}}
    return {"game_type": game_type}


def rules_for(game_type):
    """The rules (game_types.base.GameRules) of a game this release implements."""
    if game_type == DEHLA_PAKAD:
        try:
            from game_types.dehla_pakad import DehlaPakadRules
        except ModuleNotFoundError:  # pragma: no cover - imported as the backend package
            from backend.game_types.dehla_pakad import DehlaPakadRules
        return _RULES.setdefault(game_type, DehlaPakadRules())
    if game_type == BIDDING:
        try:
            from game_types.bidding.rules import BiddingRules
        except ModuleNotFoundError:  # pragma: no cover - imported as the backend package
            from backend.game_types.bidding.rules import BiddingRules
        return _RULES.setdefault(game_type, BiddingRules())
    raise UnsupportedGame(f"No rules for game type {str(game_type)[:40]!r}")


_RULES = {}


def implemented_types() -> list:
    return [game.id for game in GAMES.values() if game.implemented]


def of_implemented_games() -> dict:
    """Query fragment selecting records whose game this release can run (and records without a type)."""
    return {"game_type": {"$in": [None, *implemented_types()]}}
