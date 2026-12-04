"""Sustained in-process load test (no network, no database server, nothing external).

    python perf/ws_soak.py                 # from backend/; SOAK_SECONDS (default 120) sets the duration

For SOAK_SECONDS it keeps running, concurrently:
- MATCHES tables, each playing match after match (target 1, so every match ends with its settlement, medals and
  wallet path), with simulated database latency, three spectators per match, one slow client (300 ms per
  write) on every third table, one half-open client (never completes a write) on every fourth table and one
  half-open spectator on every second table;
- repeated reconnections: every 0.1-0.5 s a random player of each table reconnects (sometimes two at once), with
  the old connection closed and the new one resynchronized; half-open clients that the server closed (1013)
  come back as new half-open connections;
- VOICE_ROOMS voice rooms of 10 members each: continuous ICE signalling through the real inbound lanes
  (ws_connection.py), a member leaving and rejoining every 2 s, one stalled member per room, and a ping
  every 250 ms whose answer time is measured.

Reports peak memory, CPU, event-loop lag, action and ping latency, outbox depths and bytes, and what is left
(tasks, outboxes, queued bytes) after everything has been closed. Times are milliseconds.
"""
import asyncio
import gc
import json
import os
import random
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve()
BACKEND = HERE.parents[1]
sys.path.insert(0, str(BACKEND))
sys.path.insert(0, str(BACKEND / "tests"))
sys.path.insert(0, str(HERE.parent))

import ws_outbox  # noqa: E402
from perf_metrics import METRICS  # noqa: E402
from voice import pair_connection_id  # noqa: E402
from ws_connection import Connection  # noqa: E402
from test_gameplay_service import new_game  # noqa: E402
from test_voice_chat import build_service  # noqa: E402
from ws_benchmark import DB_LATENCY, VOICE_DB_LATENCY, LagMonitor, SimSocket, play_round, summary, with_latency  # noqa: E402

DURATION = float(os.environ.get("SOAK_SECONDS", "120"))
MATCHES = int(os.environ.get("SOAK_MATCHES", "12"))
VOICE_ROOMS = int(os.environ.get("SOAK_VOICE_ROOMS", "4"))
SEED = 20261204


# ---------------------------------------------------------------- process measurements

def memory_bytes():
    """(current, peak) resident memory of this process."""
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        class Counters(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                        ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                        ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t)]

        counters = Counters()
        counters.cb = ctypes.sizeof(Counters)
        kernel32, psapi = ctypes.WinDLL("kernel32"), ctypes.WinDLL("psapi")
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD]
        psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
        if not psapi.GetProcessMemoryInfo(kernel32.GetCurrentProcess(), ctypes.byref(counters), counters.cb):
            raise OSError("GetProcessMemoryInfo failed")
        return counters.WorkingSetSize, counters.PeakWorkingSetSize
    import resource
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024
    try:
        with open("/proc/self/statm") as statm:
            current = int(statm.read().split()[1]) * os.sysconf("SC_PAGE_SIZE")
    except OSError:
        current = peak
    return current, peak


def mib(value):
    return round(value / (1024 * 1024), 1)


class Stats:
    def __init__(self):
        self.actions, self.pings = [], []
        self.timeouts = [0]
        self.matches_completed = 0
        self.reconnects = 0
        self.simultaneous_reconnects = 0
        self.spectator_reconnects = 0
        self.half_open_reconnects = 0
        self.voice_signals = 0
        self.voice_rejoins = 0
        self.errors = 0


# ---------------------------------------------------------------- tables

def reconnect(service, game, uid, sim):
    """A client reconnects: the old connection is closed and dropped, the new one gets the current state."""
    for old in list(service.hub.sockets.get(uid, ())):
        box = ws_outbox.existing(old)
        if box is not None:
            box.fail("closed", None)
        ws_outbox.discard(old)
    service.hub.sockets[uid] = {sim}
    ws_outbox.send(sim, service.view_for(game, uid))


def new_sim(slow=False, stalled=False, origin="?"):
    sim = SimSocket(delay=0.3 if slow else 0.002, jitter=0.004, stalled=stalled)
    sim.origin = origin
    return sim


