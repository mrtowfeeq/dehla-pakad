"""Multi-game foundation: the game registry, Dehla Pakad as the default for every existing record and client,
Bidding registered but not playable, separate rooms and queues, and a release that never runs, shows or
settles a game it does not implement (rollback safety)."""
import copy
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_settlement as base  # noqa: E402  (also imports server with test settings)
from test_stakes import env, member, room, run  # noqa: E402,F401  (env is a fixture)
import server  # noqa: E402
import game_types  # noqa: E402
from admin_ops import admin_lobby_projection  # noqa: E402
from fake_mongo import Database, matches  # noqa: E402
from game_types import BIDDING, DEHLA_PAKAD, UnsupportedGame, definition, game_type_of, of_game  # noqa: E402
from medals import match_is_eligible  # noqa: E402
from progression import history_metrics  # noqa: E402

SIX = ["u0", "u1", "u2", "u3", "u4", "u5"]
# A game added by a newer release: this release has no rules for it (Bidding now has an engine).
FUTURE = "future_game"


def bidding_room(**extra):
    return {**room(stake=None), "game_type": BIDDING, "seats": list(SIX), "ready": {u: True for u in SIX}, **extra}


# ---------------- registry ----------------
def test_existing_records_and_requests_without_a_game_type_are_dehla_pakad():
    assert game_type_of({}) == game_type_of(None) == game_type_of({"game_type": None}) == DEHLA_PAKAD
    assert game_type_of({"game_type": BIDDING}) == BIDDING
    selector = of_game(DEHLA_PAKAD)
    assert matches({"id": 1}, selector) and matches({"game_type": DEHLA_PAKAD}, selector)
    assert not matches({"game_type": BIDDING}, selector) and not matches({"game_type": "future"}, selector)
    assert matches({"game_type": BIDDING}, of_game(BIDDING)) and not matches({"id": 1}, of_game(BIDDING))


@pytest.mark.parametrize("switch, playable, listed", [
    (None, False, False), ("", False, False), ("false", False, False), ("yes", False, False),
    ("true", True, True), (" TRUE ", True, True), ("paused", False, True), ("Paused", False, True),
])
def test_bidding_is_registered_for_six_and_only_the_production_switch_opens_it(monkeypatch, switch, playable, listed):
    """BIDDING_ENABLED: off unless "true" (open) or "paused" (listed, but no new matches)."""
    if switch is None:
        monkeypatch.delenv("BIDDING_ENABLED", raising=False)
    else:
        monkeypatch.setenv("BIDDING_ENABLED", switch)
    for name in ("BIDDING_DEV_ROOMS", "BIDDING_DEV_COMPETITIVE"):
        monkeypatch.delenv(name, raising=False)
    bidding = definition(BIDDING)
    assert (bidding.seats, bidding.winners, bidding.public_target) == (6, 3, 30)
    assert bidding.playable is playable and game_types.is_playable(BIDDING) is playable and bidding.listed is listed
    for env in ("live", "preview"):
        assert game_types.matchmaking_open(BIDDING, env) is playable
        for is_public, stake in ((False, None), (True, None), (False, "chai")):
            assert game_types.can_start(BIDDING, is_public=is_public, stake=stake, env=env) is playable
    assert game_types.is_playable(DEHLA_PAKAD) and not game_types.is_playable("future")
    if not playable:
        with pytest.raises(UnsupportedGame):
            game_types.require_playable(BIDDING)


# ---------------- rooms ----------------
def test_a_new_room_is_dehla_pakad_with_four_seats_unless_another_game_is_asked_for(env):
    db, _ = env({"u0": 1000})
    view = run(server.create_room(server.RoomCreateIn(), member("u0")))
    assert view["game_type"] == DEHLA_PAKAD and len(view["seats"]) == 4
    stored = db.rooms.docs[0]
    assert stored["game_type"] == DEHLA_PAKAD and stored["seats"] == ["u0", None, None, None]


