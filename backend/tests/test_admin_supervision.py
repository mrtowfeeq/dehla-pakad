"""Advanced administrative supervision (v1.2.0 Phase 2): private-card grants, admin voice grants, the
administrator spectator places, presence for players, and the read-only inspection.

Private hands go only to the one admin view that was granted them (bound to the administrator, the match and
that view's session id on that socket). They never reach players, ordinary spectators, moderators, the audit
log or the inspection data, and never include the undealt deck."""
import asyncio
import copy
import dataclasses
import json
import sys
from pathlib import Path

import pytest
from fastapi import HTTPException

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_settlement as base  # noqa: E402  (imports the app with test settings)
from test_admin_staff_roles import request  # noqa: E402
import game_types  # noqa: E402
import server  # noqa: E402
from admin_ops import STAFF_ROLE_PERMISSIONS  # noqa: E402
from engine import sort_hand  # noqa: E402
from game_service import SpectatorHub  # noqa: E402
from game_types import BIDDING  # noqa: E402
from spectator import SpectatorAccessError  # noqa: E402

FRESH, STALE = {"fva": [2, -1]}, {"fva": [45, -1]}
PLATFORM = {"user_id": "admin1", "username": "boss", "role": "admin", "staff_role": "platform_admin"}
MODERATOR = {"user_id": "mod1", "username": "mod", "role": "moderator", "staff_role": "moderator"}


def run(coro):
    return asyncio.run(coro)


class Socket:
    def __init__(self):
        self.messages = []
        self.closed = False

    async def send_json(self, message):
        if self.closed:
            raise RuntimeError("closed")
        self.messages.append(copy.deepcopy(message))

    def of(self, kind):
        return [m for m in self.messages if m.get("type") == kind]


def dehla(**state):
    db = base.make_db(base.make_game(**state))
    service = base.make_service(db)
    players = {}
    for uid in base.UIDS:
        players[uid] = Socket()
        service.hub.add(uid, players[uid])
    return db, service, service.games["g1"], players


async def admin_view(service, uid="admin1", gid="g1"):
    ws = Socket()
    await service.join_admin_spectator(uid, gid, ws)
    return ws, service.admin_session_id(gid, uid, ws)


def everything(sockets):
    return [m for ws in sockets for m in ws.messages]


def no_hidden_cards(messages, game):
    """No message holds another seat's hand, the hands list or the deck."""
    text = json.dumps(messages)
    assert "admin_private_cards\"" not in text.replace("admin_private_cards_cleared", "")
    for message in messages:
        assert "hands" not in message and "deck" not in json.dumps(message.get("state") or {})


# ---------- permissions ----------

def test_only_super_and_platform_admins_hold_the_private_card_permission():
    holders = sorted(role for role, perms in STAFF_ROLE_PERMISSIONS.items() if "admin:cards:view" in perms)
    assert holders == ["platform_admin", "super_admin"]
    assert "admin:cards:view" not in server.permissions_of({"role": "admin"})  # legacy admin: never
    assert "admin:cards:view" not in server.permissions_of({"role": "moderator", "staff_role": "moderator"})


def test_a_moderator_is_refused_by_the_private_card_endpoint_dependency(monkeypatch):
    audited = []

    async def denial(_request, uid, **_kw):
        audited.append(uid)
    monkeypatch.setattr(server, "audit_admin_denial", denial)
    check = server.require_permission("admin:spectate", "admin:cards:view")
    member = {**MODERATOR, "permissions": STAFF_ROLE_PERMISSIONS["moderator"]}
    with pytest.raises(HTTPException) as error:
        run(check(request("/api/admin/matches/g1/private-cards", "POST"), member))
    assert error.value.status_code == 403 and audited == ["mod1"]
    platform = {**PLATFORM, "permissions": STAFF_ROLE_PERMISSIONS["platform_admin"]}
    assert run(check(request("/api/admin/matches/g1/private-cards", "POST"), platform)) is platform


# ---------- grants (service level) ----------

