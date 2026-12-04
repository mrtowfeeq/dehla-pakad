"""WebSocket concurrency: a slow, stalled or vanished client must never hold up other players, game timers,
voice or heartbeats (production symptom: real multiplayer matches freeze while bot matches run smoothly).

A "stalled" socket models a client whose TCP window is closed (packet loss, a phone tab in the background,
a half-open connection after a network switch): Uvicorn's websockets protocol then waits in drain() and
``send_json`` does not return until the connection is finally closed by the keepalive (up to 20 + 20 s).
"""
import asyncio
import contextlib
import copy
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from voice import pair_connection_id  # noqa: E402

from test_gameplay_service import new_game, uid_for  # noqa: E402
from test_voice_chat import Socket as VoiceSocket, build_service  # noqa: E402

# Generous bound: the healthy path takes milliseconds. The stalled send would wait 20-40 s in production.
PROMPT = 1.0


class StallableSocket:
    """Records messages; once ``stall()`` is called, every send blocks until ``release()``."""

    def __init__(self):
        self.messages = []
        self._open = asyncio.Event()
        self._open.set()
        self.blocked_sends = 0

    def stall(self):
        self._open.clear()

    def release(self):
        self._open.set()

    async def send_json(self, message):
        if not self._open.is_set():
            self.blocked_sends += 1
            await self._open.wait()
        self.messages.append(copy.deepcopy(message))

    def states(self):
        return [m for m in self.messages if m.get("type") == "game_state"]

    def latest(self, kind):
        return next(m for m in reversed(self.messages) if m.get("type") == kind)


def run(coro):
    return asyncio.run(coro)


async def stallable_game():
    service, game, db, sockets = await new_game()
    stallable = {}
    for uid, plain in sockets.items():
        ws = StallableSocket()
        service.hub.sockets[uid] = {ws}
        stallable[uid] = ws
    return service, game, db, stallable


async def to_playing(service, game):
    s = game["state"]
    await service.handle(uid_for(s["trump_selector"]), {"game_id": game["id"], "action": "select_trump", "suit": "S"})
    for seat in range(4):
        await service.confirm_deal(uid_for(seat), {"game_id": game["id"], "round": s["round_no"]})
    assert s["phase"] == "playing"


def legal_play(service, game):
    seat = game["state"]["turn"]
    card = service.view_for(game, uid_for(seat))["state"]["legal"][0]
    return uid_for(seat), {"game_id": game["id"], "action": "play", "card": card}


# ---------------------------------------------------------------- gameplay broadcasts

def test_a_stalled_player_socket_does_not_hold_up_another_players_action():
    """Hub.send awaits send_json without a bound; GameService.handle awaits the broadcast before it returns,
    so the acting player's receive loop (and with it their pings and next actions) waits for the slowest
    player at the table."""
    async def scenario():
        service, game, _db, sockets = await stallable_game()
        await to_playing(service, game)
        actor, action = legal_play(service, game)
        victim = next(u for u in sockets if u != actor)
        sockets[victim].stall()
        try:
            reply = await asyncio.wait_for(service.handle(actor, action), PROMPT)
            assert reply is None
            for uid, ws in sockets.items():
                if uid != victim:
                    assert ws.states()[-1]["state"]["seq"] == game["state"]["seq"]
        finally:
            sockets[victim].release()

    run(scenario())


def test_a_stalled_player_socket_does_not_hold_up_the_turn_timer():
    """The turn-timeout task broadcasts after it releases the lock; a stalled socket must not stop it from
    finishing, otherwise every later timeout of that match waits behind it."""
    async def scenario():
        now = [1_000_000.0]
        service, game, _db, sockets = await new_game(now=now)
        stall = {}
        for uid in sockets:
            ws = StallableSocket()
            service.hub.sockets[uid] = {ws}
            stall[uid] = ws
        await to_playing(service, game)
        seat = game["state"]["turn"]
        other = uid_for((seat + 1) % 4)
        stall[other].stall()
        try:
            now[0] += 3600  # far beyond the turn and its grace period
            token = service._timer_token(game)
            await asyncio.wait_for(service._timeout_turn(game["id"], token), PROMPT)
        finally:
            stall[other].release()

    run(scenario())


def test_a_reconnected_player_gets_updates_while_the_old_socket_is_still_half_open():
    """After a network switch the old socket stays in Hub.sockets until the keepalive closes it (up to about
    40 s). Hub.send delivers to a user's sockets one after another, so the new, healthy socket waits."""
    async def scenario():
        from game_service import Hub
        hub = Hub()
        old, new = StallableSocket(), StallableSocket()
        hub.add("u1", old)
        hub.add("u1", new)
        old.stall()
        try:
            await asyncio.wait_for(hub.send("u1", {"type": "game_state", "n": 1}), PROMPT)
            assert new.messages and new.messages[-1]["n"] == 1
        finally:
            old.release()

    run(scenario())