@pytest.mark.parametrize("switch", ["", "false", "paused"])
def test_a_bidding_room_cannot_be_created_while_bidding_is_off_or_paused(env, monkeypatch, switch):
    monkeypatch.setenv("BIDDING_ENABLED", switch)
    db, _ = env({"u0": 1000})
    with pytest.raises(HTTPException) as refused:
        run(server.create_room(server.RoomCreateIn(game_type=BIDDING), member("u0")))
    assert refused.value.status_code == 409 and "Bidding" in refused.value.detail and db.rooms.docs == []


def test_a_room_of_another_game_is_never_joined_by_a_client_that_does_not_name_it(env):
    db, _ = env({"u9": 1000}, rooms=[bidding_room(seats=["u0", None, None, None, None, None], is_public=False)])
    for body in (None, server.RoomJoinIn(), server.RoomJoinIn(game_type=DEHLA_PAKAD)):
        with pytest.raises(HTTPException) as refused:
            run(server.join_room("ABC123", body, member("u9")))
        assert refused.value.status_code == 409 and "another game" in refused.value.detail
    with pytest.raises(HTTPException) as refused:  # named, but not playable in this release
        run(server.join_room("ABC123", server.RoomJoinIn(game_type=BIDDING), member("u9")))
    assert refused.value.status_code == 409 and db.rooms.docs[0]["seats"].count(None) == 5


def test_existing_dehla_pakad_rooms_and_clients_join_as_before(env, monkeypatch):
    db, _ = env({"u0": 1000, "u9": 1000}, rooms=[room(stake=None, seats=["u0", None, None, None], ready={})])
    taken = {**db.rooms.docs[0], "seats": ["u0", "u9", None, None]}
    # The in-memory database cannot match a null array element ("seats": None) the way MongoDB does, so the
    # seat update itself is stood in for: what matters here is that no game check refuses the join.
    seat = AsyncMock(return_value=taken)
    monkeypatch.setattr(db.rooms, "find_one_and_update", seat)
    run(server.join_room("ABC123", None, member("u9")))
    query, update = seat.await_args.args
    assert query["seats"] is None and update == {"$set": {"seats.$": "u9"}}
    assert "game_type" not in db.rooms.docs[0]  # an existing room is not rewritten


def test_seats_and_dealer_must_fit_the_room(env):
    db, _ = env({u: 1000 for u in base.UIDS}, rooms=[room(stake=None)])
    with pytest.raises(HTTPException) as refused:
        run(server.arrange_seats("ABC123", server.SeatsIn(seats=[*base.UIDS, None]), member("u0")))
    assert refused.value.status_code == 400
    with pytest.raises(HTTPException) as refused:
        run(server.room_settings("ABC123", server.RoomSettingsIn(dealer_seat=4), member("u0")))
    assert refused.value.status_code == 422 and db.rooms.docs[0]["dealer_seat"] == 0
    run(server.room_settings("ABC123", server.RoomSettingsIn(dealer_seat=3), member("u0")))
    assert db.rooms.docs[0]["dealer_seat"] == 3


def test_a_room_of_a_game_that_cannot_be_played_is_never_started(env):
    db, create = env({u: 1000 for u in SIX}, rooms=[bidding_room()])
    with pytest.raises(HTTPException) as refused:
        run(server.start_game("ABC123", member("u0")))
    assert refused.value.status_code == 409
    with pytest.raises(HTTPException):  # a start that had already claimed the room gives it back
        run(server._start(bidding_room()))
    assert db.rooms.docs[0]["status"] == "lobby" and create.await_count == 0 and db.games.docs == []


