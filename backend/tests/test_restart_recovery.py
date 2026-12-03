"""Restart recovery (v1.2.0 Phase 2B, server_heartbeat.py): backend downtime never counts against a player's
timer in Dehla Pakad or Bidding. One shared heartbeat document; the previous one is read before it is replaced;
recovery is idempotent; missing, stale, invalid or unreadable records never grant extra time; pauses, maintenance
holds and resume countdowns are kept. Normal timeouts while the server runs are unchanged."""
import copy
import dataclasses
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_settlement as base  # noqa: E402  (imports the app with test settings)
import test_match_pause as tp  # noqa: E402
import game_types  # noqa: E402
import maintenance  # noqa: E402
import match_pause  # noqa: E402
import server  # noqa: E402
import server_heartbeat as hb  # noqa: E402
from fake_mongo import Database  # noqa: E402
from game_service import TURN_GRACE_SECONDS, deadline_timestamp  # noqa: E402
from game_types import BIDDING  # noqa: E402

run = tp.run
stored = tp.stored
remaining = tp.remaining
TIMING = tp.TIMING
HB_ID = hb.key(base.ENV)
DOWN = 600  # ten minutes down


@pytest.fixture(autouse=True)
def backend(monkeypatch):
    monkeypatch.setitem(server.MAINTENANCE, "doc", maintenance.normalize({"state": "operational", "rev": 1}))
    monkeypatch.setitem(server.MAINTENANCE, "loaded", True)
    monkeypatch.setitem(server.STARTUP, "matches_loaded", True)
    monkeypatch.setattr(server, "PENDING_PAUSE_REQUESTS", set())
    monkeypatch.setattr(server, "HEARTBEAT", {})
    monkeypatch.setenv("BIDDING_ENABLED", "true")
    monkeypatch.setitem(game_types.GAMES, BIDDING, dataclasses.replace(game_types.GAMES[BIDDING], open_to_players=True))
    monkeypatch.setattr(server, "db", None)
    monkeypatch.setattr(server, "games", None)


def new_boot():
    server.HEARTBEAT.clear()
    server.HEARTBEAT.update({"boot_id": f"boot-{len(BOOTS)}", "known": False, "owned": False, "ref": None,
                             "why": None, "carried": 0, "failures": 0, "last_ok": None})
    BOOTS.append(server.HEARTBEAT["boot_id"])


BOOTS = []


async def running(db, service):
    """``service`` is the running backend (its heartbeat written as at startup)."""
    server.db, server.games = db, service
    new_boot()
    await server.read_previous_heartbeat()


def persist(db, game):
    """The stored timing equals the running backend's (as its normal writes keep it)."""
    stored(db, game["id"]).update({f: game.get(f) for f in (*TIMING, "turn_id", "turn_phase", "turn_duration")})


async def restart(db, now, factory, *, maintenance_known=True, read=True, players=True):
    """A new backend on the stored database: heartbeat read first, matches loaded held, pause pass; then (with
    ``players``) every human player reconnects and the 3-second resume countdown ends."""
    db2 = Database(db.snapshot())
    service = factory(db2, now)
    service.games.clear()
    server.db, server.games = db2, service
    new_boot()
    service.restart_ref_known = False
    if read:
        await server.read_previous_heartbeat()
    await service.load_active(hold=True)
    server.MAINTENANCE["loaded"] = maintenance_known
    await server.run_pause_pass()
    if players:
        await players_back(service, now)
    return db2, service


async def players_back(service, now):
    for gid, game in list(service.games.items()):
        await tp.sync_players(service, gid)
        if match_pause.resuming(game) and not (game.get("pause") or {}).get("holds"):
            await tp.finish_countdown(service, now, gid)


def dehla_factory(db, now):
    return base.make_service(db, now, live=False)


def heartbeat(db):
    docs = [d for d in db.admin_state.docs if d["_id"] == HB_ID]
    assert len(docs) == 1
    return docs[0]


def same_clock(before, after, grace=False):
    for field, left in before.items():
        if left is None:
            assert after[field] is None, field
        elif field == "turn_deadline" and grace:
            assert after["turn_grace_deadline"] - after[field] == pytest.approx(TURN_GRACE_SECONDS, abs=0.01)
        else:
            assert after[field] == pytest.approx(left, abs=0.01), field


# ---------------- Dehla Pakad: every clock, graceful shutdown ----------------

