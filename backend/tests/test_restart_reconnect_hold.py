"""Regression tests for the two defects found in manual step 4a (v1.2.0):

1. Shutdown race: a maintenance pause pass that ran during the graceful shutdown released the shutdown hold and
   stored a clock measured from an earlier reference (a full turn: 8 s extra). Nothing may release a shutdown
   hold, and its clock is measured at the shutdown freeze.
2. Restart reconnection hold: after a restart the match resumed before the player's browser had reconnected
   (backoff + sign-in: 10 s lost). The match now stays held (with its exact clock) until a human whose clock
   runs has reconnected and received the match state, at most 30 s after the backend is ready; then the usual
   3-second countdown runs. Bots never wait; nothing extends the wait; only a seated human can end it."""
import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_settlement as base  # noqa: E402
import test_match_pause as tp  # noqa: E402
import test_restart_recovery as rr  # noqa: E402
from test_restart_recovery import backend  # noqa: E402,F401  (the same autouse fixture)
import match_pause  # noqa: E402
import server  # noqa: E402
from game_service import RESTART_RECONNECT_WAIT_SECONDS  # noqa: E402

run, remaining, stored, same_clock = tp.run, tp.remaining, tp.stored, rr.same_clock
DOWN = rr.DOWN
WAIT = RESTART_RECONNECT_WAIT_SECONDS

DEHLA_TIMED = ["trump", "dealing", "playing", "grace", "koth_decision", "gs_decision"]
BIDDING_TIMED = ["deal", "bidding", "trump_choice"]


async def setup(game_name, phase, now):
    if game_name == "dehla":
        db, service, game = await rr.dehla_phase(phase, now)
        return db, service, game, rr.dehla_factory
    return await rr.bidding_phase(phase, now)


async def stopped_and_restarted(game_name, phase, now, *, down=DOWN):
    """Graceful stop at ``before``, ``down`` seconds later a new backend; nobody has reconnected yet."""
    db, service, game, factory = await setup(game_name, phase, now)
    await rr.running(db, service)
    before = remaining(game, now)
    await server.stop_gracefully()
    STOPPED[0] = now[0]
    now[0] += down
    db2, service2 = await rr.restart(db, now, factory, players=False)
    return db2, service2, service2.games[game["id"]], before, factory


STOPPED = [None]  # when the last stopped_and_restarted backend stopped


def frozen_left(game):
    return match_pause.public_view(game)["remaining_seconds"]


def no_tasks(service):
    for task in list(service.resume_tasks.values()) + list(service.restart_wait_tasks.values()):
        task.cancel()


# ====================== 1. shutdown race ======================

@pytest.mark.parametrize("game_name,phase", [("dehla", "playing"), ("dehla", "grace"), ("bidding", "bidding")])
def test_a_pause_pass_during_shutdown_never_releases_the_hold_or_stores_a_clock(game_name, phase):
    async def case():
        now = [base.T0]
        db, service, game, _ = await setup(game_name, phase, now)
        gid = game["id"]
        await rr.running(db, service)
        before = remaining(game, now)
        doc_before = dict(stored(db, gid))
        await server.stop_gracefully()
        # the frozen clock is the one running at the freeze, not one measured from updated_at (a full turn)
        rec = game["recovery"]
        assert rec["halted"] and rec["frozen"]
        now[0] += 0.038  # restart 2: the pass ran 38 ms after the stop
        await server.run_pause_pass()
        assert await service.end_recovery(gid) == "halted"
        assert await service.player_synced(gid, game["players"][0]["user_id"]) is None
        assert match_pause.recovering(game) and match_pause.frozen(game)
        after = stored(db, gid)
        for field in (*rr.TIMING, "clock_at", "pause", "updated_at"):
            assert after.get(field) == doc_before.get(field), field  # nothing stored after the freeze
        # nothing can move it either: no move, no timer, no resume
        seat = game["state"].get("turn")
        uid = game["players"][seat if isinstance(seat, int) else 0]["user_id"]
        assert (await service.handle(uid, {"game_id": gid, "action": "play", "card": "AS"}))["code"] == "match_paused"
        assert await service._finish_resume(gid, (1, "x")) is False
        # the next start restores exactly the clock at the stop
        now[0] += DOWN
        factory = rr.dehla_factory if game_name == "dehla" else __import__("test_bidding_service").make_service
        db2, service2 = await rr.restart(db, now, factory)
        same_clock(before, remaining(service2.games[gid], now), grace=phase == "grace")

    run(case())