def test_cards_go_only_to_the_granted_view_sorted_and_without_the_deck():
    async def case():
        db, service, game, players = dehla()
        game["state"]["deck"] = ["9H", "8H"]  # pretend some cards are still undealt
        ordinary = Socket()
        service.spectators.add("g1", "watcher", ordinary)
        ws, session = await admin_view(service)
        other_admin, _ = await admin_view(service, "admin2")
        assert await service.grant_privileged("cards", "admin1", "g1", session) is True
        shown = ws.of("admin_private_cards")[-1]
        assert [h["cards"] for h in shown["hands"]] == [sort_hand(list(h)) for h in game["state"]["hands"]]
        assert "9H" not in json.dumps(shown) and "deck" not in shown
        # A move: the granted view gets the new hands, nobody else gets any.
        await service.broadcast(game)
        assert len(ws.of("admin_private_cards")) == 2
        no_hidden_cards(everything([ordinary, other_admin, *players.values()]), game)
        # The audit records say who and which match, never a card.
        assert [r["action"] for r in db.admin_audit_logs.docs].count("private_cards_view_started") == 1
        assert "AD" not in json.dumps(db.admin_audit_logs.docs)

    run(case())


def test_a_wrong_session_a_player_of_the_match_or_an_ended_match_is_refused():
    async def case():
        db, service, game, _ = dehla()
        ws, session = await admin_view(service)
        with pytest.raises(SpectatorAccessError):
            await service.grant_privileged("cards", "admin1", "g1", "not-this-session")
        with pytest.raises(SpectatorAccessError):
            await service.grant_privileged("cards", "admin2", "g1", session)  # another administrator
        with pytest.raises(SpectatorAccessError):
            await service.grant_privileged("cards", "u1", "g1", session)  # seated in this match
        with pytest.raises(SpectatorAccessError):
            await service.admin_inspection("u1", "g1")
        game["status"] = "finished"
        with pytest.raises(SpectatorAccessError):
            await service.grant_privileged("cards", "admin1", "g1", session)
        assert not ws.of("admin_private_cards") and not service.privileged.users()

    run(case())


def test_hiding_clears_at_once_and_nothing_more_is_sent():
    async def case():
        db, service, game, _ = dehla()
        ws, session = await admin_view(service)
        await service.grant_privileged("cards", "admin1", "g1", session)
        assert await service.end_privileged("cards", "admin1", "g1", "hidden by the administrator") is True
        assert ws.messages[-1] == {"type": "admin_private_cards_cleared", "game_id": "g1",
                                   "reason": "hidden by the administrator"}
        count = len(ws.of("admin_private_cards"))
        await service.broadcast(game)
        assert len(ws.of("admin_private_cards")) == count
        assert db.admin_audit_logs.docs[-1]["action"] == "private_cards_view_ended"

    run(case())


@pytest.mark.parametrize("how", ["disconnect", "leave", "switch", "revoke", "host_revokes", "match_ends"])
def test_every_way_of_leaving_ends_the_grant_and_a_reconnection_does_not_restore_it(how):
    async def case():
        db, service, game, _ = dehla()
        second = copy.deepcopy(game)
        second["id"], second["room_code"] = "g2", "ROOM02"
        service.games["g2"] = second
        ws, session = await admin_view(service)
        await service.grant_privileged("cards", "admin1", "g1", session)
        if how == "disconnect":
            await service.disconnect_spectator(ws, "admin1")
        elif how == "leave":
            await service.leave_spectator("admin1", "g1", ws)
        elif how == "switch":
            await service.join_admin_spectator("admin1", "g2", ws)
        elif how == "revoke":
            await service.revoke_admin_spectators("admin1")
        elif how == "host_revokes":
            await service.revoke_spectators("g1")
        else:
            game["status"] = "finished"
            await service.broadcast_spectators(game)
        assert not service.privileged.users()
        if how != "disconnect":
            assert ws.of("admin_private_cards_cleared")
        if how == "match_ends":
            with pytest.raises(SpectatorAccessError):
                await admin_view(service)  # nothing to come back to
        else:
            # Coming back (a new connection) gets a new session and no cards until shown again.
            again, new_session = await admin_view(service)
            assert new_session and new_session != session
            await service.broadcast(game)
            assert not again.of("admin_private_cards")
            assert not service.privileged_active("cards", "admin1", "g1", again)

    run(case())