async def dehla_phase(phase, now):
    if phase in ("trump", "dealing", "playing", "grace"):
        db, service, game = tp.fresh_dehla(now)
        await {"trump": tp._trump, "dealing": tp._dealing, "playing": tp._playing, "grace": tp._grace}[phase](service, game, now)
    elif phase in ("koth_decision", "gs_decision"):
        extra = {"koth_decision": 0} if phase == "koth_decision" else {"gs_eligible": 0, "gs_pending": True}
        db, service, game = tp.dehla(now, phase=phase, turn=0, **extra)
        service._ensure_turn_deadline(game)
        now[0] += 4
    else:  # between rounds
        db, service, game = tp.dehla(now, phase="round_over")
        game["next_round_at"] = match_pause._iso(now[0] + 6)
    persist(db, game)
    return db, service, game


@pytest.mark.parametrize("phase", ["trump", "dealing", "playing", "grace", "koth_decision", "gs_decision", "round_over"])
def test_dehla_after_a_graceful_shutdown_every_clock_continues_exactly(phase):
    async def case():
        now = [base.T0]
        db, service, game = await dehla_phase(phase, now)
        await running(db, service)
        before = remaining(game, now)
        await server.stop_gracefully()
        # held at once: nothing moves after the shutdown time is stored
        assert match_pause.frozen(game)
        assert (await service.handle("u0", {"game_id": "g1", "action": "play", "card": "AS"}))["code"] == "match_paused"
        assert heartbeat(db)["stopped_at"] == hb.iso(now[0])
        now[0] += DOWN
        db2, service2 = await restart(db, now, dehla_factory)
        game2 = service2.games["g1"]
        assert not match_pause.frozen(game2) and server.HEARTBEAT["why"] == "graceful"
        same_clock(before, remaining(game2, now), grace=phase == "grace")
        same_clock(before, remaining(stored(db2), now), grace=phase == "grace")  # stored too

    run(case())


# ---------------- Bidding ----------------

async def bidding_phase(phase, now):
    import test_bidding_service as bid
    db, service, game = await bid.new_match(now)
    if phase != "deal":
        await bid.confirm_all(service, game)
    if phase == "trump_choice":
        bid.scenario(game)
        service._assign_turn_deadline(game)
        assert await bid.act(service, game, 4, "call_trump") is None
        assert game["state"]["phase"] == "trump_choice"
    now[0] += 3
    persist(db, game)
    return db, service, game, bid.make_service


@pytest.mark.parametrize("phase", ["deal", "bidding", "trump_choice"])
def test_bidding_after_a_graceful_shutdown_every_clock_continues_exactly(phase):
    async def case():
        now = [base.T0]
        db, service, game, factory = await bidding_phase(phase, now)
        await running(db, service)
        before = remaining(game, now)
        await server.stop_gracefully()
        now[0] += DOWN
        db2, service2 = await restart(db, now, factory)
        game2 = service2.games[game["id"]]
        assert not match_pause.frozen(game2)
        same_clock(before, remaining(game2, now))

    run(case())


# ---------------- crashes ----------------

@pytest.mark.parametrize("game_name", ["dehla", "bidding"])
def test_after_a_crash_the_credit_is_never_larger_than_the_downtime(game_name):
    async def case():
        now = [base.T0]
        if game_name == "dehla":
            db, service, game = await dehla_phase("playing", now)
            factory = dehla_factory
        else:
            db, service, game, factory = await bidding_phase("bidding", now)
        await running(db, service)
        await server.beat()
        now[0] += 1.0  # the crash, one second after the last beat
        before = remaining(game, now)["turn_deadline"]
        now[0] += DOWN
        db2, service2 = await restart(db, now, factory)
        after = remaining(service2.games[game["id"]], now)["turn_deadline"]
        assert server.HEARTBEAT["why"] == "crash"
        # measured from the latest moment it could have stopped (last beat + one interval): at most one
        # interval less, never more, and the ten minutes down never count
        assert before - hb.INTERVAL <= after <= before
        assert after == pytest.approx(before - (hb.INTERVAL - 1.0), abs=0.01)

    run(case())