def test_the_shutdown_freeze_is_measured_at_the_stop_not_at_an_earlier_reference():
    """The match had last been stored 8 s earlier; the restart reference of a previous start is older still."""
    async def case():
        now = [base.T0]
        db, service, game, _ = await setup("dehla", "playing", now)
        await rr.running(db, service)
        service.restart_ref = now[0] - 100  # an earlier restart's reference
        service.restart_ref_known = True
        now[0] += 8
        left = remaining(game, now)["turn_deadline"]
        await server.stop_gracefully()
        assert game["recovery"]["frozen"]["turn_ms"] == pytest.approx(left * 1000, abs=5)

    run(case())


def test_a_startup_held_match_stays_held_through_a_shutdown_and_keeps_its_reference():
    """Shut down while a match is still held from the previous restart (maintenance state unknown)."""
    async def case():
        now = [base.T0]
        db, service, game, _ = await setup("dehla", "playing", now)
        await rr.running(db, service)
        before = remaining(game, now)
        await server.stop_gracefully()
        stopped = now[0]
        now[0] += DOWN
        db2, service2 = await rr.restart(db, now, rr.dehla_factory, maintenance_known=False, players=False)
        game2 = service2.games["g1"]
        frozen = dict(game2["recovery"]["frozen"])
        await server.stop_gracefully()
        server.MAINTENANCE["loaded"] = True
        await server.run_pause_pass()  # a late pass with the state now known
        await service2.player_synced("g1", "u0")
        assert match_pause.recovering(game2) and game2["recovery"]["frozen"] == frozen
        assert rr.heartbeat(db2)["carry"] == {"g1": rr.hb.iso(stopped)}  # still measured from the first stop
        now[0] += DOWN
        db3, service3 = await rr.restart(db2, now, rr.dehla_factory)
        same_clock(before, remaining(service3.games["g1"], now))

    run(case())


def test_the_shutdown_handler_stops_the_maintenance_worker_before_freezing(monkeypatch):
    """The real shutdown handler with a maintenance worker that runs pause passes as fast as it can."""
    async def case():
        now = [base.T0]
        db, service, game, _ = await setup("dehla", "playing", now)
        await rr.running(db, service)
        before = remaining(game, now)
        doc_before = dict(stored(db, "g1"))
        passes = []

        async def busy_worker():
            while True:
                passes.append(await server.run_pause_pass())
                await asyncio.sleep(0)

        async def idle():
            await asyncio.Event().wait()

        closed = []
        monkeypatch.setattr(server, "client", SimpleNamespace(close=lambda: closed.append(True)))
        monkeypatch.setattr(server, "voice_service", SimpleNamespace(close_all=lambda: asyncio.sleep(0)))
        state = server.app.state
        tasks = {name: asyncio.create_task(idle()) for name in
                 ("settlement_task", "index_task", "staff_roles_task", "privileged_session_task", "heartbeat_task")}
        tasks["maintenance_task"] = asyncio.create_task(busy_worker())
        for name, task in tasks.items():
            monkeypatch.setattr(state, name, task, raising=False)
        for _ in range(5):
            await asyncio.sleep(0)
        assert passes  # the worker is running
        await server.shutdown_db_client()
        assert all(task.done() for task in tasks.values()) and closed
        assert match_pause.recovering(game) and game["recovery"]["halted"]
        assert all(stored(db, "g1").get(f) == doc_before.get(f) for f in (*rr.TIMING, "clock_at", "pause"))
        assert rr.heartbeat(db)["stopped_at"] == rr.hb.iso(now[0])
        now[0] += DOWN
        db2, service2 = await rr.restart(db, now, rr.dehla_factory)
        same_clock(before, remaining(service2.games["g1"], now))

    run(case())