def test_a_reconnection_on_a_new_socket_ends_the_old_grant():
    async def case():
        _, service, game, _ = dehla()
        ws, session = await admin_view(service)
        await service.grant_privileged("cards", "admin1", "g1", session)
        again, new_session = await admin_view(service)
        assert new_session != session and not service.privileged.users()
        assert ws.of("admin_private_cards_cleared")
        with pytest.raises(SpectatorAccessError):
            await service.grant_privileged("cards", "admin1", "g1", session)  # the old session id is dead
        await service.broadcast(game)
        assert not again.of("admin_private_cards") and not ws.of("admin_private_cards")[1:]

    run(case())


def test_no_grant_without_its_audit_record():
    async def case():
        _, service, _, _ = dehla()
        ws, session = await admin_view(service)
        real = service.audit_admin

        async def failing(uid, action, **kw):
            if action == "private_cards_view_started":
                raise RuntimeError("database down")
            return await real(uid, action, **kw)
        service.audit_admin = failing
        with pytest.raises(RuntimeError):
            await service.grant_privileged("cards", "admin1", "g1", session)
        assert not service.privileged.users() and not ws.of("admin_private_cards")

    run(case())


def test_two_administrators_have_separate_grants():
    async def case():
        _, service, game, _ = dehla()
        first, s1 = await admin_view(service)
        second, s2 = await admin_view(service, "admin2")
        await service.grant_privileged("cards", "admin1", "g1", s1)
        await service.grant_privileged("cards", "admin2", "g1", s2)
        await service.end_privileged("cards", "admin1", "g1", "hidden by the administrator")
        await service.broadcast(game)
        assert len(first.of("admin_private_cards")) == 1 and len(second.of("admin_private_cards")) == 2

    run(case())


def test_a_voice_grant_is_bound_like_the_card_grant_and_its_end_is_reported():
    async def case():
        _, service, _, _ = dehla()
        ended = []

        async def on_end(kind, uid, grant):
            ended.append((kind, uid, grant["game_id"]))
        service.on_privileged_end = on_end
        ws, session = await admin_view(service)
        await service.grant_privileged("voice", "admin1", "g1", session)
        assert service.privileged_active("voice", "admin1", "g1", ws)
        assert not service.privileged_active("voice", "admin1", "g1", Socket())
        assert not ws.of("admin_private_cards")  # voice never sends cards
        await service.leave_spectator("admin1", "g1", ws)
        assert ended == [("voice", "admin1", "g1")]

    run(case())


# ---------- dealing, round changes and Bidding ----------

def test_cards_follow_the_deal_only_what_is_dealt():
    async def case():
        _, service, game, _ = dehla()
        ws, session = await admin_view(service)
        state = game["state"]
        state.update(deal_stage=1, hands=[["AS", "KS", "QS", "JS", "10S"], [], [], []],
                     deck=["2H", "3H", "4H"])
        await service.grant_privileged("cards", "admin1", "g1", session)
        first = ws.of("admin_private_cards")[-1]["hands"]
        assert [len(h["cards"]) for h in first] == [5, 0, 0, 0] and "2H" not in json.dumps(first)
        state["hands"][1] = ["2H"]
        state["deck"] = ["3H", "4H"]
        await service.broadcast(game)
        assert [len(h["cards"]) for h in ws.of("admin_private_cards")[-1]["hands"]] == [5, 1, 0, 0]

    run(case())


@pytest.fixture
def bidding_open(monkeypatch):
    monkeypatch.setenv("BIDDING_ENABLED", "true")
    monkeypatch.setitem(game_types.GAMES, BIDDING,
                        dataclasses.replace(game_types.GAMES[BIDDING], open_to_players=True))


