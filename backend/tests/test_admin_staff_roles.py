"""v1.2.0 Phase 0: staff roles, owner migration, recent sign-in and the audit chain."""

import asyncio
import os
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import dotenv
import pytest
from fastapi import HTTPException
from starlette.requests import Request

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

_environment_keys = ("MONGO_URL", "DB_NAME", "CLERK_PUBLISHABLE_KEY", "CLERK_SECRET_KEY")
_original_environment = {key: os.environ.get(key) for key in _environment_keys}
_original_load_dotenv = dotenv.load_dotenv
dotenv.load_dotenv = lambda *args, **kwargs: False
os.environ.update({
    "MONGO_URL": "mongodb://127.0.0.1:27017",
    "DB_NAME": "dehla_pakad_security_tests",
    "CLERK_PUBLISHABLE_KEY": "pk_test_security_audit",
    "CLERK_SECRET_KEY": "sk_test_security_audit",
})
try:
    import server  # noqa: E402
finally:
    dotenv.load_dotenv = _original_load_dotenv
    for key, value in _original_environment.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value

import audit_chain  # noqa: E402
import staff_roles  # noqa: E402
from admin_ops import (ALL_STAFF_PERMISSIONS, STAFF_ROLE_PERMISSIONS, resolve_staff_role,  # noqa: E402
                       staff_permissions, staff_role_change_denial)
from fake_mongo import Collection, Database  # noqa: E402

ENV = server.ENV
OWNER = "user_owner"
VERIFIED = {"email_addresses": [{"email_address": "owner@example.invalid", "verification": {"status": "verified"}}]}


def run(coro):
    return asyncio.run(coro)


def request(path, method="GET", claims=None):
    req = Request({
        "type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"}, "http_version": "1.1",
        "method": method, "scheme": "http", "path": path, "raw_path": path.encode(), "query_string": b"",
        "root_path": "", "headers": [], "client": ("127.0.0.1", 1), "server": ("local.test", 80), "state": {},
    })
    req.state.session_claims = claims
    return req


def user(uid, role="member", **fields):
    return {"user_id": uid, "env": ENV, "username": uid, "role": role, **fields}


def database(users):
    db = Database({"users": users})
    db.admin_state = Collection(name="admin_state")
    db.admin_role_locks = Collection(name="admin_role_locks")
    db.admin_audit_logs = Collection(unique=("env", "seq"), name="admin_audit_logs")
    return db


async def reconcile(db, owner=OWNER, clerk=VERIFIED):
    audits = []

    async def audit(action, **fields):
        audits.append((action, fields))

    async def fetch(_uid):
        if isinstance(clerk, Exception):
            raise clerk
        return clerk

    result = await staff_roles.reconcile(db, ENV, owner_user_id=owner, fetch_clerk_user=fetch, audit=audit)
    return result, audits


def by_id(db):
    return {doc["user_id"]: doc for doc in db.users.docs}


# ---------------- permission matrix ----------------

def test_permission_matrix_keeps_role_management_and_wallet_changes_narrow():
    holders = lambda permission: {role for role, perms in STAFF_ROLE_PERMISSIONS.items() if permission in perms}
    assert holders("admin:roles:manage") == {"super_admin"}
    assert holders("admin:audit:read") == {"super_admin", "platform_admin"}
    assert holders("wallet:adjust") == {"super_admin", "wallet_admin"}
    assert holders("player:ban") == {"super_admin", "platform_admin"}
    assert holders("admin:spectate") == {"super_admin", "platform_admin", "moderator"}
    assert STAFF_ROLE_PERMISSIONS["super_admin"] == ALL_STAFF_PERMISSIONS
    assert STAFF_ROLE_PERMISSIONS["member"] == frozenset()
    assert "admin:system-health:read" in STAFF_ROLE_PERMISSIONS["read_only"]
    assert not {"player:moderate", "player:ban", "wallet:adjust"} & STAFF_ROLE_PERMISSIONS["read_only"]