# ====================== 2. reconnection hold ======================

@pytest.mark.parametrize("game_name,phase", [*(("dehla", p) for p in DEHLA_TIMED), *(("bidding", p) for p in BIDDING_TIMED)])
def test_the_match_waits_for_the_player_and_then_continues_with_the_exact_clock(game_name, phase):
    async def case():
        now = [base.T0]
        db, service, game, before, _ = await stopped_and_restarted(game_name, phase, now)
        gid = game["id"]
        view = match_pause.public_view(game)
        assert match_pause.recovering(game) and view["waiting_for_players"]
        assert "Waiting for" in view["message"] and view["waiting_until"]
        left = frozen_left(game)
        now[0] += 10  # the browser reconnects 10 s later (step 4a): the clock does not run meanwhile
        assert await server.run_pause_pass() and match_pause.recovering(game)
        assert frozen_left(game) == left
        await tp.sync_players(service, gid)
        # the countdown: the preserved clock is stored with it, the same for every client
        assert match_pause.resuming(game) and not match_pause.recovering(game)
        pause = stored(db, gid)["pause"]
        assert pause["resume_at"] == game["pause"]["resume_at"] and not pause["holds"]
        assert match_pause.public_view(game)["resuming"]
        await tp.finish_countdown(service, now, gid)
        same_clock(before, remaining(game, now), grace=phase == "grace")
        same_clock(before, remaining(stored(db, gid), now), grace=phase == "grace")

    run(case())


def test_a_bot_turn_and_the_time_between_rounds_do_not_wait():
    async def case():
        for kind in ("bot", "round_over"):
            now = [base.T0]
            if kind == "bot":
                db, service, game = tp.dehla(now, bots=(3,))  # seat 3 (a bot) is to play
            else:
                db, service, game = tp.dehla(now, phase="round_over")
                game["next_round_at"] = match_pause._iso(now[0] + 6)
            rr.persist(db, game)
            await rr.running(db, service)
            before = remaining(game, now)
            await server.stop_gracefully()
            now[0] += DOWN
            db2, service2 = await rr.restart(db, now, rr.dehla_factory, players=False)
            game2 = service2.games["g1"]
            assert not match_pause.recovering(game2) and not game2.get("pause"), kind
            assert not service2.restart_wait_tasks
            same_clock(before, remaining(game2, now))
            no_tasks(service2)

    run(case())


@pytest.mark.parametrize("game_name,phase", [("dehla", "playing"), ("bidding", "bidding")])
def test_without_a_reconnect_the_match_continues_30_seconds_after_the_backend_is_ready(game_name, phase):
    async def case():
        now = [base.T0]
        db, service, game, before, _ = await stopped_and_restarted(game_name, phase, now)
        gid = game["id"]
        until = game["recovery"]["wait"]["until"]
        assert until == pytest.approx(now[0] + WAIT)
        now[0] = until - 0.1
        assert await service.end_recovery(gid) == "awaiting_players"
        assert match_pause.recovering(game)
        # the wait's own task ends it (its sleep runs the clock to the end)
        task = service.restart_wait_tasks[gid]

        async def sleep(seconds):  # the wait's sleep runs the clock to its end; any other sleep never ends
            if now[0] < until:
                now[0] = until
            else:
                await asyncio.Event().wait()

        service.sleep = sleep
        task.cancel()
        service._schedule_restart_wait(gid, until)
        await asyncio.wait_for(service.restart_wait_tasks[gid], 2) if gid in service.restart_wait_tasks else None
        for _ in range(5):
            await asyncio.sleep(0)
        assert not match_pause.recovering(game) and match_pause.resuming(game)
        await tp.finish_countdown(service, now, gid)
        same_clock(before, remaining(game, now))

    run(case())