# ---------------- matchmaking ----------------
def test_each_game_has_its_own_queues_and_a_player_is_in_one_queue_of_any_game(env, monkeypatch):
    env({u: 1000 for u in SIX})
    monkeypatch.setitem(server.mm_game_queues, (BIDDING, "free"), ["b1", "b2"])
    monkeypatch.setitem(server.mm_game_queues, (BIDDING, "chai"), ["b3"])
    server.mm_queue.extend(["d1"])
    server.mm_stake_queues["chai"].extend(["d2"])
    assert server._queued_key("b1") == (BIDDING, "free") and server._queued_key("b3") == (BIDDING, "chai")
    assert server._queued_key("d1") == (DEHLA_PAKAD, "free") and server._queued_key("d2") == (DEHLA_PAKAD, "chai")
    assert server._queued_players() == 5 and server._queue_for("free") is server.mm_queue
    assert server._queue_for("chai", BIDDING) is server.mm_game_queues[(BIDDING, "chai")]
    server._remove_from_queues("b1")
    assert server.mm_game_queues[(BIDDING, "free")] == ["b2"] and server._queued_key("b1") is None
    assert {(g, t) for g, t, _ in server._all_queues()} >= {(DEHLA_PAKAD, "free"), (BIDDING, "maharaja")}


def test_bidding_cannot_be_queued_for_and_never_forms_a_table_in_this_release(env, monkeypatch):
    db, _ = env({u: 1000 for u in SIX})
    with pytest.raises(HTTPException) as refused:
        run(server.mm_join(server.MatchmakingJoinIn(game_type=BIDDING), member("u0")))
    assert refused.value.status_code == 409 and server._queued_key("u0") is None
    monkeypatch.setitem(server.mm_game_queues, (BIDDING, "free"), list(SIX))
    assert run(server._try_match(tier="free", game_type=BIDDING)) is None and db.rooms.docs == []
    run(server._rematch_queues())
    assert db.rooms.docs == [] and len(server.mm_game_queues[(BIDDING, "free")]) == 6


def test_dehla_pakad_matchmaking_still_forms_tables_of_four(env):
    db, _ = env({u: 1000 for u in base.UIDS})
    server.mm_queue.extend(["u1", "u2", "u3"])
    assert run(server.mm_join(None, member("u0")))["room_code"]
    formed = db.rooms.docs[0]
    assert formed["game_type"] == DEHLA_PAKAD and sorted(formed["seats"]) == sorted(base.UIDS)
    assert formed["target"] == 7 and formed["dealer_seat"] in range(4) and server.mm_queue == []


# ---------------- admin and spectators ----------------
def test_the_admin_lobby_view_uses_the_game_seats():
    four = admin_lobby_projection(room(stake=None), None, {}, {}, 0)
    six = admin_lobby_projection(bidding_room(), None, {}, {}, 0)
    assert (four["game_type"], four["seat_limit"], four["occupied_seats"]) == (DEHLA_PAKAD, 4, 4)
    assert (six["game_type"], six["seat_limit"], six["occupied_seats"]) == (BIDDING, 6, 6)


def test_the_public_spectator_list_shows_only_games_this_release_can_show(env):
    db, _ = env({"viewer": 1000})
    shown = copy.deepcopy(base.make_game(table=None))
    shown.update(id="g-dehla", is_public=True)
    hidden = {**copy.deepcopy(shown), "id": "g-future", "game_type": FUTURE}
    db.games.docs.extend([shown, hidden])
    cards = run(server.spectator_games(member("viewer")))
    assert [card["game_id"] for card in cards] == ["g-dehla"]


# ---------------- matches this release cannot run ----------------
def other_game(status="active", **extra):
    game = copy.deepcopy(base.make_game(table=None))
    game.update(id="g-other", room_code="OTHER1", game_type=FUTURE, status=status, **extra)
    return game


def test_a_new_dehla_pakad_match_is_labelled_and_a_bidding_one_is_never_created():
    async def case():
        db = base.make_db()
        service = base.make_service(db, live=False)
        lobby = {"code": "ROOM01", "seats": list(base.UIDS), "dealer_seat": 0, "target": 5}
        game = await service.create(lobby)
        assert game["game_type"] == DEHLA_PAKAD and db.games.docs[0]["game_type"] == DEHLA_PAKAD
        with pytest.raises(UnsupportedGame):
            await service.create({**lobby, "code": "ROOM02", "game_type": BIDDING, "seats": list(SIX)})
        assert len(db.games.docs) == 1
        for task in service.turn_timers.values():
            task.cancel()

    run(case())