def test_legacy_mode_keeps_v110_permissions():
    admin = {"user_id": "a", "role": "admin", "staff_role": "wallet_admin"}
    assert resolve_staff_role(admin, migrated=False, owner_user_id=None) is None
    assert "admin:roles:manage" in staff_permissions(admin, migrated=False, owner_user_id=None)
    assert "admin:roles:manage" not in staff_permissions({"role": "moderator"}, migrated=False, owner_user_id=None)


def test_a_record_changed_by_an_older_release_follows_its_legacy_role():
    kwargs = {"migrated": True, "owner_user_id": OWNER}
    assert resolve_staff_role({"user_id": "a", "role": "admin", "staff_role": "platform_admin"}, **kwargs) == "platform_admin"
    # v1.1.0 demoted this platform admin to support after a rollback.
    assert resolve_staff_role({"user_id": "a", "role": "support", "staff_role": "platform_admin"}, **kwargs) == "support"
    # v1.1.0 promoted a wallet admin (legacy member) to admin.
    assert resolve_staff_role({"user_id": "a", "role": "admin", "staff_role": "wallet_admin"}, **kwargs) == "platform_admin"
    assert resolve_staff_role({"user_id": "a", "role": "member", "staff_role": "read_only"}, **kwargs) == "read_only"
    # Super Admin needs the owner identity as well.
    assert resolve_staff_role({"user_id": "x", "role": "admin", "staff_role": "super_admin"}, **kwargs) == "platform_admin"
    assert resolve_staff_role({"user_id": OWNER, "role": "admin", "staff_role": "super_admin"}, **kwargs) == "super_admin"


def test_role_change_rules_after_migration():
    super_perms = STAFF_ROLE_PERMISSIONS["super_admin"]
    assert staff_role_change_denial("s", "t", super_perms, "member", "platform_admin") is None
    assert staff_role_change_denial("s", "s", super_perms, "super_admin", "member")
    assert staff_role_change_denial("s", "t", super_perms, "platform_admin", "super_admin")
    assert staff_role_change_denial("s", "t", super_perms, "super_admin", "member")
    assert staff_role_change_denial("s", "t", super_perms, "member", "admin") == "Invalid role"
    assert staff_role_change_denial("p", "t", STAFF_ROLE_PERMISSIONS["platform_admin"], "member", "support") == "Not allowed"


# ---------------- migration and owner ----------------

def legacy_users():
    return [user(OWNER, "admin"), user("admin_2", "admin"), user("mod", "moderator"),
            user("sup", "support"), user("player")]


@pytest.mark.parametrize("owner, users, clerk, reason", [
    (None, None, VERIFIED, "not configured"),
    ("player", None, VERIFIED, "must already be an administrator"),
    ("nobody", None, VERIFIED, "has not signed in"),
    (OWNER, None, None, "not found in Clerk"),
    (OWNER, None, {"banned": True, **VERIFIED}, "banned or locked"),
    (OWNER, None, {"email_addresses": [{"email_address": "o@example.invalid",
                                        "verification": {"status": "unverified"}}]}, "no verified email"),
    (OWNER, [user(OWNER, "admin", account_status="banned"), user("player")], VERIFIED, "restricted"),
])
def test_no_migration_and_no_writes_without_a_valid_administrator_owner(owner, users, clerk, reason):
    db = database(users or legacy_users())
    before = db.snapshot()
    result, audits = run(reconcile(db, owner=owner, clerk=clerk))
    assert result["mode"] == "legacy" and result["status"] == "warning"
    assert reason in result["message"]
    assert db.snapshot() == before and db.admin_state.docs == [] and audits == []


def test_clerk_outage_retries_without_changing_anything():
    db = database(legacy_users())
    before = db.snapshot()
    result, audits = run(reconcile(db, clerk=staff_roles.OwnerCheckUnavailable()))
    assert result["retry"] and result["mode"] == "legacy"
    assert db.snapshot() == before and audits == []