def test_repeated_restarts_never_extend_a_timer():
    async def case():
        now = [base.T0]
        db, service, game = await dehla_phase("playing", now)
        await running(db, service)
        before = remaining(game, now)["turn_deadline"]
        await server.stop_gracefully()
        now[0] += DOWN
        # restart 1 crashes while the match is still held (maintenance state not read yet)
        db2, service2 = await restart(db, now, dehla_factory, maintenance_known=False)
        assert match_pause.recovering(service2.games["g1"])
        assert heartbeat(db2)["carry"] == {"g1": hb.iso(now[0] - DOWN)}  # still measured from the first stop
        now[0] += DOWN
        db3, service3 = await restart(db2, now, dehla_factory)
        assert remaining(service3.games["g1"], now)["turn_deadline"] == pytest.approx(before, abs=0.01)
        # restart 3 crashes the moment its countdown ends and the clock is stored (clock_at), before any further
        # beat: the old carried moment no longer applies (the match was stored after it); it is measured from
        # clock_at, the latest evidence, and nothing had run since, so nothing is lost and nothing is added
        now[0] += DOWN
        db4, service4 = await restart(db3, now, dehla_factory)
        third = remaining(service4.games["g1"], now)["turn_deadline"]
        assert third == pytest.approx(before, abs=0.01)
        # and once more after a graceful stop: exact
        await server.stop_gracefully()
        now[0] += DOWN
        db5, service5 = await restart(db4, now, dehla_factory)
        assert remaining(service5.games["g1"], now)["turn_deadline"] == pytest.approx(third, abs=0.01)

    run(case())


@pytest.mark.parametrize("game_name", ["dehla", "bidding"])
def test_a_crash_soon_after_recovery_never_reuses_the_older_carried_moment(game_name):
    """Found by the real-MongoDB kill test: the new backend's document still carries the match (from its
    startup) until its next beat. A crash in that window must not measure the match from the older moment."""
    async def case():
        now = [base.T0]
        if game_name == "dehla":
            db, service, game = await dehla_phase("playing", now)
            factory = dehla_factory
        else:
            db, service, game, factory = await bidding_phase("bidding", now)
        gid = game["id"]
        await running(db, service)
        await server.stop_gracefully()
        now[0] += DOWN
        db2, service2 = await restart(db, now, factory, players=False)
        assert gid in heartbeat(db2)["carry"]  # held (waiting for its player): still carried
        await tp.sync_players(service2, gid)
        # The running worker beats every interval: once during the 3-second countdown (the match is no longer
        # held then, so its carry entry goes), and the crash comes before the next beat.
        now[0] += hb.INTERVAL
        await server.beat()
        assert gid not in heartbeat(db2)["carry"]
        await tp.finish_countdown(service2, now, gid)
        recovered = remaining(service2.games[gid], now)["turn_deadline"]
        now[0] += 1.0  # it runs one second, then crashes
        played = recovered - 1.0
        now[0] += DOWN
        db3, service3 = await restart(db2, now, factory)
        after = remaining(service3.games[gid], now)["turn_deadline"]
        assert played - hb.INTERVAL <= after <= played + 0.01

    run(case())


# ---------------- expired timers keep their normal timeout ----------------

def test_dehla_a_turn_that_expired_before_the_shutdown_starts_its_grace_period_after_the_restart():
    async def case():
        now = [base.T0]
        db, service, game = await dehla_phase("playing", now)
        await running(db, service)
        now[0] = deadline_timestamp(game["turn_deadline"]) + 0.2  # expired; the timer had not run yet
        await server.stop_gracefully()
        now[0] += DOWN
        db2, service2 = await restart(db, now, dehla_factory)
        game2 = service2.games["g1"]
        assert remaining(game2, now)["turn_deadline"] == pytest.approx(0, abs=0.01)  # never negative
        async with service2._locked("g1"):
            assert await service2._advance_turn_timer_locked(game2) == "grace"  # the normal timeout
        assert remaining(game2, now)["turn_grace_deadline"] == pytest.approx(TURN_GRACE_SECONDS, abs=0.01)

    run(case())


def test_bidding_a_turn_that_expired_before_the_shutdown_gets_the_normal_timeout_after_the_restart():
    async def case():
        now = [base.T0]
        db, service, game, factory = await bidding_phase("bidding", now)
        await running(db, service)
        now[0] = deadline_timestamp(game["turn_deadline"]) + 0.2
        state = copy.deepcopy(game["state"])
        await server.stop_gracefully()
        now[0] += DOWN
        db2, service2 = await restart(db, now, factory)
        game2 = service2.games[game["id"]]
        async with service2._locked(game["id"]):
            await service2._advance_turn_timer_locked(game2)
        assert game2["state"]["seq"] > state["seq"]  # the server decided for the player, as on any timeout

    run(case())


