"""Persistent administrative maintenance (v1.2.0 Phase 1): the state machine, every server-side entry
point to a new match, the races with a starting room, fail-closed reading, independence from the restart
drain, the server-console tool and the rollback compatibility check."""
import asyncio
import importlib.util
import os
import sys
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_room_start import Rooms, lobby, patched, run, server  # noqa: E402,F401
from fake_mongo import Database  # noqa: E402
import maintenance  # noqa: E402
import maintenance_recovery  # noqa: E402

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)
ADMIN = {"user_id": "admin1", "username": "boss"}
ROOT = Path(__file__).resolve().parents[2]


def iso(dt):
    return maintenance.now_iso(dt)


def doc(state="operational", **extra):
    return maintenance.normalize({"state": state, "rev": 1, **extra})


# ---------------- the state machine ----------------

def test_a_scheduled_window_counts_as_active_from_its_start_whatever_the_background_task_did():
    scheduled = doc("scheduled", starts_at=iso(NOW + timedelta(minutes=5)), reason="Upgrade")
    assert maintenance.effective(scheduled, NOW) == "scheduled"
    assert maintenance.effective(scheduled, NOW + timedelta(minutes=5)) == "active"
    assert maintenance.effective(doc("scheduled", starts_at=None), NOW) == "active"  # unreadable start: closed


def test_an_unknown_stored_state_is_treated_as_active():
    assert maintenance.effective({"state": "something", "rev": 3}, NOW) == "active"


def test_transitions_are_checked():
    op = doc()
    with pytest.raises(maintenance.InvalidChange):
        maintenance.planned(op, "schedule", starts_at=iso(NOW - timedelta(minutes=1)), now=NOW)
    with pytest.raises(maintenance.InvalidChange):
        maintenance.planned(op, "reopen", now=NOW)
    with pytest.raises(maintenance.InvalidChange):
        maintenance.planned(doc("active"), "activate", now=NOW)
    with pytest.raises(maintenance.InvalidChange):
        maintenance.planned(op, "schedule", starts_at=iso(NOW + timedelta(hours=1)),
                            expected_end=iso(NOW + timedelta(minutes=30)), now=NOW)
    with pytest.raises(maintenance.InvalidChange):
        maintenance.planned(op, "activate", reason="x" * 301, now=NOW)
    planned = maintenance.planned(op, "schedule", starts_at=iso(NOW + timedelta(hours=1)), reason="  Database  upgrade ",
                                  now=NOW)
    assert planned["state"] == "scheduled" and planned["reason"] == "Database upgrade"
    assert maintenance.planned(doc("active"), "reopen", now=NOW)["state"] == "operational"
    assert maintenance.planned(op, "activate", now=NOW)["reason"] == maintenance.DEFAULT_REASON


def test_a_change_is_a_compare_and_set_on_the_revision():
    async def case():
        coll = Database().admin_state
        first = await maintenance.store(coll, "preview", 0, maintenance.planned(doc(), "activate", now=NOW))
        assert first["rev"] == 1 and first["state"] == "active"
        with pytest.raises(maintenance.StaleRevision):  # a second writer that read revision 0
            await maintenance.store(coll, "preview", 0, maintenance.planned(doc(), "activate", now=NOW))
        with pytest.raises(maintenance.StaleRevision):
            await maintenance.store(coll, "preview", 5, {"state": "operational"})
        reopened = await maintenance.store(coll, "preview", 1, maintenance.planned(first, "reopen", now=NOW))
        assert reopened["rev"] == 2 and reopened["state"] == "operational"
    run(case())


# ---------------- the server: entry points ----------------

@pytest.fixture
def closed():
    """Maintenance active in this process (as after reading the stored state)."""
    server.MAINTENANCE.update(doc=doc("active", reason="Database upgrade"), loaded=True, closing=False)
    yield
    server.MAINTENANCE.update(doc=maintenance.blank(), loaded=True, closing=False)


def member(uid="u9"):
    return {"user_id": uid, "username": uid, "role": "member"}


def expect_maintenance(error):
    assert error.value.status_code == 503
    assert "maintenance" in error.value.detail and "Database upgrade" in error.value.detail
    assert "restarting" not in error.value.detail  # never reported as a restart


def test_room_creation_is_refused(closed):
    with pytest.raises(HTTPException) as error:
        run(server.create_room(server.RoomCreateIn(target=5), member()))
    expect_maintenance(error)


def test_joining_a_room_is_refused(closed, monkeypatch):
    monkeypatch.setattr(server, "db", types.SimpleNamespace(rooms=Rooms([lobby(["u0", None, None, None], ready={})])))
    with pytest.raises(HTTPException) as error:
        run(server.join_room("ABC123", None, member()))
    expect_maintenance(error)


