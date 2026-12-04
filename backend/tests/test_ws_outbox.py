"""Per-connection outbox (ws_outbox.py) and inbound lanes (ws_connection.py): ordering, snapshot replacement,
bounded queues, slow-consumer closing, packet loss, reconnection races, voice authorization caching,
concurrent matches with voice and spectators, and match completion while a player is disconnected."""
import asyncio
import copy
import random
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import ws_outbox  # noqa: E402
from perf_metrics import METRICS  # noqa: E402
from ws_connection import Connection  # noqa: E402
from voice import pair_connection_id  # noqa: E402

from test_gameplay_service import act_once, new_game, uid_for  # noqa: E402
from test_voice_chat import build_service  # noqa: E402
from test_ws_concurrency import StallableSocket, joined_voice, to_playing  # noqa: E402


def run(coro):
    return asyncio.run(coro)


class LossySocket:
    """Packet loss / retransmissions: every send takes a random 0-30 ms, sometimes 200 ms."""

    def __init__(self, rng):
        self.rng, self.messages = rng, []

    async def send_json(self, message):
        await asyncio.sleep(0.2 if self.rng.random() < 0.05 else self.rng.random() * 0.03)
        self.messages.append(copy.deepcopy(message))


class BrokenSocket:
    def __init__(self):
        self.attempts = 0

    async def send_json(self, message):
        self.attempts += 1
        raise RuntimeError("connection closed")


async def settle(*sockets, timeout=2.0):
    """Wait until the outboxes of these sockets are empty (test helper: delivery is asynchronous)."""
    for ws in sockets:
        box = ws_outbox.existing(ws)
        if box is not None and not box.dead:
            await box.flush(timeout)


# ---------------------------------------------------------------- outbox units

def test_order_is_kept_and_a_newer_snapshot_replaces_a_queued_older_one():
    async def case():
        ws = StallableSocket()
        ws.stall()
        box = ws_outbox.outbox_for(ws)
        box.enqueue({"type": "game_state", "game_id": "g1", "state": {"seq": 1}})
        box.enqueue({"type": "medals", "game_id": "g1", "round": 1})
        box.enqueue({"type": "game_state", "game_id": "g1", "state": {"seq": 2}})
        box.enqueue({"type": "game_state", "game_id": "g2", "state": {"seq": 9}})
        box.enqueue({"type": "game_state", "game_id": "g1", "state": {"seq": 3}})
        await asyncio.sleep(0)
        ws.release()
        await box.flush(1)
        kinds = [(m["type"], m.get("game_id"), (m.get("state") or {}).get("seq")) for m in ws.messages]
        # Nothing was written before the stall ended: g1's seq 1 and seq 2 were replaced by seq 3, which comes
        # after the medals message and g2's snapshot that were queued before it. Never an older g1 after a newer.
        assert kinds == [("medals", "g1", None), ("game_state", "g2", 9), ("game_state", "g1", 3)]

    run(case())


def test_a_queued_snapshot_is_frozen_when_queued_and_never_changes_afterwards():
    async def case():
        ws = StallableSocket()
        ws.stall()
        box = ws_outbox.outbox_for(ws)
        box.enqueue({"type": "ping_marker"})
        state = {"seq": 1, "hand": ["AS"]}
        box.enqueue({"type": "game_state", "game_id": "g1", "state": state})
        state["hand"].append("KS")  # the live game changes after the snapshot was queued
        ws.release()
        await box.flush(1)
        assert ws.messages[-1]["state"]["hand"] == ["AS"]

    run(case())


def test_critical_messages_are_never_dropped_silently_a_slow_consumer_is_closed():
    async def case():
        ws = StallableSocket()
        ws.stall()
        box = ws_outbox.outbox_for(ws)
        closed = []
        box.on_dead(lambda b: closed.append(b.close_reason))
        before = METRICS.snapshot()["counters"].get("ws.closed.slow_consumer", 0)
        accepted = [box.enqueue({"type": "medals", "round": n}) for n in range(ws_outbox.MAX_QUEUED_MESSAGES + 5)]
        # Everything up to the limit is queued; the first message beyond it closes the connection instead of
        # being dropped while the connection lives on.
        assert all(accepted[:ws_outbox.MAX_QUEUED_MESSAGES])
        assert accepted[ws_outbox.MAX_QUEUED_MESSAGES] is False
        assert box.dead and closed == ["slow_consumer"] and box.close_code == ws_outbox.SLOW_CONSUMER_CLOSE
        assert METRICS.snapshot()["counters"]["ws.closed.slow_consumer"] == before + 1
        assert box.enqueue({"type": "medals"}) is False  # nothing is queued for a dead connection
        ws.release()

    run(case())