def test_repeated_connections_and_acknowledgements_never_extend_the_wait():
    async def case():
        now = [base.T0]
        db, service, game, before, _ = await stopped_and_restarted("dehla", "playing", now)
        wait = dict(game["recovery"]["wait"])
        turn = game["state"]["turn"]
        others = [p["user_id"] for p in game["players"] if p["seat"] != turn]
        for _ in range(3):  # players not on turn connect, drop and connect again; passes keep running
            now[0] += 4
            for uid in others:
                await service.player_synced("g1", uid)
                await service.player_synced("g1", uid)
            await server.run_pause_pass()
            assert await service.end_recovery("g1") == "awaiting_players"
            assert game["recovery"]["wait"] == wait  # same seats, same end
        # a later ready_at (as if startup ran again in this process) does not move it either
        service.ready_at = now[0]
        assert await service.end_recovery("g1") == "awaiting_players" and game["recovery"]["wait"] == wait
        now[0] = wait["until"]
        assert await service.end_recovery("g1") == "countdown"
        rev = game["pause"]["rev"]
        resume_at = game["pause"]["resume_at"]
        # duplicate acknowledgements after the release change nothing (no new countdown, no second pause)
        await tp.sync_players(service, "g1")
        await tp.sync_players(service, "g1")
        assert game["pause"]["rev"] == rev and game["pause"]["resume_at"] == resume_at
        await tp.finish_countdown(service, now, "g1")
        same_clock(before, remaining(game, now))

    run(case())


def test_only_a_seated_human_whose_clock_runs_can_end_the_wait():
    async def case():
        now = [base.T0]
        db, service, game = tp.dehla(now, bots=(1,))  # seat 3 is to play; seat 1 is a bot
        rr.persist(db, game)
        await rr.running(db, service)
        before = remaining(game, now)
        await server.stop_gracefully()
        now[0] += DOWN
        db2, service2 = await rr.restart(db, now, rr.dehla_factory, players=False)
        game2 = service2.games["g1"]
        assert game2["recovery"]["wait"]["seats"] == [3]
        for uid in ("stranger", "", None, "u1", "u0", "u2"):  # not seated, the bot's id, players not on turn
            await service2.player_synced("g1", uid)
            assert match_pause.recovering(game2), uid
        await service2.player_synced("other-match", "u3")  # another match's acknowledgement
        assert match_pause.recovering(game2)
        await service2.player_synced("g1", "u3")
        assert match_pause.resuming(game2)
        await tp.finish_countdown(service2, now)
        same_clock(before, remaining(game2, now))

    run(case())


@pytest.mark.parametrize("phase", ["koth_decision", "gs_decision"])
def test_a_team_decision_waits_for_either_teammate(phase):
    async def case():
        now = [base.T0]
        db, service, game, before, _ = await stopped_and_restarted("dehla", phase, now)
        assert game["recovery"]["wait"]["seats"] == [0, 2] and game["recovery"]["wait"]["mode"] == "any"
        await service.player_synced("g1", "u1")
        assert match_pause.recovering(game)
        await service.player_synced("g1", "u2")  # the partner
        assert match_pause.resuming(game)
        await tp.finish_countdown(service, now)
        same_clock(before, remaining(game, now))

    run(case())


@pytest.mark.parametrize("game_name,phase", [("dehla", "dealing"), ("bidding", "deal")])
def test_dealing_waits_for_every_human(game_name, phase):
    async def case():
        now = [base.T0]
        db, service, game, before, _ = await stopped_and_restarted(game_name, phase, now)
        humans = [p for p in game["players"] if not p.get("is_bot")]
        assert game["recovery"]["wait"]["mode"] == "all"
        for p in humans[:-1]:
            await service.player_synced(game["id"], p["user_id"])
            assert match_pause.recovering(game)
        await service.player_synced(game["id"], humans[-1]["user_id"])
        assert match_pause.resuming(game)
        await tp.finish_countdown(service, now, game["id"])
        same_clock(before, remaining(game, now))

    run(case())