def test_one_stalled_match_never_delays_another_match():
    async def scenario():
        a, game_a, _, sockets_a = await stallable_game()
        b, game_b, _, sockets_b = await stallable_game()
        await to_playing(a, game_a)
        await to_playing(b, game_b)
        actor_a, action_a = legal_play(a, game_a)
        for uid, ws in sockets_a.items():
            if uid != actor_a:
                ws.stall()
        stuck = asyncio.create_task(a.handle(actor_a, action_a))
        try:
            started = time.monotonic()
            for _ in range(4):
                uid, action = legal_play(b, game_b)
                assert await asyncio.wait_for(b.handle(uid, action), PROMPT) is None
            assert time.monotonic() - started < PROMPT
        finally:
            for ws in sockets_a.values():
                ws.release()
            await asyncio.wait_for(stuck, PROMPT)

    run(scenario())


class SendingMedals:
    """Stands in for medals.Medals: like award_round (medals.py:288 and :319) it pushes each player's
    change over the hub as it awards it. GameService calls it from _apply_results inside the match lock."""

    def __init__(self, hub):
        self.hub = hub
        self.awarded = set()

    async def award_all(self, game):
        sent = False
        for breakdown in game.get("medal_rounds") or []:
            if breakdown["round"] in self.awarded:
                continue
            self.awarded.add(breakdown["round"])
            for p in game["players"]:
                await self.hub.send(p["user_id"], {"type": "medals", "game_id": game["id"],
                                                   "round": breakdown["round"]})
                sent = True
        return sent


def test_the_match_lock_holder_never_writes_to_or_waits_for_a_websocket():
    """Network I/O under the per-match lock lets one stalled socket freeze the whole match: every action,
    timer, bot turn and the next round wait for the lock. Medals are pushed from inside the lock
    (_apply_results), so with one player stalled for the whole round the round must still finish, and no
    socket write may ever run in the task that holds the match lock (a connection's own writer task may
    deliver at any time; it never holds a match lock)."""
    async def scenario():
        from test_gameplay_service import act_once
        service, game, _db, sockets = await stallable_game()
        service.medals = SendingMedals(service.hub)
        gid = game["id"]
        holders = set()
        original_locked = service._locked

        @contextlib.asynccontextmanager
        async def tracked(lock_gid):
            async with original_locked(lock_gid):
                holders.add(asyncio.current_task())
                try:
                    yield
                finally:
                    holders.discard(asyncio.current_task())

        service._locked = tracked
        by_lock_holder = []
        for uid, ws in sockets.items():
            original = ws.send_json

            async def recording(message, _original=original, _uid=uid):
                if asyncio.current_task() in holders:
                    by_lock_holder.append((_uid, message.get("type")))
                await _original(message)

            ws.send_json = recording
        sockets["u2"].stall()  # never completes a send during the whole round
        try:
            async def play_round():
                while game["state"]["phase"] not in ("round_over", "match_over"):
                    await act_once(service, game)
            await asyncio.wait_for(play_round(), 10 * PROMPT)
            assert by_lock_holder == [], f"written by the match-lock holder: {sorted(set(by_lock_holder))}"
            medals = [m for uid, ws in sockets.items() if uid != "u2" for m in ws.messages if m.get("type") == "medals"]
            assert len(medals) == 3  # everybody else received the round's medal push
        finally:
            sockets["u2"].release()
            await asyncio.sleep(0)

    run(scenario())


def test_messages_to_one_socket_keep_their_order_under_concurrent_broadcasts():
    """Concurrent senders (action reply, broadcast, timer broadcast) on one socket must never reorder the
    authoritative state: the last game_state a client receives is the newest."""
    async def scenario():
        service, game, _db, sockets = await stallable_game()
        await to_playing(service, game)
        watcher = uid_for(0)
        sockets[watcher].stall()
        try:
            for _ in range(3):
                uid, action = legal_play(service, game)
                asyncio.ensure_future(service.handle(uid, action))
                await asyncio.sleep(0)
        finally:
            sockets[watcher].release()
        await asyncio.sleep(0.05)
        seqs = [m["state"]["seq"] for m in sockets[watcher].states()]
        assert seqs == sorted(seqs)
        assert seqs[-1] == game["state"]["seq"]

    run(scenario())


# ---------------------------------------------------------------- voice