async def table(index, stats, stop, rng):
    while not stop.is_set():
        service, game, db, _sockets = await new_game(target=1)
        with_latency(db, DB_LATENCY)
        gid = game["id"]
        kinds = {f"u{seat}": {} for seat in range(4)}
        if index % 3 == 0:
            kinds["u2"] = {"slow": True}
        if index % 4 == 1:
            kinds["u3"] = {"stalled": True}
        for uid, kind in kinds.items():
            for old in list(service.hub.sockets.get(uid, ())):
                ws_outbox.discard(old)
            service.hub.sockets[uid] = {new_sim(**kind, origin="table-start")}
        watchers = {}
        for k in range(3):
            watchers[f"w{k}"] = new_sim(stalled=(k == 2 and index % 2 == 0), origin="watcher-start")
            service.spectators.add(gid, f"w{k}", watchers[f"w{k}"])

        async def reconnector():
            while not stop.is_set():
                await asyncio.sleep(rng.uniform(0.1, 0.5))  # a match lasts about a second here
                if game.get("status") != "active":
                    return
                uids = rng.sample(sorted(kinds), 2 if rng.random() < 0.2 else 1)
                if len(uids) == 2:
                    stats.simultaneous_reconnects += 1
                for uid in uids:
                    reconnect(service, game, uid, new_sim(**kinds[uid], origin="reconnect"))
                    stats.reconnects += 1
                # Half-open clients the server closed (1013) come back, half-open again.
                for uid, kind in kinds.items():
                    for ws in list(service.hub.sockets.get(uid, ())):
                        box = ws_outbox.existing(ws)
                        if box is not None and box.dead:
                            reconnect(service, game, uid, new_sim(**kind, origin="half-open"))
                            stats.half_open_reconnects += 1
                if rng.random() < 0.3:
                    name = rng.choice(sorted(watchers))
                    old = watchers[name]
                    box = ws_outbox.existing(old)
                    if box is not None:
                        box.fail("closed", None)
                    ws_outbox.discard(old)
                    service.spectators.remove(gid, name, old)
                    watchers[name] = new_sim(stalled=old.stalled, origin="watcher-reconnect")
                    service.spectators.add(gid, name, watchers[name])
                    stats.spectator_reconnects += 1

        helper = asyncio.create_task(reconnector())
        try:
            # Target 1: the first round decides the match.
            await play_round(service, game, stats.actions, stats.timeouts, time.perf_counter() + 60)
            if game["state"]["phase"] == "match_over":
                stats.matches_completed += 1
        except Exception:  # noqa: BLE001 - counted; the soak goes on
            stats.errors += 1
        finally:
            helper.cancel()
            await asyncio.gather(helper, return_exceptions=True)
            for task in list(service.bot_tasks.values()) + list(service.timers.values()):
                task.cancel()
            # Every connection of this match ends the way the endpoint ends it.
            sockets = [ws for group in service.hub.sockets.values() for ws in group] + list(watchers.values())
            for ws in sockets:
                box = ws_outbox.existing(ws)
                if box is not None and not box.dead:
                    box.fail("ended", None)
                ws_outbox.discard(ws)


# ---------------------------------------------------------------- voice rooms