def test_adding_a_bot_is_refused(closed, monkeypatch):
    room = lobby(["u0", None, None, None], ready={})
    monkeypatch.setattr(server, "get_member_room", AsyncMock(return_value=room))
    with pytest.raises(HTTPException) as error:
        run(server.add_bot("ABC123", member("u0")))
    expect_maintenance(error)


def test_matchmaking_is_refused_and_nobody_lands_in_a_queue(closed, monkeypatch):
    monkeypatch.setattr(server, "mm_queue", [])
    with pytest.raises(HTTPException) as error:
        run(server.mm_join(None, member()))
    expect_maintenance(error)
    assert server.mm_queue == []


def test_a_match_start_is_refused_and_the_room_stays_a_lobby(closed, patched):
    rooms = Rooms([lobby(["u0", "u1", "u2", "u3"])])
    create = patched(rooms)
    with pytest.raises(HTTPException) as error:
        run(server._start(rooms.documents[0]))
    expect_maintenance(error)
    assert rooms.documents[0]["status"] == "lobby" and not create.called


def test_no_public_table_is_formed_from_waiting_players(closed, monkeypatch):
    monkeypatch.setattr(server, "mm_queue", ["a", "b", "c", "d"])
    assert run(server._try_match()) is None and server.mm_queue == ["a", "b", "c", "d"]


def test_new_matches_are_refused_until_the_state_was_read_once():
    server.MAINTENANCE.update(loaded=False)
    try:
        with pytest.raises(HTTPException) as error:
            run(server.create_room(server.RoomCreateIn(target=5), member()))
        assert error.value.status_code == 503 and "briefly unavailable" in error.value.detail
        assert server.platform_status()["matchmaking_open"] is False
    finally:
        server.MAINTENANCE.update(loaded=True)


def test_a_running_match_goes_on_to_its_end_during_maintenance(closed):
    import test_settlement as base

    async def case():
        db = base.make_db(base.make_game())
        service = base.make_service(db)
        await base.play(service, "AD")  # the last card of a running stake match
        await service.drain_background_tasks()
        game = db.games.docs[0]
        assert game["status"] == "finished" and game["settlement"]["status"] == "complete"
    run(case())
    status = server.platform_status()
    assert status["maintenance"]["state"] == "active" and status["matchmaking_open"] is False


# ---------------- races with a starting room (the check after the claim) ----------------

def start_db(admin_state_docs=()):
    rooms = Rooms([lobby(["u0", "u1", "u2", "u3"])])
    store = Database({"admin_state": list(admin_state_docs)})
    return rooms, types.SimpleNamespace(rooms=rooms, admin_state=store.admin_state)


def real_check(monkeypatch):
    monkeypatch.setattr(server, "maintenance_refusal_after_claim", server.maintenance_refusal_after_claim.real)


def test_maintenance_stored_by_another_process_after_the_claim_refuses_the_start(patched, monkeypatch):
    real_check(monkeypatch)
    rooms, db = start_db()
    create = patched(rooms)
    monkeypatch.setattr(server, "db", db)
    original = rooms.find_one_and_update

    async def claim_then_console_activates(*args, **kwargs):
        claimed = await original(*args, **kwargs)
        # The server-console tool stores maintenance right after this room was claimed.
        db.admin_state.docs.append({"_id": maintenance.state_id(server.ENV), "state": "active", "rev": 1,
                                    "reason": "Database upgrade"})
        return claimed
    rooms.find_one_and_update = claim_then_console_activates
    with pytest.raises(HTTPException) as error:
        run(server._start(rooms.documents[0]))
    expect_maintenance(error)
    assert rooms.documents[0]["status"] == "lobby" and not create.called


def test_an_activation_in_progress_in_this_process_refuses_the_start(patched, monkeypatch):
    real_check(monkeypatch)
    rooms, db = start_db()
    create = patched(rooms)
    monkeypatch.setattr(server, "db", db)
    original = rooms.find_one_and_update

    async def claim_then_admin_activates(*args, **kwargs):
        claimed = await original(*args, **kwargs)
        server.MAINTENANCE["closing"] = True  # the administrator's activation is being written
        return claimed
    rooms.find_one_and_update = claim_then_admin_activates
    try:
        with pytest.raises(HTTPException) as error:
            run(server._start(rooms.documents[0]))
        assert error.value.status_code == 503
    finally:
        server.MAINTENANCE["closing"] = False
    assert rooms.documents[0]["status"] == "lobby" and not create.called