async def joined_voice(count=4):
    service, games, db, users, clock = build_service()
    sockets = {}
    for i in range(1, count + 1):
        ws = StallableSocket()
        sockets[f"p{i}"] = ws
        await service.handle(f"p{i}", ws, {"type": "voice_join", "game_id": "game-1"})
    session_id = sockets["p1"].latest("voice_joined")["session_id"]
    peers = {uid: service.sessions["preview:ROOM1"]["members"][uid]["peer_id"] for uid in sockets}
    return service, sockets, session_id, peers, db, users, clock


def candidate(session_id, peers, sender, target, n=0):
    return {"type": "voice_ice_candidate", "session_id": session_id, "to_peer_id": peers[target],
            "connection_id": pair_connection_id(peers[sender], peers[target]),
            "candidate": {"candidate": f"candidate:{n} 1 udp 2122260223 192.0.2.1 5000{n % 10} typ host",
                          "sdpMid": "0", "sdpMLineIndex": 0}}


def test_a_stalled_voice_recipient_does_not_block_other_voice_traffic_in_the_room():
    """_signal_locked forwards with an unbounded send while it holds the voice room lock: one stalled
    recipient freezes every other participant's signaling and presence in that room."""
    async def scenario():
        service, sockets, session_id, peers, *_ = await joined_voice()
        sockets["p2"].stall()
        stuck = asyncio.create_task(service.handle("p1", sockets["p1"], candidate(session_id, peers, "p1", "p2")))
        await asyncio.sleep(0)
        try:
            await asyncio.wait_for(service.handle("p3", sockets["p3"], candidate(session_id, peers, "p3", "p4")),
                                   PROMPT)
            assert sockets["p4"].latest("voice_ice_candidate")["from_peer_id"] == peers["p3"]
        finally:
            sockets["p2"].release()
            await asyncio.wait_for(stuck, PROMPT)

    run(scenario())


def test_the_heartbeat_reply_does_not_wait_for_a_stalled_voice_room():
    """server.py answers "ping" only after voice_service.heartbeat(); the heartbeat removes stale members
    through the voice room lock, so a stalled send in that room delays the pong."""
    async def scenario():
        service, sockets, session_id, peers, _db, _users, clock = await joined_voice()
        sockets["p2"].stall()
        stuck = asyncio.create_task(service.handle("p1", sockets["p1"], candidate(session_id, peers, "p1", "p2")))
        await asyncio.sleep(0)
        clock[0] += 91  # p4 has gone quiet: the next heartbeat removes it
        try:
            await asyncio.wait_for(service.heartbeat("p3", sockets["p3"]), PROMPT)
        finally:
            sockets["p2"].release()
            await asyncio.wait_for(stuck, PROMPT)

    run(scenario())


def test_a_signaling_burst_is_not_serialized_behind_database_round_trips():
    """Each forwarded ICE candidate re-authorizes sender and recipient (user + room reads, twice) while it
    holds the voice room lock. With a realistic Atlas round trip, a joining desktop's burst (about 12-15
    candidates for each of nine peers) keeps the room lock, and the sender's receive loop, busy for seconds."""
    async def scenario():
        service, sockets, session_id, peers, db, *_ = await joined_voice()
        latency = 0.01  # 10 ms per database round trip (production Atlas is usually slower)
        reads = [0]
        original_find = db.rooms.find_one
        original_load = service.load_user

        async def slow_find(*args, **kwargs):
            reads[0] += 1
            await asyncio.sleep(latency)
            return await original_find(*args, **kwargs)

        async def slow_load(uid):
            reads[0] += 1
            await asyncio.sleep(latency)
            return await original_load(uid)

        db.rooms.find_one = slow_find
        service.load_user = slow_load
        burst = [candidate(session_id, peers, "p1", target, n)
                 for n in range(15) for target in ("p2", "p3", "p4")]
        started = time.monotonic()
        for msg in burst:
            await service.handle("p1", sockets["p1"], msg)
        elapsed = time.monotonic() - started
        forwarded = sum(len([m for m in sockets[u].messages if m.get("type") == "voice_ice_candidate"])
                        for u in ("p2", "p3", "p4"))
        assert forwarded == len(burst)
        # 45 candidates: the burst must not cost several database round trips per candidate.
        assert reads[0] <= len(burst), f"{reads[0]} database reads for {len(burst)} candidates"
        assert elapsed < len(burst) * latency, f"burst of {len(burst)} took {elapsed:.2f}s"

    run(scenario())


def test_game_state_payload_size_is_measured():
    """Not a defect check: records the size of one player's game_state, which decides how quickly a
    stalled connection's send buffer (64 KiB transport + kernel) fills up."""
    async def scenario():
        service, game, _db, _sockets = await new_game()
        await to_playing(service, game)
        view = service.view_for(game, uid_for(0))
        size = len(json.dumps(view))
        print(f"game_state bytes: {size}")
        assert size > 0

    run(scenario())