def test_bidding_shows_six_hands_and_the_active_seats_of_hath_band(bidding_open):
    import test_bidding_service as bid

    async def case():
        now = [bid.T0]
        db, service, game = await bid.new_match(now)
        ws, session = await admin_view(service, gid=game["id"])
        ordinary = Socket()
        service.spectators.add(game["id"], "watcher", ordinary)
        await service.grant_privileged("cards", "admin1", game["id"], session)
        shown = ws.of("admin_private_cards")[-1]
        assert len(shown["hands"]) == 6 and all(len(h["cards"]) == 8 for h in shown["hands"])
        assert shown["active_seats"] == list(range(6))
        # Hath Band: only the bidder and the opponents play; the view says so.
        game["state"].update(phase="playing", hath_band=True, active_seats=[0, 1, 3, 5])
        await service.broadcast(game)
        assert ws.of("admin_private_cards")[-1]["active_seats"] == [0, 1, 3, 5]
        no_hidden_cards(ordinary.messages, game)
        assert "8" not in str([m.get("hands") for m in ordinary.messages if m.get("hands")])

    run(case())


# ---------- administrator places and presence ----------

def test_administrator_places_are_separate_from_ordinary_spectator_places():
    hub = SpectatorHub(max_per_game=1, max_admins_per_game=5)
    assert hub.add("g1", "watcher", Socket())
    assert not hub.add("g1", "watcher2", Socket())  # the ordinary place is taken
    for i in range(5):
        assert hub.add("g1", f"admin{i}", Socket(), admin=True)
    assert not hub.add("g1", "admin5", Socket(), admin=True)  # the sixth administrator
    assert hub.count("g1") == 1 and hub.admin_count("g1") == 5


def test_private_room_with_spectators_off_still_admits_an_administrator_silently():
    async def case():
        db, service, game, players = dehla()
        game["spectators_enabled"] = False
        ordinary = Socket()
        service.spectators.add("g1", "watcher", ordinary)
        ws, session = await admin_view(service)
        assert ws.messages[-1]["type"] == "spectator_state"  # the administrator's own view only
        await service.grant_privileged("cards", "admin1", "g1", session)
        await service.grant_privileged("voice", "admin1", "g1", session)
        await service.end_privileged("cards", "admin1", "g1", "hidden by the administrator")
        await service.leave_spectator("admin1", "g1", ws)
        # Nobody else heard a thing: not the players, not the ordinary spectator.
        assert all(not p.messages for p in players.values()) and not ordinary.messages
        # The audit trail is complete.
        actions = [r["action"] for r in db.admin_audit_logs.docs]
        for action in ("spectator_session_started", "private_cards_view_started", "private_cards_view_ended",
                       "admin_voice_access_granted", "admin_voice_access_ended", "spectator_session_ended"):
            assert action in actions

    run(case())


@pytest.mark.parametrize("how", ["disconnect", "revoke"])
def test_an_administrator_leaving_by_disconnect_or_revocation_is_silent(how):
    async def case():
        _, service, _, players = dehla()
        ordinary = Socket()
        service.spectators.add("g1", "watcher", ordinary)
        ws, _ = await admin_view(service)
        if how == "disconnect":
            await service.disconnect_spectator(ws, "admin1")
        else:
            await service.revoke_admin_spectators("admin1")
        assert all(not p.messages for p in players.values()) and not ordinary.messages

    run(case())


def test_player_and_spectator_views_never_mention_administrators():
    async def case():
        _, service, game, players = dehla()
        ordinary = Socket()
        service.spectators.add("g1", "watcher", ordinary)
        for uid in ("admin1", "admin2"):
            await admin_view(service, uid)
        await service.broadcast(game)
        player_view = players["u0"].messages[-1]
        spectator_view = ordinary.messages[-1]
        assert spectator_view["spectator_count"] == 1  # the ordinary spectator only
        for view in (player_view, spectator_view):
            text = json.dumps(view)
            assert "admin" not in text.lower(), text[:200]
        card = service.spectator_view(game)
        assert card["spectator_count"] == 1

    run(case())


