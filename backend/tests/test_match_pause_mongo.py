"""Match pause and resume on a REAL MongoDB replica set (v1.2.0 Phase 2B): restarts and processes killed at
every write of a pause and of a resume, for both games.

Like tests/test_settlement_mongo.py (whose guards and helpers it reuses), it is skipped unless
SETTLEMENT_TEST_MONGO_URL points to a replica set on THIS computer, uses only synthetic data in its own new
database and deletes only that one."""
import asyncio
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

AS_SCRIPT = __name__ == "__main__"

import test_settlement_mongo as real  # noqa: E402  (skips this module too without a local replica set)
import test_settlement as base  # noqa: E402
import test_admin_cancel as cancel  # noqa: E402
import match_pause  # noqa: E402
from fake_mongo import Database  # noqa: E402
from game_service import deadline_timestamp  # noqa: E402

T0 = base.T0
HOLD = {"reason": "Investigating a reported problem", "by": {"user_id": "admin1", "username": "boss"}}
TIMING = ("turn_deadline", "turn_grace_deadline", "deal_deadline", "next_round_at")
PAUSED_AT = T0 + 100      # the pause happens 100 s after the backend started
RESUMED_AT = T0 + 90_000  # the resume a day later (the downtime must never count)


def data(game):
    return (cancel.dehla_db() if game == "dehla" else cancel.bidding_db()).snapshot()


def left(doc, now):
    return {f: None if deadline_timestamp(doc.get(f)) is None else round(deadline_timestamp(doc[f]) - now, 3)
            for f in TIMING}


async def start(db, now):
    service = base.make_service(db, now, live=False)
    await service.load_active()
    return service


async def act(db, action):
    """One backend that was just started: pause the match, or resume it and run the countdown."""
    now = [PAUSED_AT if action == "pause" else RESUMED_AT]
    service = await start(db, now)
    if action == "pause":
        await service.pause_hold("g1", "admin", HOLD)
    else:
        if await service.release_hold("g1", "admin") == "resuming":
            pause = service.games["g1"]["pause"]
            now[0] = deadline_timestamp(pause["resume_at"]) + 0.001
            await service._finish_resume("g1", (pause["rev"], pause["resume_at"]))
    for task in list(service.resume_tasks.values()) + list(service._resync_tasks.values()):
        task.cancel()


def child(name, action, number=0, when="before"):
    environment = {**os.environ, "SETTLEMENT_TEST_MONGO_URL": real.URL}
    return real.subprocess.Popen([sys.executable, "-B", __file__, real.URL, name, action, str(number), when],
                                 stdout=real.subprocess.DEVNULL, stderr=real.subprocess.PIPE, env=environment)


async def reference(game):
    """The match as a backend stores it before any pause, and its remaining time at the pause."""
    db = Database(data(game))
    service = await start(db, [PAUSED_AT])
    stored = db.games.docs[0]
    return stored["state"], left(service.games["g1"], PAUSED_AT)


@pytest.mark.parametrize("game", ["dehla", "bidding"])
def test_a_real_process_killed_at_every_write_of_a_pause_never_loses_or_moves_the_match(game):
    state, before = asyncio.run(reference(game))
    paused_kills = []
    for when in ("before", "after"):
        for number in range(1, 60):
            async def work(client, db, number=number, when=when):
                killed = await real.wait_for(child(db.name, "pause", number, when))
                # A new backend, an hour later: the match is either paused (with no deadline) or as before.
                now = [PAUSED_AT + 3600]
                service = await start(db, now)
                doc = (await real.read(db)).games.docs[0]
                assert doc["status"] == "active" and doc["state"] == state and "settlement" not in doc
                if doc.get("pause"):
                    paused_kills.append((when, number))
                    assert all(doc[f] is None for f in TIMING)
                    assert match_pause.frozen(service.games["g1"])
                    for f, seconds in before.items():
                        frozen = doc["pause"]["frozen"]
                        key = {"turn_deadline": "turn_ms", "turn_grace_deadline": "grace_ms",
                               "deal_deadline": "deal_ms", "next_round_at": "next_round_ms"}[f]
                        assert (frozen[key] is None) == (seconds is None)
                        if seconds is not None:
                            assert frozen[key] / 1000 == pytest.approx(seconds, abs=0.002)
                else:
                    assert not match_pause.frozen(service.games["g1"])
                return killed
            if not real.with_database(data(game), work):
                break
        else:
            raise AssertionError("the flow never finished")
    assert paused_kills, "no kill happened after the pause was stored"