def test_a_send_that_never_completes_is_cut_after_the_write_timeout(monkeypatch):
    monkeypatch.setattr(ws_outbox, "WRITE_TIMEOUT", 0.05)

    async def case():
        ws = StallableSocket()
        ws.stall()
        box = ws_outbox.outbox_for(ws)
        box.enqueue({"type": "game_state", "game_id": "g", "state": {"seq": 1}})
        await asyncio.sleep(0.2)
        assert box.dead and box.close_reason == "send_timeout"
        ws.release()

    run(case())


def test_snapshots_alone_never_grow_the_queue():
    async def case():
        ws = StallableSocket()
        ws.stall()
        box = ws_outbox.outbox_for(ws)
        for seq in range(5000):
            assert box.enqueue({"type": "game_state", "game_id": "g", "state": {"seq": seq}})
            box.enqueue({"type": "spectator_state", "game_id": "g", "state": {"seq": seq}})
        assert box.depth <= 3 and not box.dead
        ws.release()
        await box.flush(1)
        assert ws.messages[-1]["state"]["seq"] == 4999

    run(case())


def test_one_writer_per_connection_and_no_idle_tasks():
    async def case():
        ws = StallableSocket()
        box = ws_outbox.outbox_for(ws)
        concurrent, peak = [0], [0]
        original = ws.send_json

        async def counted(message):
            concurrent[0] += 1
            peak[0] = max(peak[0], concurrent[0])
            await asyncio.sleep(0.001)
            await original(message)
            concurrent[0] -= 1

        ws.send_json = counted
        for n in range(50):
            box.enqueue({"type": "x", "n": n})
            if n % 7 == 0:
                await asyncio.sleep(0)
        await box.flush(2)
        assert peak[0] == 1
        assert [m["n"] for m in ws.messages] == list(range(50))
        await asyncio.sleep(0)
        assert box._task is None or box._task.done()  # the writer ends when there is nothing to write

    run(case())


def test_a_broken_connection_is_dropped_from_the_hub():
    async def case():
        service, game, _db, _sockets = await new_game()
        broken = BrokenSocket()
        service.hub.sockets["u1"] = {broken}
        await service.broadcast(game)
        assert broken not in service.hub.sockets.get("u1", set())
        assert broken.attempts == 1

    run(case())


# ---------------------------------------------------------------- gameplay under adverse clients

def test_packet_loss_on_every_client_keeps_order_and_ends_with_the_authoritative_state():
    async def case():
        rng = random.Random(7)
        service, game, _db, _plain = await new_game()
        lossy = {}
        for seat in range(4):
            lossy[uid_for(seat)] = LossySocket(rng)
            service.hub.sockets[uid_for(seat)] = {lossy[uid_for(seat)]}
        started = time.perf_counter()
        while game["state"]["phase"] not in ("round_over", "match_over"):
            await asyncio.wait_for(act_once(service, game), 1)
        # Nobody waited for the slow deliveries: a round of 52 cards is far faster than 52 x 30 ms x 4.
        assert time.perf_counter() - started < 3
        await settle(*lossy.values(), timeout=10)
        for seat in range(4):
            states = [m for m in lossy[uid_for(seat)].messages if m["type"] == "game_state"]
            seqs = [m["state"]["seq"] for m in states]
            assert seqs == sorted(seqs)
            assert seqs[-1] == game["state"]["seq"]
            assert states[-1]["state"]["my_seat"] == seat
            # Private cards never reach another seat: every view carries only that seat's own hand.
            assert all(m["state"]["my_seat"] == seat for m in states)

    run(case())


def test_simultaneous_reconnections_get_current_state_and_never_duplicate_an_action():
    async def case():
        service, game, _db, _sockets = await new_game()
        await to_playing(service, game)
        uid, seat = uid_for(game["state"]["turn"]), game["state"]["turn"]
        old = StallableSocket()
        old.stall()  # half-open after a network switch
        service.hub.sockets[uid] = {old}
        new_sockets = [StallableSocket() for _ in range(3)]
        for ws in new_sockets:
            service.hub.add(uid, ws)
        card = service.view_for(game, uid)["state"]["legal"][0]
        action = {"game_id": game["id"], "action": "play", "card": card}
        seq_before = game["state"]["seq"]
        # The same play arrives from every connection of this player at once (retries after reconnecting).
        replies = await asyncio.wait_for(asyncio.gather(*(service.handle(uid, dict(action)) for _ in range(4))), 2)
        assert game["state"]["seq"] == seq_before + 1  # applied exactly once
        assert sum(1 for r in replies if r is None) == 1
        await settle(*new_sockets)
        for ws in new_sockets:
            assert ws.states()[-1]["state"]["seq"] == game["state"]["seq"]
            assert card not in ws.states()[-1]["state"]["hand"]
        old.release()

    run(case())


