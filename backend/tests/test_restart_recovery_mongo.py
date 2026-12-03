"""Restart recovery on a REAL MongoDB replica set (v1.2.0 Phase 2B, server_heartbeat.py): a backend process is
killed at every write of its startup, its recovery and its graceful shutdown, in both games. After each kill a
new backend starts after ten minutes of downtime, and every clock of the match must be exactly where it was when
the killed backend stopped, or at most one heartbeat interval shorter (a crash): never longer, never reset.
Each backend holds the match until its players have reconnected (the restart reconnection hold), then runs the
3-second resume countdown; kills during the wait and during the countdown are covered too.

Like tests/test_settlement_mongo.py (whose guards and helpers it reuses), it is skipped unless
SETTLEMENT_TEST_MONGO_URL points to a replica set on THIS computer, uses only synthetic data in its own new
database and deletes only that one."""
import asyncio
import os
import sys
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

AS_SCRIPT = __name__ == "__main__"

import test_settlement_mongo as real  # noqa: E402  (skips this module too without a local replica set)
import test_settlement as base  # noqa: E402
import test_admin_cancel as cancel  # noqa: E402
import maintenance  # noqa: E402
import match_pause  # noqa: E402
import server  # noqa: E402
import server_heartbeat as hb  # noqa: E402
from game_service import deadline_timestamp  # noqa: E402

T0 = base.T0
TIMING = ("turn_deadline", "turn_grace_deadline", "deal_deadline", "next_round_at")
DOWN = 600            # ten minutes down between two backends
BOOT = T0 + 100       # the first backend starts
BOOT_STOP = BOOT + 4  # ... and stops gracefully (after its 3-second resume countdown)
CYCLE = BOOT_STOP + DOWN  # the backend that is killed starts here (see cycle for its timeline)
CYCLE_SYNC = CYCLE + 2.5  # its players have reconnected (a heartbeat during the wait at CYCLE + 2)
CYCLE_RESUMED = CYCLE_SYNC + 3 + 0.001  # its resume countdown has ended (a heartbeat during it at CYCLE + 4)
CYCLE_STOP = CYCLE_RESUMED + 1  # the clock ran 1 s, then a graceful stop
RESTART = CYCLE_STOP + DOWN
INTERVAL = hb.INTERVAL
EPS = 0.01


def data(game):
    return (cancel.dehla_db() if game == "dehla" else cancel.bidding_db()).snapshot()


def left(doc, now):
    return {f: None if deadline_timestamp(doc.get(f)) is None else round(deadline_timestamp(doc[f]) - now, 3)
            for f in TIMING}


def operational():
    server.MAINTENANCE.update(loaded=True, doc=maintenance.normalize({"state": "operational", "rev": 1}))
    server.STARTUP["matches_loaded"] = True
    server.PENDING_PAUSE_REQUESTS = set()


async def backend(db, now, *, players=True):
    """One backend startup as server.startup does it: the previous heartbeat is read (and ours written) before
    the matches are loaded held; the pause pass then ends their recovery. With ``players``, every human player
    reconnects at once and the 3-second resume countdown ends (server.py: player_synced after a sync reply)."""
    operational()
    service = base.make_service(db, now, live=False)
    service.games.clear()
    server.db, server.games = db, service
    server.HEARTBEAT.clear()
    server.HEARTBEAT.update({"boot_id": uuid.uuid4().hex, "known": False, "owned": False, "ref": None, "why": None,
                             "carried": 0, "failures": 0, "last_ok": None})
    service.restart_ref_known = False
    await server.read_previous_heartbeat()
    service.ready_at = now[0]
    await service.load_active(hold=True)
    await server.run_pause_pass()
    if players:
        await reconnect(service)
        await end_countdown(service, now)
    return service


async def reconnect(service):
    for gid, game in list(service.games.items()):
        for p in game["players"]:
            if not p.get("is_bot"):
                await service.player_synced(gid, p["user_id"])


async def end_countdown(service, now):
    for gid, game in list(service.games.items()):
        pause = game.get("pause")
        if pause and match_pause.resuming(game):
            now[0] = max(now[0], deadline_timestamp(pause["resume_at"]) + 0.001)
            assert await service._finish_resume(gid, (pause["rev"], pause["resume_at"])) is True


def quiet(service):
    for tasks in (service.resume_tasks, service._resync_tasks, service.timers, service.turn_timers, service.bot_tasks,
                  service.restart_wait_tasks):
        for task in list(tasks.values()):
            task.cancel()