def test_migration_maps_legacy_staff_and_is_idempotent():
    db = database(legacy_users())
    result, audits = run(reconcile(db))
    users = by_id(db)
    assert result["mode"] == "staff" and result["status"] == "ok"
    assert (users[OWNER]["staff_role"], users[OWNER]["role"]) == ("super_admin", "admin")
    assert (users["admin_2"]["staff_role"], users["admin_2"]["role"]) == ("platform_admin", "admin")
    assert users["mod"]["staff_role"] == "moderator" and users["sup"]["staff_role"] == "support"
    assert "staff_role" not in users["player"]
    assert db.admin_state.docs[0]["migrated"] and db.admin_state.docs[0]["owner_user_id"] == OWNER
    assert audits[-1][0] == "staff_roles_migrated"

    after_first = db.snapshot()
    result, audits = run(reconcile(db))
    assert result["accounts_updated"] == 0 and audits == []
    assert db.snapshot() == after_first


def test_records_changed_by_v110_after_a_rollback_are_repaired_from_the_legacy_role():
    db = database(legacy_users() + [user("wallet", "member", staff_role="wallet_admin")])
    run(reconcile(db))
    users = by_id(db)
    users["admin_2"]["role"] = "member"          # demoted while v1.1.0 was running
    users["wallet"]["role"] = "moderator"        # promoted while v1.1.0 was running
    users["player"]["role"] = "support"          # promoted while v1.1.0 was running
    result, audits = run(reconcile(db))
    users = by_id(db)
    assert "staff_role" not in users["admin_2"] and users["admin_2"]["role"] == "member"
    assert users["wallet"]["staff_role"] == "moderator"
    assert users["player"]["staff_role"] == "support"
    assert {action for action, _ in audits} == {"staff_role_reconciled"}
    assert users[OWNER]["staff_role"] == "super_admin"


def test_owner_demoted_by_v110_keeps_super_admin_and_gets_the_legacy_role_back():
    db = database(legacy_users())
    run(reconcile(db))
    by_id(db)[OWNER]["role"] = "member"
    result, _ = run(reconcile(db))
    assert result["status"] == "ok"
    assert (by_id(db)[OWNER]["staff_role"], by_id(db)[OWNER]["role"]) == ("super_admin", "admin")


def test_super_admin_moves_only_to_another_valid_administrator():
    db = database(legacy_users())
    run(reconcile(db))
    # A typo or a player's ID: nothing changes and the current owner stays.
    result, audits = run(reconcile(db, owner="player"))
    assert result["status"] == "warning" and audits == []
    assert by_id(db)[OWNER]["staff_role"] == "super_admin"
    # Removing the setting keeps the current owner too.
    result, audits = run(reconcile(db, owner=None))
    assert result["owner_user_id"] == OWNER and audits == []
    # A deliberate transfer to another administrator.
    result, audits = run(reconcile(db, owner="admin_2"))
    users = by_id(db)
    assert users["admin_2"]["staff_role"] == "super_admin"
    assert users[OWNER]["staff_role"] == "platform_admin" and users[OWNER]["role"] == "admin"
    assert db.admin_state.docs[0]["owner_user_id"] == "admin_2"
    assert audits[-1][0] == "super_admin_transferred"
    assert sum(u.get("staff_role") == "super_admin" for u in users.values()) == 1


def test_a_super_admin_written_directly_to_the_database_is_removed():
    db = database(legacy_users())
    run(reconcile(db))
    by_id(db)["mod"].update({"staff_role": "super_admin", "role": "admin"})
    run(reconcile(db))
    assert by_id(db)["mod"]["staff_role"] == "platform_admin"


# ---------------- server integration ----------------