def test_a_start_whose_claim_was_checked_before_the_activation_goes_on(patched, monkeypatch):
    real_check(monkeypatch)
    rooms, db = start_db()
    create = patched(rooms)
    monkeypatch.setattr(server, "db", db)
    run(server._start(rooms.documents[0]))
    assert create.called and rooms.documents[0]["status"] == "playing"
    # Maintenance switched on now does not touch it.
    server.MAINTENANCE.update(doc=doc("active", reason="Later"))
    try:
        assert rooms.documents[0]["status"] == "playing"
    finally:
        server.MAINTENANCE.update(doc=maintenance.blank())


def test_an_unreadable_state_after_the_claim_refuses_the_start(patched, monkeypatch):
    real_check(monkeypatch)
    rooms, db = start_db()
    create = patched(rooms)

    class Broken:
        async def find_one(self, *args, **kwargs):
            raise RuntimeError("primary unavailable")
    db.admin_state = Broken()
    monkeypatch.setattr(server, "db", db)
    with pytest.raises(HTTPException) as error:
        run(server._start(rooms.documents[0]))
    assert error.value.status_code == 503 and "briefly unavailable" in error.value.detail
    assert rooms.documents[0]["status"] == "lobby" and not create.called


def test_a_stake_start_is_refused_before_any_entry_is_taken(patched, monkeypatch):
    real_check(monkeypatch)
    rooms, db = start_db([{"_id": maintenance.state_id(server.ENV), "state": "scheduled", "rev": 1,
                           "starts_at": iso(datetime.now(timezone.utc) - timedelta(seconds=1)), "reason": "Database upgrade"}])
    rooms.documents[0]["stake_tier"] = "chai"
    patched(rooms)
    monkeypatch.setattr(server, "db", db)
    collect = AsyncMock()
    monkeypatch.setattr(server.wallet, "collect_entries", collect)
    with pytest.raises(HTTPException) as error:
        run(server._start(rooms.documents[0]))
    expect_maintenance(error)
    assert not collect.called and rooms.documents[0]["status"] == "lobby"


# ---------------- activation: queues, notices, audit first ----------------

def maintenance_db(audit_fails=False):
    data = Database()
    db = types.SimpleNamespace(admin_state=data.admin_state, admin_audit_logs=data.admin_audit_logs,
                               rooms=Rooms([]))

    async def no_rooms(*args, **kwargs):
        return None
    if audit_fails:
        class Failing:
            def find(self, *a, **k):
                raise RuntimeError("down")

            async def insert_one(self, *a, **k):
                raise RuntimeError("down")
        db.admin_audit_logs = Failing()
    return db


@pytest.fixture
def isolated(monkeypatch):
    db = maintenance_db()
    monkeypatch.setattr(server, "db", db)
    monkeypatch.setattr(server.games, "db", db)
    sent = []

    async def send_many(uids, message):
        sent.append((sorted(uids), message))
    monkeypatch.setattr(server.hub, "send_many", send_many)
    monkeypatch.setattr(server.hub, "sockets", {"u1": {object()}, "u2": {object()}})
    monkeypatch.setattr(server, "mm_queue", ["q1", "q2"])
    monkeypatch.setattr(server, "mm_stake_queues", {tier: [] for tier in server.mm_stake_queues})

    def empty_find(*args, **kwargs):
        class Cursor:
            def __aiter__(self):
                return self

            async def __anext__(self):
                raise StopAsyncIteration
        return Cursor()
    db.rooms.find = empty_find
    server.MAINTENANCE.update(doc=maintenance.blank(), loaded=True, closing=False, announced=(0, "operational"))
    yield db, sent
    server.MAINTENANCE.update(doc=maintenance.blank(), loaded=True, closing=False, announced=(0, "operational"))


def test_activation_is_audited_first_empties_the_queues_and_tells_everybody(isolated):
    db, sent = isolated
    new = run(server.change_maintenance("activate", ADMIN, expected_rev=0, reason="Database upgrade"))
    assert new["state"] == "active" and new["rev"] == 1
    actions = [r["action"] for r in db.admin_audit_logs.docs]
    assert actions == ["maintenance_change_requested", "maintenance_activated"]
    assert server.mm_queue == []
    closed = [(uids, m) for uids, m in sent if m["type"] == "matchmaking_closed"]
    assert closed and closed[0][0] == ["q1", "q2"] and "Database upgrade" in closed[0][1]["message"]
    notices = [m for uids, m in sent if m["type"] == "platform_state"]
    assert notices[-1]["maintenance"]["state"] == "active" and notices[-1]["matchmaking_open"] is False
    with pytest.raises(HTTPException) as error:
        server.refuse_new_play()
    expect_maintenance(error)