def test_timeouts_while_the_server_runs_are_unchanged():
    async def case():
        now = [base.T0]
        db, service, game = await dehla_phase("playing", now)
        await running(db, service)
        await server.beat()
        now[0] = deadline_timestamp(game["turn_deadline"]) + 0.1
        async with service._locked("g1"):
            assert await service._advance_turn_timer_locked(game) == "grace"  # no hold, no credit

    run(case())


# ---------------- missing, invalid, stale and unreadable heartbeats ----------------

@pytest.mark.parametrize("record,why", [
    (None, "missing"),
    ({"alive_at": "not a time"}, "invalid"),
    ({"alive_at": "2030-01-01T00:00:00Z"}, "invalid"),  # in the future
    ({"alive_at": "2020-01-01T00:00:00Z"}, "stale"),
])
def test_without_a_usable_heartbeat_no_extra_time_is_given(record, why):
    async def case():
        now = [base.T0]
        db, service, game = await dehla_phase("playing", now)
        before = remaining(game, now)["turn_deadline"]
        if record:
            db.admin_state.docs.append({"_id": HB_ID, "boot_id": "old", **record})
        now[0] += 3  # downtime: counted, as before this change
        db2, service2 = await restart(db, now, dehla_factory)
        assert server.HEARTBEAT["why"] == why
        assert remaining(service2.games["g1"], now)["turn_deadline"] == pytest.approx(before - 3, abs=0.01)
        assert heartbeat(db2)["boot_id"] == server.HEARTBEAT["boot_id"]  # replaced only after it was read

    run(case())


def test_an_unreadable_heartbeat_keeps_every_match_held_until_it_is_read():
    async def case():
        now = [base.T0]
        db, service, game = await dehla_phase("playing", now)
        await running(db, service)
        before = remaining(game, now)["turn_deadline"]
        await server.stop_gracefully()
        db2 = Database(db.snapshot())
        original = db2.admin_state.find_one

        async def down(*a, **kw):
            raise ConnectionError("database unavailable")
        db2.admin_state.find_one = down
        service2 = dehla_factory(db2, now)
        server.db, server.games = db2, service2
        new_boot()
        service2.restart_ref_known = False
        with pytest.raises(ConnectionError):
            await server.read_previous_heartbeat()
        await service2.load_active(hold=True)
        now[0] += DOWN
        await server.run_pause_pass()
        game2 = service2.games["g1"]
        assert match_pause.recovering(game2)  # fail closed: held, nothing played
        assert heartbeat(db2)["boot_id"] != server.HEARTBEAT["boot_id"]  # the previous record was not replaced
        db2.admin_state.find_one = original
        await server.read_previous_heartbeat()  # the worker's next round
        await server.run_pause_pass()
        await players_back(service2, now)
        assert not match_pause.recovering(game2)
        assert remaining(game2, now)["turn_deadline"] == pytest.approx(before, abs=0.01)

    run(case())


def test_a_shutdown_time_that_cannot_be_stored_falls_back_to_the_last_beat():
    async def case():
        now = [base.T0]
        db, service, game = await dehla_phase("playing", now)
        await running(db, service)
        await server.beat()
        now[0] += 0.5
        before = remaining(game, now)["turn_deadline"]
        original = db.admin_state.update_one

        async def down(*a, **kw):
            raise ConnectionError("database unavailable")
        db.admin_state.update_one = down
        await server.stop_gracefully()  # logged, never raised
        db.admin_state.update_one = original
        now[0] += DOWN
        db2, service2 = await restart(db, now, dehla_factory)
        after = remaining(service2.games["g1"], now)["turn_deadline"]
        assert server.HEARTBEAT["why"] == "crash" and before - hb.INTERVAL <= after <= before

    run(case())


def test_failing_beats_never_give_more_than_the_full_turn():
    async def case():
        now = [base.T0]
        db, service, game = await dehla_phase("playing", now)
        await running(db, service)
        await server.beat()
        # the beats fail from here; play continues and is stored (a new turn 50 s later)
        now[0] += 50
        service._assign_turn_deadline(game)
        game["turn_id"] = "fresh-turn"
        persist(db, game)
        stored(db)["updated_at"] = hb.iso(now[0])
        now[0] += 4  # then a crash
        now[0] += DOWN
        db2, service2 = await restart(db, now, dehla_factory)
        game2 = service2.games["g1"]
        full = service2._rules(game2).turn_seconds(game2, game2["turn_duration"])
        after = remaining(game2, now)["turn_deadline"]
        # measured from the stored move (not the old beat): at most the full turn, never the ten minutes
        assert after <= full + 0.01

    run(case())


