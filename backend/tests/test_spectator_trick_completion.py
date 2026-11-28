"""Regression: spectators receive every completed trick, including its fourth card.

Production bug (v1.0.3): spectators never saw the fourth card of a trick. The engine completes a trick in
the same update as its fourth card, so that update's current trick is already empty and the four cards are
only in ``last_trick``. The server sends ``last_trick`` to spectators (this file proves it for every trick
of a real round); the spectator page only drew the current trick (fixed in SpectatorView.jsx, tested in
SpectatorView.test.jsx).
"""
import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from engine import Match, legal_cards, new_deck  # noqa: E402
from game_service import GameService, Hub, SpectatorHub  # noqa: E402

from test_spectator_mode import MemoryCollection, MemoryDatabase, Socket  # noqa: E402

PRIVATE_KEYS = {"hand", "hands", "deck", "events", "legal", "partner_hand", "user_id", "host_id",
                "room_code", "turn_id"}


class Users(MemoryCollection):
    async def update_many(self, query, update):  # round-end statistics; not under test here
        return SimpleNamespace(modified_count=0)


def keys_of(value):
    if isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from keys_of(item)
    elif isinstance(value, list):
        for item in value:
            yield from keys_of(item)


def setup():
    match = Match.new(dealer=0, target=7, deck=new_deck())
    match.select_trump(match.s["trump_selector"], "H")
    players = [{"user_id": f"user-{seat}", "seat": seat, "team": seat % 2, "username": f"player{seat}",
                "display_name": f"Player {seat}", "is_bot": False} for seat in range(4)]
    game = {"id": "public-game-1", "room_code": "SECRET", "is_public": True, "host_id": "user-0",
            "spectators_enabled": True, "players": players, "state": match.s, "status": "active",
            "created_at": "2026-11-28T10:00:00Z", "turn_duration": 30}
    db = MemoryDatabase()
    db.users = Users()
    hub = Hub()
    player_sockets = {}
    for player in players:
        player_sockets[player["user_id"]] = Socket()
        hub.add(player["user_id"], player_sockets[player["user_id"]])
    service = GameService(db, hub, spectator_hub=SpectatorHub(), schedule_turn_timers=False)
    service.games[game["id"]] = game
    return game, service, player_sockets


def test_every_completed_trick_reaches_spectators_with_all_four_cards():
    async def scenario():
        game, service, player_sockets = setup()
        watcher = Socket()
        await service.join_spectator("watcher", game["id"], watcher)
        state = game["state"]
        completed = 0
        while state["phase"] == "playing":
            seat = state["turn"]
            card = legal_cards(state["hands"][seat], state["trick"])[0]
            played_before = list(state["trick"])
            before = len(watcher.messages)
            assert await service.handle(f"user-{seat}", {"game_id": game["id"], "action": "play", "card": card}) is None
            assert len(watcher.messages) == before + 1, "each play sends exactly one spectator update"
            view = watcher.messages[-1]["state"]
            if len(played_before) < 3:
                # A trick in progress: the spectator's current trick holds every card played so far.
                assert view["trick"] == played_before + [[seat, card]]
                continue
            completed += 1
            expected = played_before + [[seat, card]]
            assert view["trick"] == [], "the completing update has an empty current trick"
            assert view["last_trick"]["cards"] == expected, "the fourth card reaches the spectator"
            assert view["last_trick"]["cards"][3] == [seat, card]
            assert view["last_trick"]["winner"] == state["last_trick"]["winner"]
            assert view["tricks_played"] == completed
            assert view["tricks"][-1] == view["last_trick"]
            # Spectators get the same public trick as the seated players' own update.
            player_view = player_sockets["user-0"].messages[-1]["state"]
            assert player_view["last_trick"] == view["last_trick"]
            assert player_view["tricks_played"] == view["tricks_played"]
        assert completed >= 7, "a whole round was played (a round lasts at least seven tricks)"
        for message in watcher.messages:
            assert not PRIVATE_KEYS & set(keys_of(message)), "no hidden cards or private fields"

    asyncio.run(scenario())


def test_spectator_joining_mid_match_gets_the_current_trick_and_every_completed_trick():
    async def scenario():
        game, service, _ = setup()
        state = game["state"]
        for _ in range(4 * 3 + 2):  # three completed tricks and two cards of the fourth
            seat = state["turn"]
            card = legal_cards(state["hands"][seat], state["trick"])[0]
            await service.handle(f"user-{seat}", {"game_id": game["id"], "action": "play", "card": card})
        late = await service.spectator_snapshot("late-watcher", game["id"])
        assert late["state"]["trick"] == state["trick"] and len(late["state"]["trick"]) == 2
        assert late["state"]["tricks_played"] == 3
        assert [t["cards"] for t in late["state"]["tricks"]] == [t["cards"] for t in state["tricks"]]
        assert late["state"]["last_trick"]["cards"] == state["last_trick"]["cards"]
        assert all(len(t["cards"]) == 4 for t in late["state"]["tricks"])
        assert not PRIVATE_KEYS & set(keys_of(late))

    asyncio.run(scenario())
