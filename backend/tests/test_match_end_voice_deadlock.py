"""Regression: a match that ends while voice chat is busy must never deadlock.

Production incident (2026-11-28): the final trick ended the match. Finishing it ran under the per-match
lock and, as its last step, closed the room's voice channel (which takes the voice room lock). Meanwhile a
player's "speaking" update held the voice room lock and re-checked their seat by loading the game, which
waited for the per-match lock. Each side waited for the other forever: the result was never broadcast,
the table showed "Loading table…" on every reload and voice for the room stopped.
"""
import asyncio
import copy
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from game_service import GameService, Hub  # noqa: E402
from voice import VoiceService  # noqa: E402

from test_match_results import Database, make_finished_game  # noqa: E402

ROOM_KEY = "None:PRIVATE1"  # VoiceService keys rooms as "<env>:<code>"; these tests run with env=None


class Socket:
    def __init__(self):
        self.messages = []

    async def send_json(self, message):
        self.messages.append(copy.deepcopy(message))

    def latest(self, kind):
        return next((m for m in reversed(self.messages) if m.get("type") == kind), None)


class Gate:
    """Pauses the first matching database call until released, so the test controls the interleaving."""

    def __init__(self):
        self.reached = asyncio.Event()
        self.release = asyncio.Event()

    def wrap(self, collection, method):
        original = getattr(collection, method)

        async def gated(*args, **kwargs):
            if not self.reached.is_set():
                self.reached.set()
                await self.release.wait()
            return await original(*args, **kwargs)

        setattr(collection, method, gated)


def build(game):
    db = Database(game)
    db.rooms.docs[0].update(game_id=game["id"], seats=[p["user_id"] for p in game["players"]],
                            is_public=False)
    games = GameService(db, Hub(), schedule_turn_timers=False)
    users = {p["user_id"]: {"username": p["username"], "display_name": p["username"], "role": "member"}
             for p in game["players"]}

    async def load_user(uid):
        return copy.deepcopy(users.get(uid))

    voice = VoiceService(db, games, env=None, load_user=load_user,
                         has_spectate_permission=lambda role: False, participant_limit=6,
                         clock=lambda: 0.0, wall_clock=lambda: 0.0, stun_urls=[], turn_urls=[],
                         turn_shared_secret="")
    games.on_game_end = voice.close_game
    return db, games, voice


def finished_game():
    game = make_finished_game()
    game["room_code"] = "PRIVATE1"
    return game


def test_speaking_update_during_match_finish_does_not_deadlock():
    async def scenario():
        game = finished_game()
        db, games, voice = build(game)
        gid = game["id"]
        games.games[gid] = game
        sockets = {p["user_id"]: Socket() for p in game["players"]}
        # Everyone joined voice while the last round was still being played.
        game["state"]["phase"] = "playing"
        for uid, ws in sockets.items():
            await voice.handle(uid, ws, {"type": "voice_join", "game_id": gid})
        game["state"]["phase"] = "match_over"  # ...then the final trick ended the match
        session_id = sockets["user-0"].latest("voice_joined")["session_id"]
        assert len(voice.sessions[ROOM_KEY]["members"]) == 4

        # Finish the match the way handle()/timeouts/bots do: inside the per-match lock. Pause it in the
        # middle (writing the history row) so a voice update can arrive while the lock is held.
        gate = Gate()
        gate.wrap(db.matches, "update_one")

        async def finish_under_match_lock():
            async with games.locks[gid]:
                await games._after_change(game, len(game["state"]["rounds"]))

        finishing = asyncio.create_task(finish_under_match_lock())
        await asyncio.wait_for(gate.reached.wait(), 1)
        speaking = asyncio.create_task(voice.handle("user-0", sockets["user-0"], {
            "type": "voice_speaking_changed", "session_id": session_id, "speaking": True}))
        for _ in range(20):  # let the speaking update take the voice lock and reach its seat check
            await asyncio.sleep(0)
        gate.release.set()

        await asyncio.wait_for(asyncio.gather(finishing, speaking), timeout=2)
        await asyncio.wait_for(games.drain_background_tasks(), timeout=2)

        assert gid not in games.games, "the finished match must leave memory (no stuck Rejoin banner)"
        assert db.games.docs[0]["status"] == "finished"
        assert ROOM_KEY not in voice.sessions, "voice must close once the match has ended"
        assert sockets["user-1"].latest("voice_left")["message"] == "Voice ended because the match ended"
        # A reload after the match ended loads the result instead of waiting forever.
        assert (await asyncio.wait_for(games.get(gid), timeout=1))["status"] == "finished"

    asyncio.run(scenario())


def test_match_end_voice_hook_runs_after_the_match_lock_is_released():
    async def scenario():
        game = finished_game()
        db, games, _ = build(game)
        gid = game["id"]
        games.games[gid] = game
        seen = []

        async def hook(game_id, room_code):
            seen.append((game_id, room_code, games.locks[game_id].locked()))

        games.on_game_end = hook
        async with games.locks[gid]:
            await games._after_change(game, len(game["state"]["rounds"]))
        await asyncio.wait_for(games.drain_background_tasks(), timeout=1)
        assert seen == [(gid, "PRIVATE1", False)]

    asyncio.run(scenario())


def test_failing_match_end_hook_is_logged_and_does_not_break_the_finish(caplog):
    async def scenario():
        game = finished_game()
        db, games, _ = build(game)
        gid = game["id"]
        games.games[gid] = game

        async def hook(game_id, room_code):
            raise RuntimeError("voice unavailable")

        games.on_game_end = hook
        async with games.locks[gid]:
            await games._after_change(game, len(game["state"]["rounds"]))
        await asyncio.wait_for(games.drain_background_tasks(), timeout=1)
        assert gid not in games.games
        assert db.games.docs[0]["status"] == "finished"

    asyncio.run(scenario())
    assert "match-end hook failed" in caplog.text


def test_voice_seat_check_never_waits_for_the_match_lock():
    async def scenario():
        game = finished_game()
        _, games, _ = build(game)
        gid = game["id"]
        games.games[gid] = game
        async with games.locks[gid]:
            found = await asyncio.wait_for(games.lookup(gid), timeout=1)
        assert found is game

    asyncio.run(scenario())