def test_match_completion_settlement_medals_and_wallet_while_a_player_is_disconnected():
    """The final trick, the stored result and every reward push must complete while one player's
    connection is half-open; the player's pushes are recoverable (stored), never required for completion."""
    async def case():
        import test_ws_concurrency as reproduce
        service, game, db, _sockets = await new_game(target=1)
        stall = {}
        for seat in range(4):
            stall[uid_for(seat)] = StallableSocket()
            service.hub.sockets[uid_for(seat)] = {stall[uid_for(seat)]}
        service.medals = reproduce.SendingMedals(service.hub)
        pushed = []

        class Wallet:  # stands in for wallet.Wallet's coin push (wallet.py:265)
            async def push(self, uid):
                await service.hub.send(uid, {"type": "wallet", "coins": 1})
                pushed.append(uid)

        stall["u3"].stall()
        try:
            async def play_match():  # target 1: the first round decides the match
                while game.get("status") == "active":
                    await act_once(service, game)
            await asyncio.wait_for(play_match(), 10)
            for uid in ("u0", "u1", "u2", "u3"):
                await asyncio.wait_for(Wallet().push(uid), 1)
            assert game["state"]["phase"] == "match_over"
            assert game["status"] == "finished" and game.get("settlement")
            stored = await db.games.find_one({"id": game["id"]})
            assert stored["status"] == "finished" and stored["settlement"]["plan_id"] == game["settlement"]["plan_id"]
            assert pushed == ["u0", "u1", "u2", "u3"]
            for uid in ("u0", "u1", "u2"):
                await settle(stall[uid])
                assert any(m["type"] == "medals" for m in stall[uid].messages)
        finally:
            stall["u3"].release()

    run(case())


def test_multiple_matches_with_voice_and_spectators_never_wait_for_each_other():
    async def case():
        tables = []
        for _ in range(4):
            service, game, _db, _sockets = await new_game()
            socks = {}
            for seat in range(4):
                socks[uid_for(seat)] = StallableSocket()
                service.hub.sockets[uid_for(seat)] = {socks[uid_for(seat)]}
            watchers = [StallableSocket() for _ in range(3)]
            for i, ws in enumerate(watchers):
                service.spectators.add(game["id"], f"watch{i}", ws)
            await to_playing(service, game)
            tables.append((service, game, socks, watchers))
        # Table 0: a stalled player and a stalled spectator.
        tables[0][2]["u1"].stall()
        tables[0][3][0].stall()
        voice, vsockets, session_id, peers, *_ = await joined_voice()
        vsockets["p2"].stall()

        async def voice_traffic():
            for n in range(40):
                for target in ("p2", "p3", "p4"):
                    await voice.handle("p1", vsockets["p1"], {
                        "type": "voice_ice_candidate", "session_id": session_id, "to_peer_id": peers[target],
                        "connection_id": pair_connection_id(peers["p1"], peers[target]),
                        "candidate": {"candidate": f"candidate:{n} 1 udp 1 192.0.2.1 5000 typ host",
                                      "sdpMid": "0", "sdpMLineIndex": 0}})

        async def play(service, game):
            for _ in range(12):
                await act_once(service, game)

        started = time.perf_counter()
        await asyncio.wait_for(asyncio.gather(voice_traffic(), *(play(s, g) for s, g, _, _ in tables)), 5)
        assert time.perf_counter() - started < 5
        for service, game, socks, watchers in tables:
            healthy = [ws for uid, ws in socks.items() if not (service is tables[0][0] and uid == "u1")]
            await settle(*healthy, *watchers[1:])
            for ws in healthy:
                assert ws.states()[-1]["state"]["seq"] == game["state"]["seq"]
            for ws in watchers[1:]:
                assert [m for m in ws.messages if m["type"] == "spectator_state"][-1]["state"]["seq"] == game["state"]["seq"]
                assert not any("hands" in (m.get("state") or {}) for m in ws.messages)  # no private cards
        tables[0][2]["u1"].release()
        tables[0][3][0].release()
        vsockets["p2"].release()

    run(case())


# ---------------------------------------------------------------- voice authorization cache (option b)

def candidate(session_id, peers, sender, target, n=0):
    return {"type": "voice_ice_candidate", "session_id": session_id, "to_peer_id": peers[target],
            "connection_id": pair_connection_id(peers[sender], peers[target]),
            "candidate": {"candidate": f"candidate:{n} 1 udp 1 192.0.2.1 5000 typ host", "sdpMid": "0",
                          "sdpMLineIndex": 0}}


