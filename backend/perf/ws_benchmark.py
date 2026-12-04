"""In-process multiplayer/WebSocket benchmark (no network, no database server, nothing external).

Drives the real GameService and VoiceService with simulated clients and simulated database latency, so the
same scenarios can be run against two revisions of the code under identical conditions:

    python perf/ws_benchmark.py            # from backend/, prints one JSON document

Every operation is capped at CAP seconds: a call that would have waited longer (a stalled client) counts as a
timeout and is cancelled, so a run always finishes. Times are milliseconds.
"""
import asyncio
import copy
import json
import os
import random
import statistics
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve()
BACKEND = HERE.parents[1]
sys.path.insert(0, str(BACKEND))
sys.path.insert(0, str(BACKEND / "tests"))

from voice import pair_connection_id  # noqa: E402
from test_gameplay_service import act_once, new_game  # noqa: E402
from test_voice_chat import build_service  # noqa: E402

CAP = 5.0
DB_LATENCY = 0.005          # per database operation (gameplay)
VOICE_DB_LATENCY = 0.020    # per database read (voice authorization), a typical VPS -> Atlas round trip
MATCHES = 8
SEED = 20261203


class SimSocket:
    """A client connection: each send takes ``delay`` seconds; ``stalled`` never completes (half-open)."""

    def __init__(self, delay=0.002, stalled=False, jitter=0.0):
        self.delay, self.stalled, self.jitter = delay, stalled, jitter
        self.messages = 0

    async def send_json(self, message):
        json.dumps(message)
        if self.stalled:
            await asyncio.Event().wait()
        await asyncio.sleep(self.delay + (random.random() * self.jitter if self.jitter else 0))
        self.messages += 1


def with_latency(db, latency, counter=None):
    for name in ("games", "game_events", "matches", "rooms", "users"):
        coll = getattr(db, name, None)
        if coll is None:
            continue
        for method in ("find_one", "update_one", "insert_one", "update_many", "delete_one",
                       "find_one_and_update", "count_documents", "replace_one"):
            original = getattr(coll, method, None)
            if original is None:
                continue

            async def slow(*args, _original=original, **kwargs):
                if counter is not None:
                    counter[0] += 1
                await asyncio.sleep(latency)
                return await _original(*args, **kwargs)

            setattr(coll, method, slow)


class LagMonitor:
    def __init__(self, interval=0.05):
        self.interval, self.samples, self.task = interval, [], None

    async def _run(self):
        loop = asyncio.get_running_loop()
        while True:
            start = loop.time()
            await asyncio.sleep(self.interval)
            self.samples.append(max(0.0, loop.time() - start - self.interval))

    def start(self):
        self.task = asyncio.create_task(self._run())

    async def stop(self):
        self.task.cancel()
        try:
            await self.task
        except asyncio.CancelledError:
            pass
        return summary(self.samples)


def summary(values):
    if not values:
        return {"n": 0}
    ordered = sorted(values)
    pick = lambda q: ordered[min(len(ordered) - 1, int(q * len(ordered)))]  # noqa: E731
    return {"n": len(values), "p50": round(pick(0.5) * 1000, 1), "p95": round(pick(0.95) * 1000, 1),
            "max": round(ordered[-1] * 1000, 1), "mean": round(statistics.fmean(values) * 1000, 1)}


async def timed(coro, latencies, timeouts):
    started = time.perf_counter()
    try:
        await asyncio.wait_for(coro, CAP)
    except asyncio.TimeoutError:
        timeouts[0] += 1
    latencies.append(time.perf_counter() - started)


async def play_round(service, game, latencies, timeouts, deadline):
    stuck = 0
    while game["state"]["phase"] not in ("round_over", "match_over") and time.perf_counter() < deadline:
        before = (game["state"].get("seq"), game.get("turn_phase"))
        await timed(act_once(service, game), latencies, timeouts)
        if (game["state"].get("seq"), game.get("turn_phase")) == before:
            stuck += 1  # no progress (e.g. the deal is still waiting for a stalled client's confirmation)
            if stuck >= 10:
                break
            await asyncio.sleep(0.05)
        else:
            stuck = 0
    return game["state"]["phase"] in ("round_over", "match_over")