@pytest.fixture
def staff_mode(monkeypatch):
    monkeypatch.setattr(server, "STAFF_STATE", {"migrated": True, "owner_user_id": OWNER, "mode": "staff",
                                                "status": "ok", "message": "Owner confirmed"})
    server._admin_request_hits.clear()


def install(monkeypatch, db):
    monkeypatch.setattr(server, "db", db)
    monkeypatch.setattr(server.games, "db", db)
    monkeypatch.setattr(server.games, "revoke_admin_spectators", AsyncMock(return_value=0))
    monkeypatch.setattr(server.voice_service, "revoke_admin_user", AsyncMock(return_value=0))


def migrated_users():
    return [user(OWNER, "admin", staff_role="super_admin"), user("admin_2", "admin", staff_role="platform_admin"),
            user("mod", "moderator", staff_role="moderator"), user("player")]


def actor(uid):
    doc = by_id_static[uid]
    return {**doc, "staff_role": server.staff_role_of(doc), "permissions": server.permissions_of(doc)}


by_id_static = {doc["user_id"]: doc for doc in migrated_users()}
FRESH = {"fva": [2, -1]}


def test_recent_auth_reads_the_clerk_fva_claim():
    assert server.recent_auth_problem({"fva": [3, -1]}) is None
    assert server.recent_auth_problem({"fva": [300, 4]}) is None          # second factor counts when present
    assert server.recent_auth_problem({"fva": [3, 45]})                     # stale second factor
    assert server.recent_auth_problem({"fva": [10, -1]})                    # exactly the limit is too old
    assert server.recent_auth_problem({"fva": [-1, -1]})
    assert server.recent_auth_problem({})                                    # claim missing: fail closed
    assert server.recent_auth_problem({"fva": [True, -1]})
    assert server.recent_auth_problem(None)


def test_role_change_without_a_recent_sign_in_returns_the_clerk_hint_and_changes_nothing(monkeypatch, staff_mode):
    db = database(migrated_users())
    install(monkeypatch, db)
    with pytest.raises(server.RecentAuthRequired):
        run(server.set_role("player", server.RoleIn(role="support"),
                            request("/api/users/player/role", "PATCH", {"fva": [45, -1]}), actor(OWNER)))
    assert "staff_role" not in by_id(db)["player"]
    assert db.admin_audit_logs.docs[-1]["action"] == "recent_auth_required"
    response = run(server.recent_auth_required_response(None, server.RecentAuthRequired("x")))
    assert response.status_code == 403
    assert b'"reason":"reverification-error"' in response.body


def test_super_admin_assigns_roles_with_dual_written_legacy_role(monkeypatch, staff_mode):
    db = database(migrated_users())
    install(monkeypatch, db)
    req = lambda uid: request(f"/api/users/{uid}/role", "PATCH", FRESH)
    assert run(server.set_role("player", server.RoleIn(role="wallet_admin"), req("player"), actor(OWNER))) == \
        {"user_id": "player", "role": "wallet_admin"}
    assert (by_id(db)["player"]["staff_role"], by_id(db)["player"]["role"]) == ("wallet_admin", "member")
    run(server.set_role("mod", server.RoleIn(role="member"), req("mod"), actor(OWNER)))
    assert "staff_role" not in by_id(db)["mod"] and by_id(db)["mod"]["role"] == "member"
    server.games.revoke_admin_spectators.assert_awaited_with("mod")
    entry = db.admin_audit_logs.docs[-1]
    assert (entry["action"], entry["previous_value"], entry["new_value"]) == ("role_changed", "moderator", "member")