def test_signal_authorization_reads_are_reused_for_at_most_one_second():
    async def case():
        service, sockets, session_id, peers, db, users, _clock = await joined_voice()
        now = [1000.0]
        service._cache_clock = lambda: now[0]
        loads = []
        original = service.load_user

        async def counting(uid):
            loads.append(uid)
            return await original(uid)

        service.load_user = counting
        for n in range(10):
            await service.handle("p1", sockets["p1"], candidate(session_id, peers, "p1", "p2", n))
        assert loads.count("p1") == 1 and loads.count("p2") == 1
        now[0] += 1.01  # past the one-second limit: read again
        await service.handle("p1", sockets["p1"], candidate(session_id, peers, "p1", "p2", 11))
        assert loads.count("p1") == 2 and loads.count("p2") == 2
        await settle(sockets["p2"])
        assert len([m for m in sockets["p2"].messages if m["type"] == "voice_ice_candidate"]) == 11

    run(case())


def test_revoking_access_while_a_cached_authorization_exists_takes_effect_at_once():
    async def case():
        service, sockets, session_id, peers, db, users, _clock = await joined_voice()
        service._cache_clock = lambda: 1000.0  # frozen: the entry would never expire by itself
        await service.handle("p1", sockets["p1"], candidate(session_id, peers, "p1", "p2"))
        assert service._user_cache.get("p1")
        # The account is restricted; the server removes its voice through leave_user (invalidating the cache).
        users["p1"]["restricted"] = True
        await service.leave_user("p1")
        assert "p1" not in service._user_cache
        assert "p1" not in service.sessions["preview:ROOM1"]["members"]
        before = len([m for m in sockets["p2"].messages if m["type"] == "voice_ice_candidate"])
        await service.handle("p1", sockets["p1"], candidate(session_id, peers, "p1", "p2", 2))
        await settle(sockets["p2"], sockets["p1"])
        assert len([m for m in sockets["p2"].messages if m["type"] == "voice_ice_candidate"]) == before
        assert sockets["p1"].latest("voice_error")

    run(case())


def test_a_role_change_seat_change_or_room_close_invalidates_the_cache():
    async def case():
        service, sockets, session_id, peers, db, users, _clock = await joined_voice()
        service._cache_clock = lambda: 1000.0
        await service.handle("p1", sockets["p1"], candidate(session_id, peers, "p1", "p3"))
        assert service._room_cache and service._user_cache
        service.invalidate_user("p1")
        assert "p1" not in service._user_cache
        # A player leaves the room: both the room and that user are read again.
        await service.leave_room_user("ROOM1", "p3")
        assert "ROOM1" not in service._room_cache and "p3" not in service._user_cache
        await service.handle("p1", sockets["p1"], candidate(session_id, peers, "p1", "p2"))
        assert "ROOM1" in service._room_cache
        await service.revoke_admin_user("p1")
        assert "p1" not in service._user_cache
        await service.close_room("ROOM1")
        assert "ROOM1" not in service._room_cache

    run(case())


def test_authorization_fails_closed_and_errors_are_never_cached():
    async def case():
        service, sockets, session_id, peers, db, users, _clock = await joined_voice()
        service._cache_clock = lambda: 1000.0
        original = service.load_user
        failing = [True]

        async def flaky(uid):
            if failing[0]:
                raise RuntimeError("database unavailable")
            return await original(uid)

        service.load_user = flaky
        with pytest.raises(RuntimeError):
            await service.handle("p1", sockets["p1"], candidate(session_id, peers, "p1", "p2"))
        assert "p1" not in service._user_cache
        await settle(sockets["p2"])
        assert not [m for m in sockets["p2"].messages if m["type"] == "voice_ice_candidate"]
        failing[0] = False
        await service.handle("p1", sockets["p1"], candidate(session_id, peers, "p1", "p2"))
        await settle(sockets["p2"])
        assert [m for m in sockets["p2"].messages if m["type"] == "voice_ice_candidate"]

    run(case())


def test_presence_changes_still_read_authorization_every_time():
    async def case():
        service, sockets, session_id, peers, db, users, _clock = await joined_voice()
        service._cache_clock = lambda: 1000.0
        await service.handle("p1", sockets["p1"], candidate(session_id, peers, "p1", "p2"))
        users["p1"]["restricted"] = True  # changed in the database, with no notification at all
        await service.handle("p1", sockets["p1"], {"type": "voice_mute_changed", "session_id": session_id,
                                                   "muted": True})
        assert "p1" not in service.sessions["preview:ROOM1"]["members"]

    run(case())


# ---------------------------------------------------------------- inbound lanes (ws_connection.py)

class Inbox:
    def __init__(self):
        self.queue = asyncio.Queue()

    async def receive(self):
        item = await self.queue.get()
        if isinstance(item, BaseException):
            raise item
        return item