async def voice_room(index, stats, stop, rng):
    service, _games, db, users, _clock = build_service(participant_limit=10, seats=4)
    for i in range(5, 11):
        users[f"p{i}"] = {"username": f"player{i}", "display_name": f"P{i}", "role": "member"}
    db.rooms.documents[0]["seats"] = [f"p{i}" for i in range(1, 11)]
    _games.docs["game-1"]["players"] = [{"user_id": f"p{i}", "seat": i - 1} for i in range(1, 11)]
    original_find, original_load = db.rooms.find_one, service.load_user

    async def slow_find(*a, **k):
        await asyncio.sleep(VOICE_DB_LATENCY)
        return await original_find(*a, **k)

    async def slow_load(uid):
        await asyncio.sleep(VOICE_DB_LATENCY)
        return await original_load(uid)

    db.rooms.find_one, service.load_user = slow_find, slow_load
    sockets = {f"p{i}": new_sim(stalled=(i == 10), origin="voice-start") for i in range(1, 11)}
    for uid, ws in sockets.items():
        await service.handle(uid, ws, {"type": "voice_join", "game_id": "game-1"})

    # p1's connection goes through the real inbound lanes; its pings are measured.
    inbox = asyncio.Queue()
    pongs = asyncio.Queue()

    async def receive():
        return await inbox.get()

    async def handle_voice(msg):
        await service.handle("p1", sockets["p1"], msg)

    connection = Connection(
        receive=receive, is_replaced=lambda: False, on_replaced=lambda: asyncio.sleep(0), allow=lambda: True,
        on_ping=lambda: pongs.put_nowait(time.perf_counter()), send=lambda m: None,
        handle_game=lambda m: asyncio.sleep(0), handle_voice=handle_voice,
        voice_overflow=lambda m: m, game_overflow=lambda m: m)
    dead = asyncio.Event()
    lanes = asyncio.create_task(connection.run(dead))

    def peers():
        session = service.sessions.get("preview:ROOM1") or {}
        return session.get("session_id"), {uid: m["peer_id"] for uid, m in session.get("members", {}).items()}

    def ice(sender, target, peer_ids, session_id, n):
        return {"type": "voice_ice_candidate", "session_id": session_id, "to_peer_id": peer_ids[target],
                "connection_id": pair_connection_id(peer_ids[sender], peer_ids[target]),
                "candidate": {"candidate": f"candidate:{n} 1 udp 1 192.0.2.1 5000 typ host", "sdpMid": "0",
                              "sdpMLineIndex": 0}}

    async def p1_signals():
        n = 0
        while not stop.is_set():
            session_id, peer_ids = peers()
            if "p1" in peer_ids:
                for target in [t for t in peer_ids if t != "p1"]:
                    inbox.put_nowait(ice("p1", target, peer_ids, session_id, n))
                    stats.voice_signals += 1
                    n += 1
            await asyncio.sleep(0.05)

    async def pinger():
        while not stop.is_set():
            sent = time.perf_counter()
            inbox.put_nowait({"type": "ping"})
            answered = await pongs.get()
            stats.pings.append(answered - sent)
            await asyncio.sleep(0.25)

    async def others():
        n = 0
        while not stop.is_set():
            session_id, peer_ids = peers()
            members = [u for u in peer_ids if u != "p1"]
            if len(members) >= 2:
                sender, target = rng.sample(members, 2)
                try:
                    await service.handle(sender, sockets[sender], ice(sender, target, peer_ids, session_id, n))
                    stats.voice_signals += 1
                except Exception:  # noqa: BLE001
                    stats.errors += 1
                n += 1
            await asyncio.sleep(0.005)

    async def churn():
        while not stop.is_set():
            await asyncio.sleep(2.0)
            uid = rng.choice([f"p{i}" for i in range(2, 11)])
            await service.handle(uid, sockets[uid], {"type": "voice_leave", "game_id": "game-1"})
            old = sockets[uid]
            await service.leave_socket(old)  # what the endpoint does when a connection ends
            ws_outbox.discard(old)
            sockets[uid] = new_sim(stalled=old.stalled, origin="voice-rejoin")
            await service.handle(uid, sockets[uid], {"type": "voice_join", "game_id": "game-1"})
            stats.voice_rejoins += 1

    import voice as voice_module
    voice_module.RATE_LIMIT = 1_000_000  # the per-user rate limit is not what is measured
    workers = [asyncio.create_task(job()) for job in (p1_signals, pinger, others, churn)]
    await stop.wait()
    for task in workers:
        task.cancel()
    await asyncio.gather(*workers, return_exceptions=True)
    dead.set()
    await asyncio.gather(lanes, return_exceptions=True)
    for ws in sockets.values():
        await service.leave_socket(ws)
        box = ws_outbox.existing(ws)
        if box is not None and not box.dead:
            box.fail("ended", None)
        ws_outbox.discard(ws)


# ---------------------------------------------------------------- main

async def sampler(samples, stop):
    while not stop.is_set():
        boxes = list(ws_outbox._registry.values())
        current, _peak = memory_bytes()
        samples["depth"].append(max((b.depth for b in boxes), default=0))
        samples["bytes"].append(ws_outbox.total_queued_bytes())
        samples["outboxes"].append(len(boxes))
        samples["tasks"].append(len(asyncio.all_tasks()))
        samples["rss"].append(current)
        await asyncio.sleep(0.25)