@pytest.mark.parametrize("acting, target, role, status", [
    ("admin_2", "player", "support", 403),        # platform admins cannot manage roles
    (OWNER, "admin_2", "super_admin", 403),       # Super Admin is never assigned through the API
    (OWNER, OWNER, "member", 403),                # nobody changes their own role
])
def test_role_changes_that_are_refused(monkeypatch, staff_mode, acting, target, role, status):
    db = database(migrated_users())
    install(monkeypatch, db)
    before = db.snapshot()["users"]
    guard = server.require_role_manager()
    req = request(f"/api/users/{target}/role", "PATCH", FRESH)

    async def attempt():
        member = await guard(req, actor(acting))
        return await server.set_role(target, server.RoleIn(role=role), req, member)

    with pytest.raises(HTTPException) as denied:
        run(attempt())
    assert denied.value.status_code == status
    assert db.snapshot()["users"] == before
    assert db.admin_audit_logs.docs[-1]["success"] is False


def test_owner_cannot_be_demoted_by_another_super_admin_record(monkeypatch, staff_mode):
    users = migrated_users()
    users[1]["staff_role"] = "super_admin"  # forged: not the owner, so it only counts as platform_admin
    db = database(users)
    install(monkeypatch, db)
    forged = {**users[1], "permissions": server.permissions_of(users[1])}
    with pytest.raises(HTTPException):
        run(server.require_role_manager()(request("/api/users/x/role", "PATCH", FRESH), forged))


def test_new_admin_email_sign_ups_do_not_become_administrators_after_migration(monkeypatch, staff_mode):
    db = database([])
    install(monkeypatch, db)
    monkeypatch.setattr(server, "_clerk_identity", lambda _uid: ("admin@example.invalid", True))
    monkeypatch.setattr(server, "enforce_active_session", AsyncMock())
    member = run(server.current_member(request("/api/me"), {"user_id": "new_user"}))
    assert member["role"] == "member" and member["permissions"] == frozenset()


def test_privileged_sessions_end_when_the_permission_is_gone(monkeypatch, staff_mode):
    db = database(migrated_users())
    install(monkeypatch, db)
    monkeypatch.setattr(server.games.spectators, "admin_members", {("game-1", "mod"), ("game-1", "admin_2")})
    by_id(db)["mod"].update({"role": "member"})   # access removed elsewhere (another release, or the database)
    revoked = run(server.revalidate_privileged_sessions())
    assert revoked == 1
    server.games.revoke_admin_spectators.assert_awaited_once_with("mod")
    assert db.admin_audit_logs.docs[-1]["action"] == "privileged_session_revoked"


# ---------------- audit chain ----------------

def test_audit_records_are_chained_and_tampering_is_detected():
    async def case():
        logs = Collection(unique=("env", "seq"), name="admin_audit_logs")
        logs.docs.append({"env": ENV, "action": "from_v110", "timestamp": "2026-12-01T00:00:00Z"})
        token = audit_chain.request_id_var.set("req-1")
        try:
            for index in range(4):
                await audit_chain.append(logs, {"env": ENV, "action": f"a{index}", "request_id": "req-1"}, ENV)
        finally:
            audit_chain.request_id_var.reset(token)
        chained = [doc for doc in logs.docs if "seq" in doc]
        assert [doc["seq"] for doc in chained] == [1, 2, 3, 4]
        assert chained[1]["prev_hash"] == chained[0]["hash"]
        result = await audit_chain.verify(logs, ENV)
        assert (result["status"], result["checked"], result["unchained_records"]) == ("ok", 4, 1)
        assert result["window_complete"]

        chained[1]["reason"] = "edited"
        assert (await audit_chain.verify(logs, ENV))["problems"][0] == {"seq": 2, "problem": "record changed"}
        chained[1].pop("reason")
        logs.docs.remove(chained[2])
        problems = (await audit_chain.verify(logs, ENV))["problems"]
        assert problems == [{"seq": 4, "problem": "missing records after 2"}]

    run(case())


def test_concurrent_audit_writes_get_distinct_positions():
    async def case():
        logs = Collection(unique=("env", "seq"), name="admin_audit_logs")
        await asyncio.gather(*(audit_chain.append(logs, {"env": ENV, "action": f"a{i}"}, ENV) for i in range(20)))
        assert sorted(doc["seq"] for doc in logs.docs) == list(range(1, 21))
        assert (await audit_chain.verify(logs, ENV))["status"] == "ok"

    run(case())