class Closed(Exception):
    pass


def lanes(handle_game, handle_voice, *, replaced=lambda: False):
    inbox, sent = Inbox(), []
    connection = Connection(receive=inbox.receive, is_replaced=replaced, on_replaced=lambda: asyncio.sleep(0),
                            allow=lambda: True, on_ping=lambda: sent.append({"type": "pong"}), send=sent.append,
                            handle_game=handle_game, handle_voice=handle_voice,
                            voice_overflow=lambda m: {"type": "voice_error"},
                            game_overflow=lambda m: {"type": "error", "message": "Slow down"},
                            closed_errors=(Closed,))
    return connection, inbox, sent


def test_ping_is_answered_while_a_voice_burst_and_a_slow_game_action_are_being_handled():
    async def case():
        gate = asyncio.Event()
        game_done, voice_done = [], []

        async def handle_game(msg):
            await gate.wait()  # e.g. a game action waiting for the database
            game_done.append(msg["n"])

        async def handle_voice(msg):
            await asyncio.sleep(0.01)  # 135 x 10 ms of authorization reads
            voice_done.append(msg["n"])

        connection, inbox, sent = lanes(handle_game, handle_voice)
        task = asyncio.create_task(connection.run(asyncio.Event()))
        for n in range(135):
            inbox.queue.put_nowait({"type": "voice_ice_candidate", "n": n})
        inbox.queue.put_nowait({"type": "game_action", "n": 1})
        started = time.perf_counter()
        inbox.queue.put_nowait({"type": "ping"})
        while {"type": "pong"} not in sent:
            await asyncio.sleep(0.001)
        assert time.perf_counter() - started < 0.1  # not after 135 x 10 ms, nor after the game action
        gate.set()
        inbox.queue.put_nowait(Closed())
        await asyncio.wait_for(task, 5)
        assert voice_done == list(range(135)) and game_done == [1]  # each lane in arrival order

    run(case())


def test_voice_join_waits_for_an_earlier_spectator_join_and_order_is_kept_per_lane():
    async def case():
        order = []

        async def handle_game(msg):
            await asyncio.sleep(0.05)
            order.append(msg["type"])

        async def handle_voice(msg):
            order.append(msg["type"])

        connection, inbox, _sent = lanes(handle_game, handle_voice)
        task = asyncio.create_task(connection.run(asyncio.Event()))
        inbox.queue.put_nowait({"type": "spectator_join"})
        inbox.queue.put_nowait({"type": "voice_join"})
        inbox.queue.put_nowait(Closed())
        await asyncio.wait_for(task, 2)
        assert order == ["spectator_join", "voice_join"]

    run(case())


def test_lanes_are_bounded_and_a_replaced_session_is_never_acted_for():
    async def case():
        gate = asyncio.Event()
        handled = []

        async def handle_game(msg):
            await gate.wait()
            handled.append(msg["n"])

        replaced = [False]
        connection, inbox, sent = lanes(handle_game, handle_game, replaced=lambda: replaced[0])
        task = asyncio.create_task(connection.run(asyncio.Event()))
        for n in range(200):
            inbox.queue.put_nowait({"type": "game_action", "n": n})
        while inbox.queue.qsize():
            await asyncio.sleep(0)
        assert len(connection.game.items) <= 64
        assert {"type": "error", "message": "Slow down"} in sent
        replaced[0] = True  # a newer login took over while these were waiting
        gate.set()
        inbox.queue.put_nowait(Closed())
        await asyncio.wait_for(task, 5)
        assert len(handled) <= 1  # at most the one already being handled

    run(case())


def test_a_dead_connection_ends_the_reader_and_the_lanes_finish_cleanly():
    async def case():
        handled = []

        async def handle_game(msg):
            handled.append(msg["n"])

        connection, inbox, _sent = lanes(handle_game, handle_game)
        dead = asyncio.Event()
        task = asyncio.create_task(connection.run(dead))
        inbox.queue.put_nowait({"type": "game_action", "n": 1})
        await asyncio.sleep(0.01)
        dead.set()  # the outbox declared the connection dead (slow consumer)
        await asyncio.wait_for(task, 2)
        assert handled == [1] and connection.end_reason == "outbox_dead"

    run(case())


# ---------------------------------------------------------------- final review hardening (2026-12-04)