def test_an_audit_failure_changes_nothing(monkeypatch, isolated):
    db, _ = isolated
    failing = maintenance_db(audit_fails=True)
    db.admin_audit_logs = failing.admin_audit_logs
    with pytest.raises(Exception):
        run(server.change_maintenance("activate", ADMIN, expected_rev=0, reason="Database upgrade"))
    assert db.admin_state.docs == [] and server.MAINTENANCE["closing"] is False
    assert server.new_play_block() is None


def test_a_stale_revision_is_refused(isolated):
    run(server.change_maintenance("activate", ADMIN, expected_rev=0, reason="Database upgrade"))
    with pytest.raises(HTTPException) as error:
        run(server.change_maintenance("reopen", ADMIN, expected_rev=0))
    assert error.value.status_code == 409


def test_a_scheduled_start_is_stored_by_the_background_task_and_announced(isolated, monkeypatch):
    db, sent = isolated
    db.admin_state.docs.append({"_id": maintenance.state_id(server.ENV), "state": "scheduled", "rev": 1, "env": server.ENV,
                                "starts_at": iso(datetime.now(timezone.utc) - timedelta(seconds=2)), "reason": "Upgrade"})
    # Enforced before the task runs:
    server.MAINTENANCE.update(doc=maintenance.normalize(db.admin_state.docs[0]))
    assert server.new_play_block() and "Upgrade" in server.new_play_block()

    async def one_round():
        task = asyncio.create_task(server.maintenance_worker())
        await asyncio.sleep(0.05)
        task.cancel()
    monkeypatch.setattr(server, "MAINTENANCE_POLL_SECONDS", 60)
    run(one_round())
    assert db.admin_state.docs[0]["state"] == "active" and db.admin_state.docs[0]["rev"] == 2
    assert "maintenance_started" in [r["action"] for r in db.admin_audit_logs.docs]


# ---------------- independence from the restart drain ----------------

def test_reopening_maintenance_never_ends_a_restart_drain(isolated, monkeypatch):
    run(server.change_maintenance("activate", ADMIN, expected_rev=0, reason="Database upgrade"))
    monkeypatch.setattr(server, "drain_until", server.time.monotonic() + 120)
    monkeypatch.setattr(server, "drain_id", "d1")
    run(server.change_maintenance("reopen", ADMIN, expected_rev=1))
    assert server.drain_seconds_left() > 0 and server.current_drain_id() == "d1"
    with pytest.raises(HTTPException) as error:
        server.refuse_new_play()
    assert error.value.detail == server.DRAIN_MESSAGE


def test_the_end_of_a_restart_drain_never_reopens_maintenance(isolated, monkeypatch):
    run(server.change_maintenance("activate", ADMIN, expected_rev=0, reason="Database upgrade"))
    monkeypatch.setattr(server, "drain_until", 0.0)
    monkeypatch.setattr(server, "mm_queue", ["a", "b", "c", "d"])
    run(server._rematch_queues())  # what the drain's end runs
    assert server.mm_queue == ["a", "b", "c", "d"]  # no table formed
    with pytest.raises(HTTPException) as error:
        server.refuse_new_play()
    expect_maintenance(error)


def test_both_at_once_report_maintenance_and_each_ends_separately(isolated, monkeypatch):
    run(server.change_maintenance("activate", ADMIN, expected_rev=0, reason="Database upgrade"))
    monkeypatch.setattr(server, "drain_until", server.time.monotonic() + 120)
    status = server.platform_status()
    assert status["draining"] is True and "maintenance" in status["message"]
    monkeypatch.setattr(server, "drain_until", 0.0)
    assert "maintenance" in server.platform_status()["message"]


def test_the_activity_report_keeps_its_fields_and_adds_maintenance(isolated, monkeypatch):
    run(server.change_maintenance("activate", ADMIN, expected_rev=0, reason="Database upgrade"))
    monkeypatch.setattr(server, "is_direct_loopback", lambda request: True)
    body = run(server.internal_activity(None))
    assert body["maintenance_state"] == "active" and body["matchmaking_open"] is False
    assert {"queued_players", "active_games", "connected_players", "draining", "drain_id"} <= set(body)


def test_the_platform_status_is_public_and_says_nothing_about_any_player(isolated):
    run(server.change_maintenance("schedule", ADMIN, expected_rev=0, reason="Upgrade",
                                  starts_at=iso(datetime.now(timezone.utc) + timedelta(hours=1))))
    status = run(server.get_platform_status())
    assert set(status) == {"maintenance", "draining", "matchmaking_open", "message", "server_time"}
    assert status["maintenance"]["state"] == "scheduled" and status["matchmaking_open"] is True
    assert set(status["maintenance"]) == {"state", "reason", "starts_at", "expected_end", "mode"}