@pytest.mark.parametrize("game", ["dehla", "bidding"])
def test_a_real_process_killed_at_every_write_of_a_resume_keeps_the_exact_remaining_time(game):
    state, before = asyncio.run(reference(game))
    outcomes = set()
    for when in ("before", "after"):
        for number in range(1, 60):
            async def work(client, db, number=number, when=when):
                assert not await real.wait_for(child(db.name, "pause"))  # a complete pause first
                killed = await real.wait_for(child(db.name, "resume", number, when))
                now = [RESUMED_AT + 3600]
                service = await start(db, now)
                g = service.games["g1"]
                doc = (await real.read(db)).games.docs[0]
                assert doc["status"] == "active" and doc["state"] == state
                if match_pause.frozen(g):
                    outcomes.add("paused" if g["pause"]["holds"] else "countdown")
                    if g["pause"]["holds"]:
                        assert await service.release_hold("g1", "admin") == "resuming"
                    pause = g["pause"]
                    now[0] = deadline_timestamp(pause["resume_at"]) + 0.001
                    assert await service._finish_resume("g1", (pause["rev"], pause["resume_at"])) is True
                    for task in service.resume_tasks.values():
                        task.cancel()
                    after = left(g, now[0])
                else:
                    outcomes.add("resumed")
                    # Resumed by the killed process when its countdown ended: measured from that moment.
                    after = left(doc, RESUMED_AT + match_pause.RESUME_COUNTDOWN_SECONDS + 0.001)
                stored = (await real.read(db)).games.docs[0]
                assert stored.get("pause") is None
                for f, seconds in before.items():
                    assert (after[f] is None) == (seconds is None), (when, number, f)
                    if seconds is not None:
                        assert after[f] == pytest.approx(seconds, abs=0.01), (when, number, f)
                return killed
            if not real.with_database(data(game), work):
                break
        else:
            raise AssertionError("the flow never finished")
    assert {"paused", "resumed"} <= outcomes, outcomes


def test_a_stale_backend_can_never_store_a_move_onto_a_paused_match():
    async def work(client, db):
        stale = await start(db, [PAUSED_AT])                 # an old process that still has the match
        other = await start(real.connect()[db.name], [PAUSED_AT])
        assert await other.pause_hold("g1", "admin", HOLD) == "paused"
        stale.games["g1"]["turn_deadline"] = None
        reply = await stale.handle("u3", {"game_id": "g1", "action": "play", "card": "AD"})
        assert reply == {"type": "error", "message": "The match has changed. Please try again."}
        doc = (await real.read(db)).games.docs[0]
        assert doc["pause"]["holds"].keys() == {"admin"} and doc["status"] == "active"
        assert doc["state"]["hands"][3] == ["AD", "QD"]  # the card was never stored
        for task in list(stale._resync_tasks.values()):
            task.cancel()

    real.with_database(data("dehla"), work)


async def run_child(name, action, number, when):
    if not name.startswith(real.PREFIX):
        raise RuntimeError("not a test database")
    checker = real.connect()
    await real.check_replica_set(checker)
    checker.close()
    client = real.connect(real.KillAt(number, when)) if number else real.connect()
    await act(client[name], action)
    client.close()


if AS_SCRIPT:
    asyncio.run(run_child(sys.argv[2], sys.argv[3], int(sys.argv[4]), sys.argv[5]))