async def main():
    rng = random.Random(SEED)
    random.seed(SEED)
    gc.collect()
    rss_start, _ = memory_bytes()
    tasks_before = len(asyncio.all_tasks())
    stats, stop = Stats(), asyncio.Event()
    samples = {"depth": [], "bytes": [], "outboxes": [], "tasks": [], "rss": []}
    lag = LagMonitor()
    lag.start()
    cpu_start, wall_start = time.process_time(), time.perf_counter()
    jobs = [asyncio.create_task(table(i, stats, stop, rng)) for i in range(MATCHES)]
    jobs += [asyncio.create_task(voice_room(i, stats, stop, rng)) for i in range(VOICE_ROOMS)]
    sampling = asyncio.create_task(sampler(samples, stop))
    await asyncio.sleep(DURATION)
    stop.set()
    outcomes = await asyncio.gather(*jobs, sampling, return_exceptions=True)
    failures = [f"{type(o).__name__}: {o}" for o in outcomes if isinstance(o, BaseException)]
    wall = time.perf_counter() - wall_start
    cpu = time.process_time() - cpu_start
    loop_lag = await lag.stop()
    # After cleanup: let cancelled writers finish, then collect.
    for _ in range(5):
        await asyncio.sleep(0.05)
    gc.collect()
    await asyncio.sleep(0)
    rss_end, rss_peak = memory_bytes()
    leftover_tasks = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
    if os.environ.get("SOAK_DEBUG"):
        for box in list(ws_outbox._outboxes):
            ws = box._ws()
            print("left:", getattr(ws, "origin", None), getattr(ws, "stalled", None), getattr(ws, "delay", None),
                  box.dead, box.depth, box._task, file=sys.stderr)
    counters = METRICS.snapshot()["counters"]
    result = {
        "duration_seconds": round(wall, 1), "matches_tables": MATCHES, "voice_rooms": VOICE_ROOMS,
        "db_latency_ms": DB_LATENCY * 1000, "voice_db_latency_ms": VOICE_DB_LATENCY * 1000,
        "work": {"matches_completed": stats.matches_completed, "game_actions": len(stats.actions),
                 "action_timeouts_5s": stats.timeouts[0], "reconnects": stats.reconnects,
                 "simultaneous_reconnects": stats.simultaneous_reconnects,
                 "half_open_reconnects_after_1013": stats.half_open_reconnects,
                 "spectator_reconnects": stats.spectator_reconnects, "voice_signals": stats.voice_signals,
                 "voice_rejoins": stats.voice_rejoins, "errors": stats.errors, "job_failures": failures},
        "action_latency_ms": summary(stats.actions),
        "ping_answer_ms": summary(stats.pings),
        "event_loop_lag_ms": loop_lag,
        "cpu_percent_of_one_core": round(100 * cpu / wall, 1),
        "memory_mib": {"start": mib(rss_start), "peak": mib(rss_peak), "max_sampled": mib(max(samples["rss"])),
                       "after_cleanup": mib(rss_end)},
        "outboxes": {"max_depth": max(samples["depth"], default=0),
                     "max_total_queued_kib": round(max(samples["bytes"], default=0) / 1024, 1),
                     "max_live_connections": max(samples["outboxes"], default=0),
                     "closed_slow_consumer": counters.get("ws.closed.slow_consumer", 0),
                     "closed_send_timeout": counters.get("ws.closed.send_timeout", 0),
                     "closed_memory_pressure": counters.get("ws.closed.memory_pressure", 0),
                     "snapshots_coalesced": counters.get("ws.snapshot_coalesced", 0),
                     "voice_auth_cache_hits": counters.get("voice.auth_cache_hit", 0)},
        "tasks": {"before": tasks_before, "max_during": max(samples["tasks"], default=0)},
        "after_cleanup": {"tasks_left": len(leftover_tasks),
                          "task_names": sorted({t.get_coro().__qualname__ for t in leftover_tasks})[:10],
                          "outboxes_registered": len(ws_outbox._registry),
                          "outboxes_alive": len(ws_outbox._outboxes),
                          "queued_bytes": ws_outbox.total_queued_bytes()},
    }
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