def test_a_replaced_snapshot_is_removed_from_the_queue_and_its_memory_released():
    async def case():
        ws = StallableSocket()
        ws.stall()
        box = ws_outbox.outbox_for(ws)
        box.enqueue({"type": "medals", "round": 1})
        await asyncio.sleep(0)  # the writer holds "medals" (stalled); everything else waits in the queue
        big = "x" * 50_000
        for seq in range(200):
            box.enqueue({"type": "game_state", "game_id": "g", "state": {"seq": seq, "pad": big}})
        # One waiting snapshot, not 200 retained ones: the queue and the byte count hold only the newest.
        assert len(box._items) == 1 and box.depth == 1
        assert box._bytes < 60_000
        ws.release()
        await box.flush(1)
        assert [m.get("state", {}).get("seq") for m in ws.messages] == [None, 199]
        assert box._bytes == 0

    run(case())


def test_all_queues_together_are_bounded_and_the_largest_backlog_is_closed_first(monkeypatch):
    import gc

    async def case():
        gc.collect()  # outboxes left by earlier tests in this process (never closed by an endpoint)
        start = ws_outbox.total_queued_bytes()
        monkeypatch.setattr(ws_outbox, "MAX_TOTAL_QUEUED_BYTES", start + 200_000)
        hog, modest, healthy = StallableSocket(), StallableSocket(), StallableSocket()
        hog.stall()
        modest.stall()
        boxes = {name: ws_outbox.outbox_for(ws) for name, ws in
                 (("hog", hog), ("modest", modest), ("healthy", healthy))}
        pad = "y" * 10_000
        for n in range(15):
            assert boxes["hog"].enqueue({"type": "chat", "n": n, "pad": pad})
        for n in range(3):
            assert boxes["modest"].enqueue({"type": "chat", "n": n, "pad": pad})
        await asyncio.sleep(0)
        # Over the budget: the connection with the most waiting is closed (1013), not the one that sends now.
        assert boxes["healthy"].enqueue({"type": "chat", "pad": pad * 6})  # 140k + 20k waiting + 60k > 200k
        assert boxes["hog"].dead and boxes["hog"].close_reason == "memory_pressure"
        assert boxes["hog"].close_code == ws_outbox.SLOW_CONSUMER_CLOSE
        assert not boxes["modest"].dead and not boxes["healthy"].dead
        assert ws_outbox.total_queued_bytes() <= ws_outbox.MAX_TOTAL_QUEUED_BYTES
        await boxes["healthy"].flush(1)
        hog.release()
        modest.release()
        await boxes["modest"].flush(1)
        assert ws_outbox.total_queued_bytes() == start  # every byte accounted for after delivery and close

    run(case())


def test_the_total_is_released_when_a_connection_is_collected_with_messages_still_queued():
    import gc

    async def case():
        gc.collect()
        start = ws_outbox.total_queued_bytes()
        ws = StallableSocket()
        ws.stall()
        box = ws_outbox.outbox_for(ws)
        box.enqueue({"type": "chat", "pad": "z" * 1000})
        box.enqueue({"type": "chat", "pad": "z" * 1000})
        await asyncio.sleep(0)
        assert ws_outbox.total_queued_bytes() > start
        box._task.cancel()
        await asyncio.sleep(0)
        assert box._task is None  # a finished writer is not retained
        del box, ws
        gc.collect()
        assert ws_outbox.total_queued_bytes() == start

    run(case())


def test_revoked_spectator_access_withdraws_views_still_waiting_for_that_connection():
    from game_service import SpectatorHub

    async def case():
        hub = SpectatorHub()
        watcher = StallableSocket()
        hub.add("g1", "w1", watcher)
        watcher.stall()
        box = ws_outbox.outbox_for(watcher)
        box.enqueue({"type": "chat", "n": 0})  # in flight when the revocation happens
        await asyncio.sleep(0)
        await hub.broadcast("g1", {"type": "spectator_state", "game_id": "g1", "state": {"seq": 5}})
        box.enqueue({"type": "admin_private_cards", "game_id": "g1", "seq": 5, "hands": []})
        assert box.depth == 2
        await hub.revoke("g1")
        watcher.release()
        await box.flush(1)
        # Nothing built before the revocation is written after it; the notice itself is.
        assert [m["type"] for m in watcher.messages] == ["chat", "spectator_access_revoked"]

    run(case())


def test_ending_a_private_card_grant_withdraws_hands_still_waiting_for_that_view():
    async def case():
        service, game, _db, _sockets = await new_game()
        view = StallableSocket()
        view.stall()
        box = ws_outbox.outbox_for(view)
        box.enqueue({"type": "chat", "n": 0})
        await asyncio.sleep(0)
        box.enqueue({"type": "admin_private_cards", "game_id": game["id"], "seq": 1, "hands": [["AS"]]})
        grant = {"game_id": game["id"], "ws": view}
        service.privileged.grants[("cards", "admin1")] = grant
        await service._end_privileged([("cards", "admin1", grant)], "permission revoked")
        view.release()
        await box.flush(1)
        assert [m["type"] for m in view.messages] == ["chat", "admin_private_cards_cleared"]

    run(case())