def test_an_active_match_of_another_game_is_never_loaded_or_shown_and_stays_untouched():
    async def case():
        db = base.make_db(other_game())
        before = copy.deepcopy(db.games.docs)
        service = base.make_service(db, live=False)
        await service.load_active()
        assert service.games == {} and service.active_game_for("u0") is None
        assert await service.get("g-other") is None
        assert db.games.docs == before

    run(case())


def test_a_settlement_of_another_game_is_left_for_the_release_that_runs_it():
    async def case():
        db = base.make_db(base.make_game())
        other = other_game(status="finished")
        other["settlement"] = {**base.build_settlement(other, "winner", base.T0), "game_type": FUTURE}
        db.games.docs.append(other)
        await base.finish(db)
        service = base.make_service(db, live=False)
        for _ in range(3):
            await service.settlements.recover_due()
            assert await service.settlements.process("g-other", force=True) is None
        plan = next(g for g in db.games.docs if g["id"] == "g-other")["settlement"]
        assert (plan["status"], plan["attempts"], plan["lease_owner"]) == ("pending", 0, None)
        assert base.settlement_of(db)["status"] == "complete" and base.settlement_of(db)["game_type"] == DEHLA_PAKAD
        assert [row["game_type"] for row in db.matches.docs] == [DEHLA_PAKAD]

    run(case())


def test_an_older_finished_match_of_another_game_is_never_adopted_as_dehla_pakad():
    async def case():
        db = base.make_db(other_game(status="finished", finished_at="2026-11-26T10:20:00+00:00"))
        db.games.docs[0]["state"].update(phase="match_over", winner_team=1)
        before = copy.deepcopy(db.games.docs)
        service = base.make_service(db, live=False)
        await service.settle_older_matches()
        assert not await service.settlements.adopt_legacy(db.games.docs[0], {})
        assert db.games.docs == before and db.matches.docs == []

    run(case())


def test_dehla_pakad_totals_and_medals_ignore_other_games():
    def row(gid, winner, minute, **extra):
        return {"env": base.ENV, "game_id": gid, "player_ids": ["u0", "u1"], "winner_team": winner,
                "finished_at": f"2026-11-26T10:{minute:02d}:00+00:00", "tricks_won": [7, 6], "duration_seconds": 60,
                "players": [{"user_id": "u0", "team": 0}, {"user_id": "u1", "team": 1}], **extra}

    async def metrics(rows):
        return await history_metrics(Database({"matches": rows}), "u0", env=base.ENV)

    dehla = [row("old", 0, 1), row("labelled", 0, 2, game_type=DEHLA_PAKAD)]
    other = [row("b1", 1, 3, game_type=BIDDING), row("b2", 1, 4, game_type="future")]
    assert run(metrics(dehla + other)) == run(metrics(dehla))
    assert run(metrics(dehla))["current_win_streak"] == 2
    game = base.make_game()
    assert match_is_eligible(game) and not match_is_eligible({**game, "game_type": BIDDING})


# ---------------- safeguard: players of an unfinished match of another game stay busy ----------------
def test_players_of_an_unfinished_match_this_release_cannot_run_are_still_busy():
    async def case():
        db = base.make_db(other_game())
        db.games.docs.append({**other_game(status="finished"), "id": "g-done", "players": [{"user_id": "u9"}]})
        service = base.make_service(db, live=False)
        await service.load_active()
        assert service.active_game_for("u0") is None  # not loaded...
        assert await service.unsupported_game_for("u0") == "g-other" and await service.is_busy("u0")  # ...but busy
        assert await service.unsupported_game_for("u9") is None and not await service.is_busy("u9")  # finished
        assert await service.unsupported_game_for("stranger") is None

    run(case())


def test_a_dehla_pakad_match_is_not_mistaken_for_an_unsupported_one():
    async def case():
        db = base.make_db(base.make_game())
        db.games.docs.append({**copy.deepcopy(db.games.docs[0]), "id": "g2", "game_type": DEHLA_PAKAD})
        assert await base.make_service(db, live=False).unsupported_game_for("u0") is None

    run(case())


