"""Admin > Live matches and the cancellation endpoint (v1.2.0 Phase 1): the switch, the permission, the
recent sign-in, the reason and the typed confirmation, audit first, idempotency, the cancellation history,
and the player's informational history row with an accurate refund status."""
import asyncio
import sys
from pathlib import Path

import pytest
from fastapi import HTTPException

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_settlement as base  # noqa: E402
from test_admin_staff_roles import request  # noqa: E402
import server  # noqa: E402
from admin_ops import STAFF_ROLE_PERMISSIONS  # noqa: E402

FRESH, STALE = {"fva": [2, -1]}, {"fva": [45, -1]}
ADMIN = {"user_id": "admin1", "username": "boss", "role": "admin", "staff_role": "platform_admin"}
REASON = "Server issue affecting this table"


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def live(monkeypatch):
    db = base.make_db(base.make_game())
    service = base.make_service(db)
    sent = []

    async def send_many(uids, message):
        sent.append((sorted(uids), message))
    service.hub.send_many = send_many
    monkeypatch.setattr(server, "db", db)
    monkeypatch.setattr(server, "games", service)
    monkeypatch.setattr(server, "hub", service.hub)
    monkeypatch.setenv("ADMIN_CANCEL_ENABLED", "true")
    yield db, service, sent
    run(service.drain_background_tasks())


def cancel(body=None, claims=FRESH, gid="g1"):
    body = body or server.MatchCancelIn(reason=REASON, confirm_code="ROOM01")
    return run(server.admin_cancel_match(gid, body, request(f"/api/admin/matches/{gid}/cancel", "POST", claims), ADMIN))


def actions(db):
    return [r["action"] for r in db.admin_audit_logs.docs]


def test_only_super_and_platform_admins_may_cancel():
    holders = sorted(role for role, perms in STAFF_ROLE_PERMISSIONS.items() if "admin:matches:cancel" in perms)
    assert holders == ["platform_admin", "super_admin"]


def test_cancellation_is_off_unless_switched_on_and_the_guard_file_is_present(live, monkeypatch):
    db, _, _ = live
    monkeypatch.delenv("ADMIN_CANCEL_ENABLED")
    with pytest.raises(HTTPException) as error:
        cancel()
    assert error.value.status_code == 409 and "switched off" in error.value.detail
    monkeypatch.setenv("ADMIN_CANCEL_ENABLED", "true")
    monkeypatch.setattr(server, "ADMIN_VOID_GUARD", Path("does-not-exist.txt"))
    with pytest.raises(HTTPException):
        cancel()
    assert db.games.docs[0]["status"] == "active" and actions(db) == []


def test_a_stale_sign_in_is_refused_and_nothing_changes(live):
    db, _, _ = live
    with pytest.raises(server.RecentAuthRequired):
        cancel(claims=STALE)
    assert db.games.docs[0]["status"] == "active"
    assert actions(db) == ["recent_auth_required"]


def test_a_reason_and_the_exact_room_code_are_required(live):
    db, _, _ = live
    with pytest.raises(HTTPException) as error:
        cancel(server.MatchCancelIn(reason="too short", confirm_code="ROOM01"))
    assert error.value.status_code == 400
    with pytest.raises(HTTPException) as error:
        cancel(server.MatchCancelIn(reason=REASON, confirm_code="ROOM02"))
    assert error.value.status_code == 400
    assert db.games.docs[0]["status"] == "active" and actions(db) == []


def test_a_cancellation_is_audited_before_and_after_and_reports_the_refunds_truthfully(live):
    db, _, sent = live
    reply = cancel()
    assert reply["result"] == "cancelled"
    assert actions(db) == ["match_cancel_requested", "match_cancelled"]
    view = reply["cancellation"]
    assert view["reason"] == REASON and view["cancelled_by"]["username"] == "boss"
    assert view["refund_status"] == "refunded"  # the settlement was verified complete
    assert sorted(r["user_id"] for r in view["refunds"]) == base.UIDS
    assert db.games.docs[0]["settlement"]["status"] == "complete"
    notice = [m for _, m in sent if m.get("type") == "match_cancelled"]
    assert notice and notice[0]["by_admin"] and notice[0]["reason"] == REASON


def test_a_second_request_returns_the_stored_cancellation_and_changes_nothing(live):
    db, _, _ = live
    cancel()
    balances = base.balance(db)
    again = cancel()
    assert again["result"] == "already_cancelled" and base.balance(db) == balances
    assert len(db.cancelled_matches.docs) == 1


def test_an_audit_failure_before_the_cancellation_changes_nothing(live, monkeypatch):
    db, service, _ = live

    async def broken(*args, **kwargs):
        raise RuntimeError("audit store down")
    monkeypatch.setattr(service, "audit_admin", broken)
    with pytest.raises(RuntimeError):
        cancel()
    assert db.games.docs[0]["status"] == "active" and "g1" in service.games


def test_a_match_that_already_ended_another_way_is_a_conflict(live):
    db, service, _ = live
    run(service.cancel("g1", "u0"))
    with pytest.raises(HTTPException) as error:
        cancel()
    assert error.value.status_code == 409
    assert db.games.docs[0]["settlement"]["outcome"] == "exit_refund"


def test_pending_and_review_are_never_reported_as_refunded():
    plan = {"status": "pending", "players": [{"coin_action": "refund"}]}
    assert server.refund_status(plan) == "pending"
    assert server.refund_status({**plan, "status": "needs_review"}) == "under_review"
    assert server.refund_status({**plan, "status": "complete"}) == "refunded"
    assert server.refund_status({"status": "complete", "players": [{"coin_action": None}]}) == "not_applicable"


def test_live_matches_show_no_hidden_cards(live, monkeypatch):
    monkeypatch.setattr(server, "member_can", lambda member, permission: True)
    reply = run(server.admin_live_matches(ADMIN))
    [match] = reply["matches"]
    assert match["room_code"] == "ROOM01" and match["stake"]["entry"] == 100 and len(match["players"]) == 4
    text = repr(match)
    assert "hands" not in text and "'AD'" not in text and "QD" not in text
    assert reply["can_cancel"] is True and "readiness" in reply


def test_the_cancellation_history_lists_it(live):
    cancel()
    [row] = run(server.admin_match_cancellations(ADMIN))
    assert row["game_id"] == "g1" and row["reason"] == REASON and row["refund_status"] == "refunded"


def test_the_players_own_history_shows_it_as_cancelled_by_an_administrator_and_counts_nothing(live):
    db, _, _ = live
    cancel()
    rows = run(server.match_history(None, {"user_id": "u1"}))
    [row] = rows
    assert row["kind"] == "admin_cancelled" and row["reason"] == REASON and row["game_type"] == "dehla_pakad"
    assert row["refund"] == {"amount": 100, "status": "refunded"} and "refunds" not in row
    assert db.matches.docs == []
    # Another player's history, seen by somebody else, does not list it.
    async def by_name(*args, **kwargs):
        return {"user_id": "u1"}
    db.users.find_one = by_name
    assert run(server.match_history("u1", {"user_id": "u2"})) == []


def test_a_refund_still_pending_or_under_review_is_shown_as_such(live):
    db, _, _ = live
    cancel()
    db.games.docs[0]["settlement"]["status"] = "pending"
    assert run(server.match_history(None, {"user_id": "u1"}))[0]["refund"]["status"] == "pending"
    db.games.docs[0]["settlement"]["status"] = "needs_review"
    assert run(server.match_history(None, {"user_id": "u1"}))[0]["refund"]["status"] == "under_review"