def test_close_runs_once_waits_for_the_writer_and_survives_a_cancelled_caller():
    async def case():
        class Closing(StallableSocket):
            def __init__(self):
                super().__init__()
                self.closes, self.writing_during_close = 0, False

            async def send_json(self, message):
                self.writing = True
                try:
                    await super().send_json(message)
                finally:
                    self.writing = False

            async def close(self, code=1000):
                self.writing_during_close = self.writing_during_close or getattr(self, "writing", False)
                self.closes += 1
                await asyncio.sleep(0.01)

        ws = Closing()
        ws.stall()
        box = ws_outbox.outbox_for(ws)
        box.enqueue({"type": "chat"})
        await asyncio.sleep(0)  # a write is in progress (stalled)
        first = asyncio.create_task(box.aclose(4409, flush_timeout=0.05))
        second = asyncio.create_task(box.aclose(4409))
        await asyncio.sleep(0)
        first.cancel()  # the caller goes away: the close still completes
        await asyncio.gather(first, second, return_exceptions=True)
        await box._close_task
        assert ws.closes == 1 and not ws.writing_during_close
        assert box._task is None or box._task.done()
        ws.release()

    run(case())


def candidates_to(ws):
    return [m for m in ws.messages if m["type"] == "voice_ice_candidate"]


def test_a_read_that_races_an_invalidation_is_never_used_not_even_for_its_own_signal():
    async def case():
        service, sockets, session_id, peers, db, users, _clock = await joined_voice()
        service._cache_clock = lambda: 1000.0
        original = service.load_user
        reading = asyncio.Event()
        proceed = asyncio.Event()
        first = [True]

        async def slow(uid):
            user = await original(uid)
            if uid == "p1" and first[0]:
                first[0] = False  # this read predates the restriction
                reading.set()
                await proceed.wait()
            return user

        service.load_user = slow
        signal = asyncio.create_task(service.handle("p1", sockets["p1"], candidate(session_id, peers, "p1", "p2")))
        await reading.wait()
        users["p1"]["restricted"] = True
        service.invalidate_user("p1")  # the restriction lands while the read is in flight
        proceed.set()
        await signal
        await settle(sockets["p1"], sockets["p2"])
        # The raced read was discarded and read again: the restriction is seen, nothing is forwarded, the member
        # is removed (fail closed). The pre-restriction read is never cached (at most the denial is).
        assert not candidates_to(sockets["p2"])
        assert "p1" not in service.sessions["preview:ROOM1"]["members"]
        assert service._user_cache.get("p1", (0, None))[1] is None

    run(case())


def test_a_revocation_between_authorization_and_forwarding_is_caught_at_the_forwarding_boundary():
    async def case():
        service, sockets, session_id, peers, db, users, _clock = await joined_voice()
        service._cache_clock = lambda: 1000.0
        # Warm the cache: the next signal is authorized entirely from cached reads.
        await service.handle("p1", sockets["p1"], candidate(session_id, peers, "p1", "p2", 0))
        await settle(sockets["p2"])
        assert len(candidates_to(sockets["p2"])) == 1
        original_lookup = service.games.lookup
        calls = [0]

        async def revoking_lookup(game_id):
            calls[0] += 1
            game = await original_lookup(game_id)
            if calls[0] == 2:  # the recipient's check: the sender is restricted right now
                users["p1"]["restricted"] = True
                service.invalidate_user("p1")
            return game

        service.games.lookup = revoking_lookup
        await service.handle("p1", sockets["p1"], candidate(session_id, peers, "p1", "p2", 1))
        await settle(sockets["p1"], sockets["p2"])
        assert len(candidates_to(sockets["p2"])) == 1  # the second signal was not forwarded
        assert "p1" not in service.sessions["preview:ROOM1"]["members"]

    run(case())


def test_a_recipient_revoked_during_authorization_receives_nothing():
    async def case():
        service, sockets, session_id, peers, db, users, _clock = await joined_voice()
        original_lookup = service.games.lookup
        calls = [0]

        async def revoking_lookup(game_id):
            calls[0] += 1
            game = await original_lookup(game_id)
            if calls[0] == 2:
                users["p2"]["restricted"] = True
                service.invalidate_user("p2")
            return game

        service.games.lookup = revoking_lookup
        await service.handle("p1", sockets["p1"], candidate(session_id, peers, "p1", "p2"))
        await settle(sockets["p1"], sockets["p2"])
        assert not candidates_to(sockets["p2"])
        assert "p2" not in service.sessions["preview:ROOM1"]["members"]
        assert "p1" in service.sessions["preview:ROOM1"]["members"]
        assert sockets["p1"].latest("voice_error")

    run(case())