def test_a_player_ready_before_the_pass_is_not_waited_for():
    """The browser reconnected before the maintenance state was applied: the pass starts the countdown at once."""
    async def case():
        now = [base.T0]
        db, service, game, factory = await setup("dehla", "playing", now)
        await rr.running(db, service)
        before = remaining(game, now)
        await server.stop_gracefully()
        now[0] += DOWN
        db2, service2 = await rr.restart(db, now, factory, maintenance_known=False, players=False)
        game2 = service2.games["g1"]
        await tp.sync_players(service2, "g1")
        assert match_pause.recovering(game2)  # the maintenance state is not known: still held
        server.MAINTENANCE["loaded"] = True
        await server.run_pause_pass()
        assert match_pause.resuming(game2)
        await tp.finish_countdown(service2, now)
        same_clock(before, remaining(game2, now))

    run(case())


def test_an_unknown_maintenance_state_keeps_the_hold_even_when_the_player_is_back():
    async def case():
        now = [base.T0]
        db, service, game, before, _ = await stopped_and_restarted("dehla", "playing", now)
        service.restart_release_allowed = lambda: False
        await tp.sync_players(service, "g1")
        assert match_pause.recovering(game)
        service.restart_release_allowed = lambda: True
        await server.run_pause_pass()
        assert match_pause.resuming(game)
        await tp.finish_countdown(service, now)
        same_clock(before, remaining(game, now))

    run(case())


@pytest.mark.parametrize("kind", ["admin", "maintenance"])
def test_a_pause_placed_during_the_wait_is_kept_and_the_clock_is_exact(kind):
    async def case():
        now = [base.T0]
        db, service, game, before, _ = await stopped_and_restarted("dehla", "playing", now)
        now[0] += 5
        hold = {"reason": "Checking", "maintenance_rev": 2} if kind == "maintenance" else {"reason": "Checking", "by": "a1"}
        assert await service.pause_hold("g1", kind, hold) == "paused"
        await tp.sync_players(service, "g1")  # the player is back, but the pause holds
        await service.end_recovery("g1")
        assert match_pause.frozen(game) and kind in match_pause.holds(game) and not match_pause.recovering(game)
        now[0] += 20
        assert await service.release_hold("g1", kind) == "resuming"
        await tp.finish_countdown(service, now)
        same_clock(before, remaining(game, now))

    run(case())


@pytest.mark.parametrize("game_name,phase", [("dehla", "playing"), ("dehla", "dealing"), ("bidding", "trump_choice")])
def test_a_crash_during_the_wait_or_the_countdown_never_changes_the_clock(game_name, phase):
    async def case():
        now = [base.T0]
        db, service, game, before, factory = await stopped_and_restarted(game_name, phase, now)
        gid = game["id"]
        # crash 1: during the wait (after a beat), 12 s in
        now[0] += 12
        await server.beat()
        assert rr.heartbeat(db)["carry"] == {gid: rr.hb.iso(STOPPED[0])}
        now[0] += 1
        no_tasks(service)
        now[0] += DOWN
        db2, service2 = await rr.restart(db, now, factory, players=False)
        game2 = service2.games[gid]
        assert match_pause.recovering(game2) and game2["recovery"]["wait"]
        # crash 2: during the countdown
        await tp.sync_players(service2, gid)
        assert match_pause.resuming(game2)
        now[0] += 1.5
        await server.beat()
        no_tasks(service2)
        now[0] += DOWN
        db3, service3 = await rr.restart(db2, now, factory, players=False)
        game3 = service3.games[gid]
        # loaded mid-countdown: it waits for the player again, then the whole countdown runs again
        assert match_pause.recovering(game3) and game3["recovery"]["wait"]
        await tp.sync_players(service3, gid)
        await tp.finish_countdown(service3, now, gid)
        same_clock(before, remaining(game3, now))
        same_clock(before, remaining(stored(db3, gid), now))

    run(case())