def test_game_service_audit_records_carry_the_request_id(monkeypatch):
    db = database([])
    install(monkeypatch, db)

    async def case():
        token = audit_chain.request_id_var.set("abc123")
        try:
            await server.games.audit_admin("admin_2", "dashboard_viewed")
        finally:
            audit_chain.request_id_var.reset(token)

    run(case())
    record = db.admin_audit_logs.docs[-1]
    assert record["request_id"] == "abc123" and record["seq"] == 1 and len(record["hash"]) == 64


# ---------------- owner recovery tool ----------------

def test_owner_recovery_only_accepts_a_verified_unrestricted_existing_account():
    import owner_recovery
    assert owner_recovery.recovery_problem(user("asha"), VERIFIED) is None
    assert owner_recovery.recovery_problem(None, VERIFIED)
    assert owner_recovery.recovery_problem({"user_id": "x", "env": ENV}, VERIFIED)          # no username
    assert owner_recovery.recovery_problem(user("asha", account_status="banned"), VERIFIED)
    assert owner_recovery.recovery_problem(user("asha"), None)                               # unknown to Clerk
    assert owner_recovery.recovery_problem(user("asha"), {"locked": True, **VERIFIED})
    assert owner_recovery.main(["only-one-argument"]) == 2


# ---------------- final review: focused cases ----------------

def test_after_migration_a_clerk_outage_or_missing_owner_never_returns_to_legacy():
    db = database(legacy_users())
    run(reconcile(db))
    for owner, clerk in ((OWNER, staff_roles.OwnerCheckUnavailable()), (None, VERIFIED), ("player", VERIFIED),
                         (OWNER, {"banned": True, **VERIFIED})):
        result, _ = run(reconcile(db, owner=owner, clerk=clerk))
        assert result["mode"] == "staff" and result["owner_user_id"] == OWNER
    assert by_id(db)[OWNER]["staff_role"] == "super_admin"


def test_an_interrupted_migration_grants_nothing_extra_and_completes_on_the_next_start():
    from fake_mongo import Crash
    users = legacy_users() + [user("wallet", "member")]
    db = database(users)
    legacy_permissions = {u["user_id"]: staff_permissions(u, migrated=False, owner_user_id=None) for u in users}
    writes = []

    def crash_on_third(when, label, _payload):
        if when == "before" and label == "users.update_one":
            writes.append(label)
            if len(writes) == 3:
                raise Crash()

    db.hook = crash_on_third
    with pytest.raises(Crash):
        run(reconcile(db))
    db.hook = None
    assert db.admin_state.docs == []  # not marked done: the server stays in legacy mode
    for uid, doc in by_id(db).items():
        assert staff_permissions(doc, migrated=False, owner_user_id=None) == legacy_permissions[uid]
    result, _ = run(reconcile(db))
    assert result["mode"] == "staff"
    assert [by_id(db)[uid].get("staff_role") for uid in (OWNER, "admin_2", "mod", "sup")] == \
        ["super_admin", "platform_admin", "moderator", "support"]


def test_nothing_changes_when_the_audit_record_cannot_be_written():
    db = database(legacy_users())
    before = db.snapshot()

    async def failing_audit(*_args, **_kwargs):
        raise RuntimeError("audit store unavailable")

    async def fetch(_uid):
        return VERIFIED

    with pytest.raises(RuntimeError):
        run(staff_roles.reconcile(db, ENV, owner_user_id=OWNER, fetch_clerk_user=fetch, audit=failing_audit))
    assert db.snapshot() == before and db.admin_state.docs == []


def legacy_role_change(target, stamp, **extra):
    # What v1.1.0 writes: no seq, no chain_error.
    return {"env": ENV, "admin_id": "admin_2", "action": "role_changed", "target_type": "player", "target_id": target,
            "timestamp": stamp, "success": True, "previous_value": "support", "new_value": "member", **extra}