def test_permissions_changing_during_every_check_refuse_the_signal_without_removing_anyone():
    async def case():
        service, sockets, session_id, peers, db, users, _clock = await joined_voice()
        original = service.load_user

        async def churning(uid):
            user = await original(uid)
            service.invalidate_room("UNRELATED")  # some permission changes during every read
            return user

        service.load_user = churning
        await service.handle("p1", sockets["p1"], {**candidate(session_id, peers, "p1", "p2"), "signal_id": "s-1"})
        await settle(sockets["p1"], sockets["p2"])
        assert not candidates_to(sockets["p2"])
        error = sockets["p1"].latest("voice_error")
        assert error.get("signal_id") == "s-1"
        assert set(service.sessions["preview:ROOM1"]["members"]) == {"p1", "p2", "p3", "p4"}
        assert not service._user_cache and not service._room_cache

    run(case())


def test_concurrent_signals_and_a_revocation_never_forward_after_the_revocation():
    async def case():
        service, sockets, session_id, peers, db, users, _clock = await joined_voice()
        original = service.load_user

        async def slow(uid):
            await asyncio.sleep(0.001)
            return await original(uid)

        service.load_user = slow
        revoked = [False]
        after_revocation = []
        forwarded = [0]
        midway = asyncio.Event()
        original_send = service._send

        async def recording_send(ws, payload):
            if payload.get("type") == "voice_ice_candidate":
                if revoked[0]:
                    after_revocation.append(payload)
                forwarded[0] += 1
                if forwarded[0] == 5:
                    midway.set()
            return await original_send(ws, payload)

        service._send = recording_send

        async def revoke_midway():
            await midway.wait()
            users["p1"]["restricted"] = True
            service.invalidate_user("p1")  # the permission change, then the server's own cleanup
            revoked[0] = True
            await service.leave_user("p1")

        signals = [service.handle("p1", sockets["p1"], candidate(session_id, peers, "p1", target, n))
                   for n in range(20) for target in ("p2", "p3", "p4")]
        await asyncio.gather(revoke_midway(), *signals, return_exceptions=True)
        await settle(*sockets.values())
        delivered = sum(len(candidates_to(sockets[t])) for t in ("p2", "p3", "p4"))
        assert 0 < delivered < 60  # some went out before the revocation, none after
        assert after_revocation == []
        assert "p1" not in service.sessions["preview:ROOM1"]["members"]

    run(case())


def test_an_oversized_inbound_message_ends_the_connection_before_it_is_parsed_or_queued():
    from starlette.websockets import WebSocket
    import ws_connection

    async def case():
        frames = [{"type": "websocket.connect"},
                  {"type": "websocket.receive", "text": '{"type":"ping"}'},
                  {"type": "websocket.receive", "text": '{"type":"chat","t":"' + "a" * 70_000 + '"}'}]
        sent = []

        async def receive():
            return frames.pop(0)

        async def send(message):
            sent.append(message)

        ws = WebSocket({"type": "websocket", "path": "/api/ws", "headers": []}, receive, send)
        await ws.accept()
        assert await ws_connection.receive_limited(ws) == {"type": "ping"}
        with pytest.raises(ws_connection.MessageTooLarge):
            await ws_connection.receive_limited(ws)

        handled = []

        async def oversized():
            raise ws_connection.MessageTooLarge()

        connection = Connection(receive=oversized, is_replaced=lambda: False, on_replaced=lambda: asyncio.sleep(0),
                                allow=lambda: True, on_ping=lambda: None, send=handled.append,
                                handle_game=lambda m: handled.append(m), handle_voice=lambda m: handled.append(m),
                                voice_overflow=lambda m: m, game_overflow=lambda m: m)
        await asyncio.wait_for(connection.run(asyncio.Event()), 2)
        assert connection.end_reason == "message_too_large" and not handled

    run(case())


def test_a_send_after_the_endpoint_ended_never_revives_the_connection():
    async def case():
        ws = StallableSocket()
        ws.stall()
        box = ws_outbox.outbox_for(ws)
        box.enqueue({"type": "chat"})
        await asyncio.sleep(0)
        ws_outbox.discard(ws)  # the endpoint has ended
        assert box.dead and box.depth == 0
        # e.g. a voice signal authorized just before the member left, sent just after:
        assert await ws_outbox.send_and_yield(ws, {"type": "voice_ice_candidate"}) is False
        await asyncio.sleep(0)  # the cancelled writer finishes
        assert ws_outbox.existing(ws) is box and box._task is None
        never_seen = StallableSocket()
        ws_outbox.discard(never_seen)  # an endpoint that ended before anything was queued
        assert ws_outbox.send(never_seen, {"type": "hello"}) is False
        ws.release()

    run(case())