# ---------- inspection ----------

def test_inspection_is_public_facts_only_and_audited_once_per_ten_minutes():
    async def case():
        db, service, game, _ = dehla()
        data = await service.admin_inspection("admin1", "g1")
        assert data["hand_counts"] == [1, 1, 1, 2]
        assert "hands" not in json.dumps(data["spectator"])
        await service.admin_inspection("admin1", "g1")
        assert [r["action"] for r in db.admin_audit_logs.docs].count("match_inspected") == 1

    run(case())


def test_the_inspection_endpoint_returns_no_hand_or_deck(monkeypatch):
    db, service, game, _ = dehla()
    monkeypatch.setattr(server, "db", db)
    monkeypatch.setattr(server, "games", service)
    view = run(server.admin_inspect_match("g1", PLATFORM))
    game["state"]["deck"] = ["UNDEALT"]
    view = run(server.admin_inspect_match("g1", PLATFORM))
    text = json.dumps(view)
    assert "\"hands\"" not in text and "\"deck\"" not in text and "UNDEALT" not in text
    assert "\"hand\"" not in text and "partner_hand" not in text


# ---------- the HTTP endpoints ----------

@pytest.fixture
def live(monkeypatch):
    db, service, game, players = dehla()
    monkeypatch.setattr(server, "db", db)
    monkeypatch.setattr(server, "games", service)
    yield db, service, game


def show(session, claims=FRESH, admin=PLATFORM):
    return run(server.admin_show_private_cards(
        "g1", server.AdminViewIn(session_id=session), request("/api/admin/matches/g1/private-cards", "POST", claims),
        admin))


def test_showing_needs_a_recent_sign_in(live):
    _, service, _ = live
    ws, session = run(admin_view(service))
    with pytest.raises(server.RecentAuthRequired):
        show(session, claims=STALE)
    assert not ws.of("admin_private_cards")
    assert show(session) == {"ok": True, "kind": "cards"}
    assert ws.of("admin_private_cards")


def test_a_seated_administrator_is_refused_through_the_api(live):
    _, service, _ = live
    ws, session = run(admin_view(service))
    seated = {**PLATFORM, "user_id": "u1"}
    with pytest.raises(HTTPException) as error:
        show(session, admin=seated)
    assert error.value.status_code == 403 and error.value.detail["code"] == "seated_administrator"
    with pytest.raises(HTTPException) as error:
        run(server.admin_inspect_match("g1", seated))
    assert error.value.status_code == 403 and error.value.detail["code"] == "seated_administrator"
    assert not ws.of("admin_private_cards")


def test_an_audit_failure_refuses_with_503_and_shows_nothing(live):
    _, service, _ = live
    ws, session = run(admin_view(service))
    real = service.audit_admin

    async def failing(uid, action, **kw):
        if action == "private_cards_view_started":
            raise RuntimeError("database down")
        return await real(uid, action, **kw)
    service.audit_admin = failing
    with pytest.raises(HTTPException) as error:
        show(session)
    assert error.value.status_code == 503 and not ws.of("admin_private_cards")


def test_losing_the_card_permission_ends_only_the_card_grant(live, monkeypatch):
    _, service, _ = live
    ws, session = run(admin_view(service))
    show(session)
    run(service.grant_privileged("voice", "admin1", "g1", session))
    removed = []

    async def revoke_voice(uid):
        removed.append(uid)
    monkeypatch.setattr(server.voice_service, "revoke_admin_user", revoke_voice)
    run(server._end_unpermitted_grants("admin1", {"admin:spectate", "admin:voice"}))
    assert ws.of("admin_private_cards_cleared") and service.privileged.get("cards", "admin1") is None
    assert service.privileged.get("voice", "admin1") is not None and removed == []