# ---------------- server-console tool ----------------

def test_the_console_tool_needs_a_private_environment_file_its_owner_and_a_terminal(tmp_path):
    env = tmp_path / "backend.env"
    env.write_text("MONGO_URL=x\n")
    os.chmod(env, 0o644)
    uid = os.stat(env).st_uid
    if os.name == "posix":
        assert "chmod 600" in maintenance_recovery.operator_problem(str(env), posix=True, euid=uid, isatty=True)
        os.chmod(env, 0o600)
        assert "service user" in maintenance_recovery.operator_problem(str(env), posix=True, euid=uid + 1, isatty=True)
        assert maintenance_recovery.operator_problem(str(env), posix=True, euid=0, isatty=True) is None
    assert "terminal" in maintenance_recovery.operator_problem(str(env), posix=False, isatty=False)
    assert "does not exist" in maintenance_recovery.operator_problem(str(tmp_path / "none"), posix=False, isatty=True)


def test_the_console_tool_refuses_bad_usage():
    assert maintenance_recovery.main([]) == 2
    assert maintenance_recovery.main(["x.env", "delete"]) == 2
    assert maintenance_recovery.main(["x.env", "reopen", "--force"]) == 2


# ---------------- rollback compatibility ----------------

def load_compat():
    spec = importlib.util.spec_from_file_location("release_compat", ROOT / "deploy" / "scripts" / "release_compat.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class SyncDB:
    def __init__(self, state=None, cancellations=0):
        self.admin_state = types.SimpleNamespace(
            find_one=lambda query, projection=None: {"state": state} if state else None)
        self.games = types.SimpleNamespace(count_documents=lambda query, limit=None: cancellations)


def release(tmp_path, *guards):
    folder = tmp_path / "release" / "backend" / "release_guards"
    folder.mkdir(parents=True)
    for guard in guards:
        (folder / guard).write_text("guard")
    return tmp_path / "release"


def test_this_release_carries_both_guard_files():
    compat = load_compat()
    assert compat.missing_guards(ROOT) == set()


@pytest.mark.parametrize("state", ["active", "scheduled"])
def test_an_older_release_is_refused_while_maintenance_is_active_or_scheduled(state):
    compat = load_compat()
    problems = compat.problems_for(SyncDB(state=state), "live", {"maintenance", "admin_void"})
    assert len(problems) == 1 and "would reopen matchmaking" in problems[0]


def test_an_older_release_is_refused_once_an_administrative_cancellation_exists():
    compat = load_compat()
    assert "administrative cancellations exist" in compat.problems_for(SyncDB(cancellations=1), "live", {"admin_void"})[0]
    assert compat.problems_for(SyncDB(), "live", {"maintenance", "admin_void"}) == []


def test_a_release_with_every_guard_is_allowed_without_reading_the_database(tmp_path, monkeypatch):
    compat = load_compat()
    monkeypatch.setattr(compat, "check", lambda *a: pytest.fail("the database must not be read"))
    assert compat.main([str(tmp_path / "missing.env"),
                        str(release(tmp_path, "persistent_maintenance.txt", "admin_void_settlement.txt",
                                    "paused_matches.txt"))]) == 0


def test_an_older_release_is_refused_when_the_database_cannot_be_read(tmp_path, monkeypatch):
    compat = load_compat()

    def broken(*args):
        raise RuntimeError("no database")
    monkeypatch.setattr(compat, "check", broken)
    assert compat.main([str(tmp_path / "x.env"), str(release(tmp_path))]) == 2
    monkeypatch.setattr(compat, "check", lambda cfg, missing: ["maintenance is active"])
    assert compat.main([str(tmp_path / "x.env"), str(tmp_path / "release")]) == 6


def test_the_rollback_and_deploy_scripts_run_the_compatibility_check():
    rollback = (ROOT / "deploy" / "scripts" / "rollback.sh").read_text(encoding="utf-8")
    deploy = (ROOT / "deploy" / "scripts" / "deploy.sh").read_text(encoding="utf-8")
    assert rollback.count("compat_gate\n") >= 2  # first and right before switching
    assert 'release_compat.py" "$SHARED/backend.env" "$PREVIOUS"' in deploy  # before the automatic switch back
    guard = (ROOT / "deploy" / "systemd" / "release-guard.conf").read_text(encoding="utf-8")
    assert "ExecStartPre=" in guard and "/opt/dehla-pakad/shared/guards/release_compat.py" in guard