async def cycle(db):
    """The backend that is killed: starts after the downtime and holds the match for its players (a heartbeat
    during the wait), they reconnect, the resume countdown runs (a heartbeat during it) and ends, the worker
    beats, the clock runs 1 s, then a graceful stop. Every write of all this is a kill point."""
    now = [CYCLE]
    service = await backend(db, now, players=False)
    assert match_pause.recovering(service.games["g1"]) and service.games["g1"]["recovery"].get("wait")
    now[0] = CYCLE + 2
    await server.beat()
    now[0] = CYCLE_SYNC
    await reconnect(service)
    assert match_pause.resuming(service.games["g1"])
    now[0] = CYCLE + 4
    await server.beat()
    await end_countdown(service, now)
    assert now[0] == pytest.approx(CYCLE_RESUMED)
    await server.beat()
    now[0] = CYCLE_STOP
    await server.stop_gracefully()
    quiet(service)


def child(name, number=0, when="before"):
    environment = {**os.environ, "SETTLEMENT_TEST_MONGO_URL": real.URL}
    return real.subprocess.Popen([sys.executable, "-B", __file__, real.URL, name, str(number), when],
                                 stdout=real.subprocess.DEVNULL, stderr=real.subprocess.PIPE, env=environment)


async def first_boot(db):
    """A complete first backend (no kill): the clocks it leaves at its graceful shutdown."""
    now = [BOOT]
    service = await backend(db, now)
    now[0] = BOOT_STOP
    at_stop = left(service.games["g1"], now[0])
    await server.stop_gracefully()
    quiet(service)
    return at_stop


@pytest.mark.parametrize("game", ["dehla", "bidding"])
def test_a_backend_killed_at_every_write_of_its_restart_and_shutdown_never_extends_or_resets_a_clock(game):
    outcomes = set()
    finished = False
    for when in ("before", "after"):
        for number in range(1, 60):
            async def work(client, db, number=number, when=when):
                before = await first_boot(db)
                assert any(v is not None for v in before.values())
                killed = await real.wait_for(child(db.name, number, when))
                stored_hb = await db.admin_state.find_one({"_id": hb.key(base.ENV)})
                now = [RESTART]
                service = await backend(db, now)
                g = service.games["g1"]
                assert not match_pause.frozen(g) and g["status"] == "active"
                after = left(g, now[0])
                doc = await db.games.find_one({"id": "g1"}, {"_id": 0})
                assert doc.get("pause") is None and doc.get("clock_at")
                assert left(doc, now[0]) == after  # the restored clock is stored
                for f, seconds in before.items():
                    assert (after[f] is None) == (seconds is None), (when, number, f)
                    if seconds is None:
                        continue
                    # never longer than at the first backend's graceful stop (the killed one ran at most 1 s
                    # of it), never shorter than that minus one heartbeat interval (a crash), never negative
                    assert 0 <= after[f] <= seconds + EPS, (when, number, f, seconds, after[f])
                    assert after[f] >= seconds - INTERVAL - EPS, (when, number, f, seconds, after[f])
                key = next(f for f, s in before.items() if s is not None)
                lost = round(before[key] - after[key], 1)
                outcomes.add({0.0: "carried", 1.0: "graceful", 2.0: "crash"}.get(lost, f"lost {lost}"))
                if not killed:
                    assert stored_hb["stopped_at"] == hb.iso(CYCLE_STOP) and lost == 1.0

                # Repeated restart (a crash of this backend straight after its recovery): never extended.
                quiet(service)
                again_now = [RESTART + DOWN]
                again = await backend(db, again_now)
                twice = left(again.games["g1"], again_now[0])
                for f, seconds in after.items():
                    if seconds is not None:
                        assert seconds - INTERVAL - EPS <= twice[f] <= seconds + EPS, (when, number, f)
                quiet(again)
                docs = await db.admin_state.count_documents({"_id": {"$regex": "heartbeat$"}})
                assert docs == 1  # one shared document, never one per match
                return killed
            if not real.with_database(data(game), work):
                finished = True
                break
        else:
            raise AssertionError("the flow never finished")
    assert finished
    assert {"graceful", "crash", "carried"} <= outcomes, outcomes


async def run_child(name, number, when):
    if not name.startswith(real.PREFIX):
        raise RuntimeError("not a test database")
    checker = real.connect()
    await real.check_replica_set(checker)
    checker.close()
    client = real.connect(real.KillAt(number, when)) if number else real.connect()
    await cycle(client[name])
    client.close()


if AS_SCRIPT:
    asyncio.run(run_child(sys.argv[2], int(sys.argv[3]), sys.argv[4]))