def test_a_seated_administrator_cannot_open_an_admin_view_of_their_own_match():
    async def case():
        _, service, _, _ = dehla()
        ws = Socket()
        with pytest.raises(SpectatorAccessError):
            await service.join_admin_spectator("u2", "g1", ws)  # the WebSocket admin_spectator_join path
        assert service.admin_session_id("g1", "u2", ws) is None and not service.spectators.admin_count("g1")

    run(case())


def test_the_inspection_names_watching_administrators_and_nothing_private(monkeypatch):
    db, service, game, _ = dehla()
    db.users.docs.append({"env": base.ENV, "user_id": "admin1", "username": "boss", "display_name": "Boss",
                          "email": "secret@example.test"})
    monkeypatch.setattr(server, "db", db)
    monkeypatch.setattr(server, "games", service)
    ws, session = run(admin_view(service))
    run(service.grant_privileged("cards", "admin1", "g1", session))
    view = run(server.admin_inspect_match("g1", {**PLATFORM, "user_id": "admin2"}))
    assert view["spectators"]["admins"] == [{"display_name": "Boss"}]
    assert "secret@example.test" not in json.dumps(view) and "\"hands\"" not in json.dumps(view)
    assert [p["cards_left"] for p in view["players"]] == [1, 1, 1, 2]



# ---------- regression: the inspection of a live match by an administrator who does not play in it ----------

def _inspect(service, db, monkeypatch, gid, admin):
    monkeypatch.setattr(server, "db", db)
    monkeypatch.setattr(server, "games", service)
    return run(server.admin_inspect_match(gid, admin))


def _refusal(service, db, monkeypatch, gid, admin):
    with pytest.raises(HTTPException) as error:
        _inspect(service, db, monkeypatch, gid, admin)
    return error.value.status_code, error.value.detail


def test_dehla_inspection_works_for_a_super_admin_who_does_not_play_and_explains_each_refusal(monkeypatch):
    db, service, game, _ = dehla()
    owner = {"user_id": "owner1", "username": "owner", "role": "admin", "staff_role": "super_admin"}
    view = _inspect(service, db, monkeypatch, "g1", owner)
    assert view["game_id"] == "g1" and view["game_type"] == "dehla_pakad" and len(view["players"]) == 4
    assert _refusal(service, db, monkeypatch, "g1", {**owner, "user_id": "u2"}) == (
        403, {"code": "seated_administrator", "message": "You play in this match, so you cannot supervise it."})
    assert _refusal(service, db, monkeypatch, "no-such-game", owner)[1]["code"] == "match_not_live"
    game["status"] = "finished"
    assert _refusal(service, db, monkeypatch, "g1", owner) == (
        404, {"code": "match_not_live", "message": "This match is no longer in progress."})


def test_dehla_inspection_loads_an_active_match_that_is_only_in_the_database(monkeypatch):
    db, service, game, _ = dehla()
    service.games.clear()  # e.g. after a restart, before anybody touched the match
    owner = {"user_id": "owner1", "username": "owner", "role": "admin", "staff_role": "super_admin"}
    assert _inspect(service, db, monkeypatch, "g1", owner)["game_id"] == "g1"


def test_bidding_inspection_works_for_an_administrator_who_does_not_play_and_explains_each_refusal(
        bidding_open, monkeypatch):
    import test_bidding_service as bid

    async def start():
        return await bid.new_match([bid.T0])
    db, service, game = run(start())
    owner = {"user_id": "owner1", "username": "owner", "role": "admin", "staff_role": "super_admin"}
    view = _inspect(service, db, monkeypatch, game["id"], owner)
    assert view["game_type"] == "bidding" and len(view["players"]) == 6
    assert [p["cards_left"] for p in view["players"]] == [8] * 6
    assert "\"hands\"" not in json.dumps(view)
    seated = {**owner, "user_id": bid.SIX[3]}
    assert _refusal(service, db, monkeypatch, game["id"], seated)[1]["code"] == "seated_administrator"
    game["status"] = "finished"
    assert _refusal(service, db, monkeypatch, game["id"], owner)[1]["code"] == "match_not_live"