def test_a_busy_player_cannot_create_join_queue_for_or_start_a_match(env, monkeypatch):
    db, create = env({u: 1000 for u in base.UIDS + ["u9"]}, rooms=[room(stake=None)])
    db.games.docs.append({**other_game(), "players": [{"user_id": "u9", "seat": 0, "team": 0}]})
    monkeypatch.setattr(server.games, "unsupported_game_for", server.GameService.unsupported_game_for.__get__(server.games))
    for attempt in (lambda: server.create_room(server.RoomCreateIn(), member("u9")),
                    lambda: server.join_room("ABC123", None, member("u9")),
                    lambda: server.mm_join(None, member("u9"))):
        with pytest.raises(HTTPException) as refused:
            run(attempt())
        assert refused.value.status_code == 409 and "active game" in refused.value.detail
    assert server._queued_key("u9") is None and len(db.rooms.docs) == 1
    # Someone already seated (e.g. before a rollback) blocks the start, and the room is given back.
    seated = room(stake=None, seats=["u0", "u1", "u2", "u9"], ready={u: True for u in ["u0", "u1", "u2", "u9"]})
    db.rooms.docs[0] = seated
    with pytest.raises(HTTPException) as refused:
        run(server._start(copy.deepcopy(seated)))
    assert refused.value.status_code == 409 and db.rooms.docs[0]["status"] == "lobby" and create.await_count == 0


# ---------------- safeguard: game statistics are separate, balances are shared ----------------
def test_each_game_keeps_its_own_statistics_streaks_and_achievements():
    dehla, bidding = definition(DEHLA_PAKAD), definition(BIDDING)
    # Dehla Pakad keeps the fields every existing player already has.
    assert (dehla.stats_field, dehla.streaks_field, dehla.achievements_field) == (
        "stats", "progression", "achievement_unlocks")
    own = {game: {g.stats_field, g.streaks_field, g.achievements_field} for game, g in game_types.GAMES.items()}
    assert own[BIDDING] == {"game_stats.bidding.stats", "game_stats.bidding.progression",
                            "game_stats.bidding.achievement_unlocks"}
    assert not own[DEHLA_PAKAD] & own[BIDDING]
    assert not any(field.startswith(("stats", "game_stats", "achievement_unlocks"))
                   for field in game_types.SHARED_PROFILE_FIELDS)


def test_a_dehla_pakad_result_changes_shared_balances_and_only_its_own_statistics():
    before = {u["user_id"]: copy.deepcopy(u) for u in base.make_db(base.make_game()).users.docs}
    after = {u["user_id"]: u for u in base.FINAL_DB.users.docs}
    for uid, user in after.items():
        assert "game_stats" not in user  # nothing is written for another game
        assert user["stats"]["games_played"] == before[uid]["stats"]["games_played"] + 1  # Dehla Pakad's own
    # One shared balance of each: coins (stake), medals (with the league) and XP.
    assert {uid: u["coins"] for uid, u in after.items()} == {"u0": 900, "u1": 1080, "u2": 900, "u3": 1080}
    assert all(u["medals"] != before[uid]["medals"] and "league" in u for uid, u in after.items())
    assert all(u["progression"]["xp"] > 0 for u in after.values())


def test_a_failed_busy_check_leaves_the_room_in_the_lobby_and_charges_nobody(env, monkeypatch):
    db, create = env({u: 1000 for u in base.UIDS}, rooms=[room()])
    monkeypatch.setattr(server.games, "unsupported_game_for", AsyncMock(side_effect=ConnectionError))
    with pytest.raises(ConnectionError):
        run(server._start(room()))
    assert db.rooms.docs[0]["status"] == "lobby" and "stake_hold" not in db.rooms.docs[0]
    assert {d["user_id"]: d["coins"] for d in db.users.docs} == {u: 1000 for u in base.UIDS}
    assert create.await_count == 0