def test_a_revocation_made_by_v110_is_not_undone_by_a_stale_staff_role():
    db = database(legacy_users() + [user("wallet", "member"), user("reader", "member")])
    run(reconcile(db))
    for uid, staff in (("wallet", "wallet_admin"), ("reader", "read_only")):
        by_id(db)[uid].update({"staff_role": staff, "staff_role_updated_at": "2026-12-03T10:00:00.000Z"})
    # Rolled back: v1.1.0 promoted "wallet" to support and then back to member (explicit revocation).
    db.admin_audit_logs.docs.append(legacy_role_change("wallet", "2026-12-04T09:00:00.000Z"))
    # Older v1.1.0 history and a v1.2.0 record that lost its chain do not count.
    db.admin_audit_logs.docs.append(legacy_role_change("reader", "2026-12-01T09:00:00.000Z"))
    db.admin_audit_logs.docs.append(legacy_role_change("reader", "2026-12-05T09:00:00.000Z", chain_error=True))
    run(reconcile(db))
    users = by_id(db)
    assert "staff_role" not in users["wallet"] and users["wallet"]["role"] == "member"
    assert users["reader"]["staff_role"] == "read_only"


def test_role_change_is_not_made_when_its_audit_record_fails(monkeypatch, staff_mode):
    db = database(migrated_users())
    install(monkeypatch, db)
    monkeypatch.setattr(server.games, "audit_admin", AsyncMock(side_effect=RuntimeError("audit store unavailable")))
    with pytest.raises(RuntimeError):
        run(server.set_role("player", server.RoleIn(role="support"),
                            request("/api/users/player/role", "PATCH", FRESH), actor(OWNER)))
    assert "staff_role" not in by_id(db)["player"]


def test_role_change_records_request_and_completion(monkeypatch, staff_mode):
    db = database(migrated_users())
    install(monkeypatch, db)
    run(server.set_role("player", server.RoleIn(role="support", reason="Rota"),
                        request("/api/users/player/role", "PATCH", FRESH), actor(OWNER)))
    actions = [doc["action"] for doc in db.admin_audit_logs.docs]
    assert actions[-2:] == ["role_change_requested", "role_changed"]
    assert by_id(db)["player"]["staff_role_updated_at"].endswith("Z")


@pytest.mark.parametrize("fva, ok", [
    ([3, -1], True),      # no MFA: password confirmed 3 minutes ago
    ([45, 3], True),      # MFA: second factor confirmed 3 minutes ago
    ([3, 45], False),     # MFA: only the first factor is recent
    ([-1, 3], False),     # first factor never verified: not a valid session
    ([3, -5], False),     # unexpected negative
    ([9, -1], True), ([10, -1], False),
    (["3", -1], False), ([3.0, -1], False), ([3], False), ([3, -1, 0], False), (None, False), ("3,-1", False),
])
def test_recent_auth_fva_values(fva, ok):
    assert (server.recent_auth_problem({"fva": fva}) is None) is ok


def test_audit_values_are_stored_exactly_as_hashed_and_duplicates_are_reported():
    from datetime import datetime, timezone

    async def case():
        logs = Collection(name="admin_audit_logs")  # no unique index: as before the index is built
        await audit_chain.append(logs, {"env": ENV, "action": "a", "new_value": {"at": datetime.now(timezone.utc)}}, ENV)
        assert isinstance(logs.docs[0]["new_value"]["at"], str)
        assert (await audit_chain.verify(logs, ENV))["status"] == "ok"
        twin = {**logs.docs[0]}
        logs.docs.append(twin)
        result = await audit_chain.verify(logs, ENV)
        assert {"seq": 1, "problem": "two records share this position"} in result["problems"]
        assert result["total_chained"] == 2 and result["limit"] == 20000

    run(case())