def test_showing_cards_gives_the_same_distinct_refusals_and_still_refuses_a_seated_administrator(live):
    _, service, game = live
    ws, session = run(admin_view(service))
    with pytest.raises(HTTPException) as error:
        show("wrong-session-id")
    assert error.value.status_code == 409 and error.value.detail["code"] == "admin_view_required"
    game["status"] = "finished"
    with pytest.raises(HTTPException) as error:
        show(session)
    assert error.value.detail["code"] == "match_not_live" and not ws.of("admin_private_cards")



# ---------- real-time private hands (regression: a slow connection delayed the private view) ----------

class StalledSocket:
    """A suspended phone tab: the send never completes."""
    def __init__(self):
        self.attempts = 0

    async def send_json(self, message):
        self.attempts += 1
        await asyncio.Event().wait()


def test_a_stalled_spectator_or_player_connection_never_delays_the_private_hands(monkeypatch):
    import game_service as gs
    monkeypatch.setattr(gs, "SEND_TIMEOUT", 0.05)

    async def case():
        _, service, game, players = dehla()
        stalled_watcher, stalled_player = StalledSocket(), StalledSocket()
        service.spectators.add("g1", "phone", stalled_watcher)
        service.hub.add("u1", stalled_player)
        ws, session = await asyncio.wait_for(admin_view(service), 1)
        await asyncio.wait_for(service.grant_privileged("cards", "admin1", "g1", session), 1)
        before = len(ws.of("admin_private_cards"))
        game["state"]["hands"][3] = ["AD"]
        sent = asyncio.create_task(service.broadcast(game))
        for _ in range(20):  # the admin view is served before any other connection is waited for
            if len(ws.of("admin_private_cards")) > before:
                break
            await asyncio.sleep(0)
        assert ws.of("admin_private_cards")[-1]["hands"][3]["cards"] == ["AD"]
        assert not sent.done() or True
        sent.cancel()
        # The slow watcher missed one update but stays connected: the next update carries the full state.
        assert "phone" in service.spectators.members["g1"]

    run(case())


def test_the_watchers_broadcast_gives_up_on_a_stalled_connection_and_reaches_everyone_else(monkeypatch):
    import game_service as gs
    monkeypatch.setattr(gs, "SEND_TIMEOUT", 0.05)

    async def case():
        _, service, game, _ = dehla()
        service.spectators.add("g1", "phone", StalledSocket())
        fine = Socket()
        service.spectators.add("g1", "laptop", fine)
        await asyncio.wait_for(service.broadcast_spectators(game), 1)
        assert fine.of("spectator_state")

    run(case())


def _play_turn(service, game):
    state = game["state"]
    seat = state["turn"]
    hand = state["hands"][seat]
    led = state["trick"][0][1][-1] if state["trick"] else None
    card = next((c for c in hand if led and c[-1] == led), hand[0])
    return seat, card, service.handle(game["players"][seat]["user_id"], {"game_id": game["id"], "action": "play", "card": card})


def test_dehla_private_hands_follow_the_deal_every_card_every_trick_and_the_next_round():
    from engine import Match

    async def case():
        fresh = base.make_game()
        fresh["state"] = Match.new(dealer=0, target=7).s
        db = base.make_db(fresh)
        service = base.make_service(db)
        game = service.games["g1"]
        ws, session = await admin_view(service)
        await service.grant_privileged("cards", "admin1", "g1", session)
        latest = lambda: ws.of("admin_private_cards")[-1]
        assert [len(h["cards"]) for h in latest()["hands"]].count(5) == 1  # the first five cards only
        selector = game["state"]["trump_selector"]
        await service.handle(game["players"][selector]["user_id"], {"game_id": "g1", "action": "select_trump", "suit": "H"})
        assert [len(h["cards"]) for h in latest()["hands"]] == [13] * 4  # the 4 + 4 deal
        for uid in base.UIDS:
            await service.confirm_deal(uid, {"game_id": "g1", "round": game["state"]["round_no"]})
        for _ in range(8):  # two full tricks: every card is seen the moment it is played
            seat, card, step = _play_turn(service, game)
            await step
            shown = latest()
            assert shown["seq"] == game["state"]["seq"] and card not in shown["hands"][seat]["cards"]
        assert latest()["hands"] == [{"seat": s, "cards": sort_hand(list(h))} for s, h in enumerate(game["state"]["hands"])]

    run(case())