async def gameplay(slow=None):
    """MATCHES concurrent matches, one round each. slow: None, "lossy" (one client per match takes 1.5 s per
    message) or "half_open" (one client per match never completes a send)."""
    lag = LagMonitor()
    lag.start()
    tables = []
    for _ in range(MATCHES):
        service, game, db, _sockets = await new_game()
        with_latency(db, DB_LATENCY)
        sims = {}
        for seat in range(4):
            uid = f"u{seat}"
            sims[uid] = SimSocket(delay=0.002, jitter=0.004)
            service.hub.sockets[uid] = {sims[uid]}
        if slow == "lossy":
            sims["u2"].delay = 1.5
        elif slow == "half_open":
            sims["u2"].stalled = True
        tables.append((service, game))
    latencies, timeouts = [], [0]
    started = time.perf_counter()
    deadline = started + 120
    finished = await asyncio.gather(*(play_round(s, g, latencies, timeouts, deadline) for s, g in tables))
    wall = time.perf_counter() - started
    loop_lag = await lag.stop()
    for service, _game in tables:
        for task in list(service.bot_tasks.values()) + list(service.timers.values()):
            task.cancel()
    return {"actions": summary(latencies), "timeouts": timeouts[0], "rounds_completed": sum(finished),
            "wall_seconds": round(wall, 2), "event_loop_lag": loop_lag}


async def voice_burst(stalled_member=False):
    """Ten participants; one joining desktop forwards 15 ICE candidates to each of 9 peers (135 signals) in
    order, as its receive loop does. Meanwhile another participant changes speaking state 10 times."""
    lag = LagMonitor()
    lag.start()
    service, _games, db, users, _clock = build_service(participant_limit=10, seats=4)
    # Spectators (6) and players (4): every member is a player or an authorized watcher.
    for i in range(5, 11):
        users[f"p{i}"] = {"username": f"player{i}", "display_name": f"P{i}", "role": "member"}
    db.rooms.documents[0]["seats"] = [f"p{i}" for i in range(1, 11)]
    _games.docs["game-1"]["players"] = [{"user_id": f"p{i}", "seat": i - 1} for i in range(1, 11)]
    sockets = {f"p{i}": SimSocket(delay=0.002) for i in range(1, 11)}
    for uid, ws in sockets.items():
        await service.handle(uid, ws, {"type": "voice_join", "game_id": "game-1"})
    members = service.sessions["preview:ROOM1"]["members"]
    session_id = next(iter(members.values())) and service.sessions["preview:ROOM1"]["session_id"]
    peers = {uid: m["peer_id"] for uid, m in members.items()}
    reads = [0]
    original_find, original_load = db.rooms.find_one, service.load_user

    async def slow_find(*a, **k):
        reads[0] += 1
        await asyncio.sleep(VOICE_DB_LATENCY)
        return await original_find(*a, **k)

    async def slow_load(uid):
        reads[0] += 1
        await asyncio.sleep(VOICE_DB_LATENCY)
        return await original_load(uid)

    db.rooms.find_one, service.load_user = slow_find, slow_load
    if stalled_member:
        sockets["p10"].stalled = True
    joiner = "p1"
    burst = [{"type": "voice_ice_candidate", "session_id": session_id, "to_peer_id": peers[t],
              "connection_id": pair_connection_id(peers[joiner], peers[t]),
              "candidate": {"candidate": f"candidate:{n} 1 udp 1 192.0.2.1 5000 typ host", "sdpMid": "0",
                            "sdpMLineIndex": 0}}
             for n in range(15) for t in sockets if t != joiner]
    # The service rate limit (100 / 10 s) is not what is measured here.
    import voice as voice_module
    old_limit = voice_module.RATE_LIMIT
    voice_module.RATE_LIMIT = 10_000
    burst_latency, other_latency, timeouts = [], [], [0]

    async def run_burst():
        started = time.perf_counter()
        for msg in burst:
            await timed(service.handle(joiner, sockets[joiner], msg), [], timeouts)
        burst_latency.append(time.perf_counter() - started)

    async def other_speaker():
        for i in range(10):
            await timed(service.handle("p2", sockets["p2"], {"type": "voice_speaking_changed", "session_id": session_id,
                                                              "speaking": i % 2 == 0}), other_latency, timeouts)
            await asyncio.sleep(0.05)

    try:
        await asyncio.wait_for(asyncio.gather(run_burst(), other_speaker()), 600)
    finally:
        voice_module.RATE_LIMIT = old_limit
    loop_lag = await lag.stop()
    return {"signals": len(burst), "burst_seconds": round(burst_latency[0], 2) if burst_latency else None,
            "db_reads": reads[0], "other_member_presence_change": summary(other_latency),
            "timeouts": timeouts[0], "event_loop_lag": loop_lag}


async def main():
    random.seed(SEED)
    results = {"revision": os.environ.get("BENCH_LABEL", "working tree"), "cap_seconds": CAP,
               "matches": MATCHES, "db_latency_ms": DB_LATENCY * 1000, "voice_db_latency_ms": VOICE_DB_LATENCY * 1000}
    results["healthy"] = await gameplay()
    results["lossy_client_1_5s"] = await gameplay("lossy")
    results["half_open_client"] = await gameplay("half_open")
    results["voice_burst"] = await voice_burst()
    results["voice_burst_with_stalled_member"] = await voice_burst(stalled_member=True)
    print(json.dumps(results, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