# ---------------- pauses, maintenance holds and countdowns are kept ----------------

def test_a_paused_match_keeps_its_hold_and_frozen_time_across_a_graceful_restart():
    async def case():
        now = [base.T0]
        db, service, game = await dehla_phase("playing", now)
        await running(db, service)
        await service.pause_hold("g1", "admin", tp.ADMIN_HOLD)
        frozen = copy.deepcopy(game["pause"]["frozen"])
        await server.stop_gracefully()
        now[0] += DOWN
        db2, service2 = await restart(db, now, dehla_factory)
        game2 = service2.games["g1"]
        assert match_pause.holds(game2).keys() == {"admin"} and game2["pause"]["frozen"] == frozen
        assert not match_pause.recovering(game2)

    run(case())


def test_a_maintenance_hold_is_kept_across_a_restart(monkeypatch):
    async def case():
        now = [base.T0]
        db, service, game = await dehla_phase("playing", now)
        await running(db, service)
        await service.pause_hold("g1", "maintenance", tp.MAINT_HOLD)
        await server.stop_gracefully()
        monkeypatch.setitem(server.MAINTENANCE, "doc", maintenance.normalize(
            {"state": "active", "rev": 2, "reason": "Upgrade", "mode": "pause"}))
        now[0] += DOWN
        db2, service2 = await restart(db, now, dehla_factory)
        assert match_pause.holds(service2.games["g1"]).keys() == {"maintenance"}

    run(case())


def test_a_resume_countdown_starts_again_after_a_restart_and_keeps_the_time():
    async def case():
        now = [base.T0]
        db, service, game = await dehla_phase("playing", now)
        await running(db, service)
        before = remaining(game, now)["turn_deadline"]
        await service.pause_hold("g1", "admin", tp.ADMIN_HOLD)
        assert await service.release_hold("g1", "admin") == "resuming"
        await server.stop_gracefully()
        now[0] += DOWN
        db2, service2 = await restart(db, now, dehla_factory, players=False)
        game2 = service2.games["g1"]
        assert match_pause.recovering(game2)  # the stored countdown waits for its player too
        await tp.sync_players(service2)
        pause = game2["pause"]
        assert deadline_timestamp(pause["resume_at"]) == pytest.approx(now[0] + match_pause.RESUME_COUNTDOWN_SECONDS, abs=0.01)
        now[0] = deadline_timestamp(pause["resume_at"]) + 0.001
        assert await service2._finish_resume("g1", (pause["rev"], pause["resume_at"])) is True
        assert remaining(game2, now)["turn_deadline"] == pytest.approx(before, abs=0.01)
        assert stored(db2)["clock_at"] == hb.iso(now[0])  # a later restart never measures it from earlier

    run(case())


# ---------------- one shared document ----------------

def test_one_shared_heartbeat_document_read_before_it_is_replaced():
    async def case():
        now = [base.T0]
        db, service, game = await dehla_phase("playing", now)
        await running(db, service)
        games_before = copy.deepcopy(db.games.docs)
        for _ in range(3):
            now[0] += hb.INTERVAL
            await server.beat()
        assert db.games.docs == games_before  # nothing written per match
        assert heartbeat(db)["alive_at"] == hb.iso(now[0]) and heartbeat(db)["carry"] == {}
        await server.stop_gracefully()
        calls = []
        db2 = Database(db.snapshot())
        find, replace = db2.admin_state.find_one, db2.admin_state.update_one

        async def spy_find(*a, **kw):
            calls.append("read")
            return await find(*a, **kw)

        async def spy_replace(*a, **kw):
            calls.append("replace")
            return await replace(*a, **kw)
        db2.admin_state.find_one, db2.admin_state.update_one = spy_find, spy_replace
        server.db, server.games = db2, dehla_factory(db2, now)
        new_boot()
        await server.read_previous_heartbeat()
        assert calls == ["read", "replace"]
        # a second backend cannot keep beating once it was replaced
        server.HEARTBEAT["boot_id"] = "someone-else"
        with pytest.raises(RuntimeError):
            await server.beat()

    run(case())