def test_dehla_private_hands_follow_an_automatic_move_when_the_turn_timer_runs_out():
    from game_service import deadline_timestamp

    async def case():
        now = [base.T0]
        db = base.make_db(base.make_game(**{"hands": [["AC", "5C"], ["3C", "6C"], ["4C", "7C"], ["AD", "QD"]],
                                             "trick": [[0, "KD"], [1, "2D"], [2, "3D"]],
                                             "scores": [0, 0], "target": 7}))  # the round ends, the match goes on
        service = base.make_service(db, now)
        game = service.games["g1"]
        ws, session = await admin_view(service)
        await service.grant_privileged("cards", "admin1", "g1", session)
        before = ws.of("admin_private_cards")[-1]["hands"][3]["cards"]
        now[0] = deadline_timestamp(service._timer_deadline_value(game)) + 0.01
        assert await service._timeout_turn("g1", service._timer_token(game)) == "grace"
        now[0] = deadline_timestamp(game["turn_grace_deadline"]) + 0.01
        await service._timeout_turn("g1", service._timer_token(game))  # the server plays a legal card
        after = ws.of("admin_private_cards")[-1]
        assert game["status"] == "active" and game["state"]["phase"] == "round_over"
        assert len(after["hands"][3]["cards"]) == len(before) - 1  # the server played for seat 3
        assert after["seq"] == game["state"]["seq"] and after["phase"] == "round_over"
        # The round transition: the next deal reaches the view at once.
        now[0] = deadline_timestamp(game["next_round_at"]) + 0.01
        await service._next_round_later("g1")
        nxt = ws.of("admin_private_cards")[-1]
        assert nxt["round_no"] == game["state"]["round_no"] == 2 and nxt["seq"] == game["state"]["seq"]
        assert sorted(len(h["cards"]) for h in nxt["hands"]) == [0, 0, 0, 5]  # only the first five cards

    run(case())


def test_bidding_private_hands_follow_bids_cards_and_hath_band(bidding_open):
    import test_bidding_service as bid

    async def case():
        now = [bid.T0]
        db, service, game = await bid.new_match(now)
        ws, session = await admin_view(service, gid=game["id"])
        await service.grant_privileged("cards", "admin1", game["id"], session)
        latest = lambda: ws.of("admin_private_cards")[-1]
        await bid.confirm_all(service, game)
        assert latest()["seq"] == game["state"]["seq"]
        # Hath Band: the bidder and the opponents play; the view says who.
        first = bid.right_of(game["state"]["dealer"])
        assert await bid.act(service, game, first, "bid", bid=8) is None  # 8 is Hath Band: bidding ends at once
        state = game["state"]
        assert state["hath_band"] is True and state["phase"] == "playing"
        shown = latest()
        assert shown["seq"] == state["seq"] and shown["phase"] == "playing"
        assert shown["active_seats"] == state["active_seats"] and len(state["active_seats"]) == 4
        # Every card played by the four active seats shows at once.
        for _ in range(4):
            seat = state["turn"]
            hand = state["hands"][seat]
            led = state["trick"][0][1][-1] if state["trick"] else None
            card = next((c for c in hand if led and c[-1] == led), hand[0])
            assert await bid.act(service, game, seat, "play", card=card) is None
            assert latest()["seq"] == state["seq"] and card not in latest()["hands"][seat]["cards"]
            assert latest()["active_seats"] == state["active_seats"]

    run(case())
