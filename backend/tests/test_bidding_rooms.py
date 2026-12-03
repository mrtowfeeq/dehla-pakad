"""Phase 3 of Bidding: private, coin-free Bidding rooms behind an explicit local-development switch (never on
the live site, never public or at stake tables), the room rules (targets, stakes, joining by code), the game
list for clients, the spectator projection (public facts only) and the six reserved voice places."""
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_settlement as base  # noqa: E402,F401  (also imports server with test settings)
from test_stakes import env, member, room, run  # noqa: E402,F401  (env is a fixture)
import server  # noqa: E402
import game_types  # noqa: E402
from game_types import BIDDING, DEHLA_PAKAD, UnsupportedGame  # noqa: E402
from game_types.bidding.engine import Bidding  # noqa: E402
from spectator import public_game_card, spectator_projection  # noqa: E402
from voice import VoiceService  # noqa: E402

SIX = ["u0", "u1", "u2", "u3", "u4", "u5"]


def bidding_room(**extra):
    return {**room(stake=None), "game_type": BIDDING, "target": 30, "seats": list(SIX),
            "ready": {u: True for u in SIX}, "is_public": False, **extra}


@pytest.fixture
def dev_rooms(monkeypatch):
    monkeypatch.setenv("BIDDING_DEV_ROOMS", "true")
    monkeypatch.delenv("BIDDING_ENABLED", raising=False)
    monkeypatch.setattr(server, "ENV", "preview")


# ---------------- the switch ----------------
@pytest.mark.parametrize("value, env_name, allowed", [
    ("true", "preview", True), ("TRUE", "preview", True), ("", "preview", False), ("false", "preview", False),
    ("true", "live", False), ("true", None, False), ("true", "", False),
])
def test_bidding_dev_rooms_need_the_switch_and_never_run_live(monkeypatch, value, env_name, allowed):
    monkeypatch.setenv("BIDDING_DEV_ROOMS", value)
    assert game_types.dev_private_rooms(BIDDING, env_name) is allowed
    assert game_types.can_start(BIDDING, is_public=False, stake=None, env=env_name) is allowed
    assert not game_types.is_playable(BIDDING)  # the local switch never opens it to players


def test_the_switch_never_opens_public_tables_stakes_or_other_games(monkeypatch):
    monkeypatch.setenv("BIDDING_DEV_ROOMS", "true")
    assert not game_types.can_start(BIDDING, is_public=True, stake=None, env="preview")
    assert not game_types.can_start(BIDDING, is_public=False, stake="chai", env="preview")
    assert not game_types.dev_private_rooms("future_game", "preview")
    assert game_types.can_start(DEHLA_PAKAD, is_public=True, stake="chai", env="live")  # unchanged
    with pytest.raises(UnsupportedGame):
        game_types.require_startable(bidding_room(is_public=True), "preview")
    with pytest.raises(UnsupportedGame):
        game_types.require_startable(bidding_room(stake_tier="chai"), "preview")
    assert game_types.require_startable(bidding_room(), "preview").id == BIDDING


# ---------------- rooms ----------------
def test_a_private_bidding_room_has_six_seats_when_the_switch_is_on(env, dev_rooms):
    db, _ = env({"u0": 1000})
    view = run(server.create_room(server.RoomCreateIn(game_type=BIDDING, target=42, turn_duration=20), member("u0")))
    assert view["game_type"] == BIDDING and len(view["seats"]) == 6 and view["target"] == 42
    assert db.rooms.docs[0]["seats"] == ["u0", None, None, None, None, None] and not db.rooms.docs[0]["is_public"]


@pytest.mark.parametrize("target", [29, 55, 7, 99])
def test_bidding_targets_are_30_to_54(env, dev_rooms, target):
    db, _ = env({"u0": 1000}, rooms=[bidding_room(seats=["u0", None, None, None, None, None])])
    with pytest.raises(HTTPException) as refused:
        run(server.create_room(server.RoomCreateIn(game_type=BIDDING, target=target), member("u0")))
    assert refused.value.status_code == 422
    with pytest.raises(HTTPException) as refused:
        run(server.room_settings("ABC123", server.RoomSettingsIn(target=target), member("u0")))
    assert refused.value.status_code == 422 and db.rooms.docs[0]["target"] == 30


def test_dehla_pakad_targets_are_unchanged(env):
    db, _ = env({"u0": 1000})
    view = run(server.create_room(server.RoomCreateIn(target=7), member("u0")))
    assert view["target"] == 7 and view["game_type"] == DEHLA_PAKAD


def test_a_bidding_room_never_becomes_a_coin_table(env, dev_rooms):
    db, _ = env({"u0": 1000}, rooms=[bidding_room(seats=["u0", None, None, None, None, None])])
    with pytest.raises(HTTPException) as refused:
        run(server.room_settings("ABC123", server.RoomSettingsIn(stake_tier="chai"), member("u0")))
    assert refused.value.status_code == 409 and "stake_tier" not in db.rooms.docs[0]
    run(server.room_settings("ABC123", server.RoomSettingsIn(target=54, turn_duration=45), member("u0")))
    assert db.rooms.docs[0]["target"] == 54 and db.rooms.docs[0]["turn_duration"] == 45


def test_the_first_bidding_dealer_is_random_not_the_hosts_choice(env, dev_rooms):
    db, _ = env({"u0": 1000}, rooms=[bidding_room(seats=["u0", None, None, None, None, None])])
    with pytest.raises(HTTPException) as refused:
        run(server.room_settings("ABC123", server.RoomSettingsIn(dealer_seat=3), member("u0")))
    assert refused.value.status_code == 409 and db.rooms.docs[0]["dealer_seat"] == 0


def test_joining_by_code_with_the_client_game_list(env, dev_rooms, monkeypatch):
    db, _ = env({"u9": 1000}, rooms=[bidding_room(seats=["u0", None, None, None, None, None], ready={})])
    with pytest.raises(HTTPException) as refused:  # a client that only knows Dehla Pakad
        run(server.join_room("ABC123", server.RoomJoinIn(game_types=[DEHLA_PAKAD]), member("u9")))
    assert refused.value.status_code == 409 and "another game" in refused.value.detail
    taken = {**db.rooms.docs[0], "seats": ["u0", "u9", None, None, None, None]}
    seat = AsyncMock(return_value=taken)  # the in-memory database cannot match a null array element
    monkeypatch.setattr(db.rooms, "find_one_and_update", seat)
    view = run(server.join_room("ABC123", server.RoomJoinIn(game_types=[DEHLA_PAKAD, BIDDING]), member("u9")))
    assert seat.await_count == 1, view


def test_without_the_switch_bidding_rooms_stay_closed(env, monkeypatch):
    monkeypatch.delenv("BIDDING_DEV_ROOMS", raising=False)
    db, create = env({u: 1000 for u in SIX}, rooms=[bidding_room()])
    with pytest.raises(HTTPException) as refused:
        run(server.create_room(server.RoomCreateIn(game_type=BIDDING, target=30), member("u9")))
    assert refused.value.status_code == 409
    with pytest.raises(HTTPException):
        run(server.start_game("ABC123", member("u0")))
    assert create.await_count == 0


def test_the_live_site_never_starts_a_bidding_room_even_with_the_switch(env, monkeypatch):
    monkeypatch.setenv("BIDDING_DEV_ROOMS", "true")
    monkeypatch.setattr(server, "ENV", "live")
    db, create = env({u: 1000 for u in SIX}, rooms=[bidding_room()])
    with pytest.raises(HTTPException) as refused:
        run(server.start_game("ABC123", member("u0")))
    assert refused.value.status_code == 409 and create.await_count == 0


def test_a_full_ready_bidding_room_starts_with_the_switch(env, dev_rooms):
    db, create = env({u: 1000 for u in SIX}, rooms=[bidding_room()])
    run(server.start_game("ABC123", member("u0")))
    assert create.await_count == 1
    created_room = create.await_args.args[0]
    assert created_room["game_type"] == BIDDING and len(created_room["seats"]) == 6


def test_bidding_matchmaking_stays_closed_with_the_switch(env, dev_rooms):
    env({"u0": 1000})
    with pytest.raises(HTTPException) as refused:
        run(server.mm_join(server.MatchmakingJoinIn(game_type=BIDDING), member("u0")))
    assert refused.value.status_code == 409


def test_the_game_list_tells_clients_what_they_may_host(env, monkeypatch):
    env({"u0": 1000})
    monkeypatch.delenv("BIDDING_DEV_ROOMS", raising=False)
    games = {g["game_type"]: g for g in run(server.list_games(member("u0")))}
    assert games[DEHLA_PAKAD]["private_rooms"] and games[DEHLA_PAKAD]["matchmaking"] and games[DEHLA_PAKAD]["stakes"]
    assert not games[BIDDING]["private_rooms"] and not games[BIDDING]["matchmaking"] and games[BIDDING]["seats"] == 6
    monkeypatch.setenv("BIDDING_DEV_ROOMS", "true")
    monkeypatch.setattr(server, "ENV", "preview")
    bidding = {g["game_type"]: g for g in run(server.list_games(member("u0")))}[BIDDING]
    assert bidding["private_rooms"] and bidding["local_development"] and not bidding["matchmaking"] and not bidding["stakes"]


# ---------------- spectators ----------------
def _bidding_game():
    state = Bidding.new(target=30, dealer=4).s
    m = Bidding(state)
    m.bid(5, 6)
    for seat in (0, 1, 2, 3):
        m.skip(seat)
    m.skip(4)  # the dealer passes: seat 5 has the contract of 6
    players = [{"user_id": f"u{i}", "seat": i, "team": i % 2, "username": f"p{i}", "is_bot": False} for i in range(6)]
    return {"id": "G1", "game_type": BIDDING, "status": "active", "is_public": False, "players": players,
            "state": state, "turn_duration": 30, "turn_phase": "normal"}


def test_a_bidding_spectator_sees_public_facts_and_never_a_hand():
    game = _bidding_game()
    view = spectator_projection(game, 1, "2026-12-02T00:00:00+00:00")
    st = view["state"]
    assert view["game_type"] == BIDDING and st["game_type"] == BIDDING
    assert [p["seat"] for p in view["players"]] == list(range(6))  # seats 4 and 5 are not dropped
    assert st["hand_counts"] == [8] * 6 and st["contract"] == 6 and st["bidder"] == 5
    assert st["bids"][0] == {"seat": 5, "bid": 6} and st["bids"][-1] == {"seat": 4, "bid": None}
    assert st["phase"] == "playing" and st["turn"] == 0 and st["trump"] is None
    text = repr(view)
    for hand in game["state"]["hands"]:
        assert all(card not in text for card in hand)  # nothing is played yet: no card may appear at all
    assert "hands" not in st and "legal" not in st and "deck" not in text


def test_a_bidding_spectator_sees_played_cards_and_round_results():
    game = _bidding_game()
    m = Bidding(game["state"])
    card = m.view(0)["legal"][0]
    m.play(0, card)
    st = spectator_projection(game, 0, "now")["state"]
    assert st["trick"] == [[0, card]] and st["hand_counts"][0] == 7
    remaining = [c for hand in game["state"]["hands"] for c in hand]
    assert all(c not in repr(st) for c in remaining)


def test_the_public_card_of_a_bidding_match_names_the_bidder_on_turn():
    game = _bidding_game()
    game["state"] = Bidding.new(target=30, dealer=0).s
    card = public_game_card(game)
    assert card["game_type"] == BIDDING and card["phase"] == "bidding" and card["turn"] == 1
    assert len(card["players"]) == 6


def test_dehla_pakad_spectator_projection_is_unchanged():
    view = spectator_projection({"id": "D1", "status": "active", "players": [], "state": {
        "phase": "playing", "trick": [], "tens": [[], []], "scores": [1, 2], "tricks_won": [0, 0], "rounds": []}}, 0, "now")
    assert view["game_type"] == DEHLA_PAKAD and "tens_count" in view["state"] and "hand_counts" not in view["state"]


# ---------------- voice ----------------
def _voice(limit, admin_places=2):
    return VoiceService(None, None, env="preview", load_user=None, has_spectate_permission=lambda role: False,
                        participant_limit=limit, admin_places=admin_places)


@pytest.mark.parametrize("limit, spectators, free", [(6, 0, False), (8, 0, False), (8, 1, False)])
def test_bidding_keeps_six_voice_places_for_its_players(limit, spectators, free):
    # 8 = six players + two administrators: no spectator place, whoever is in voice.
    voice = _voice(limit)
    members = {f"s{i}": {"role": "spectator"} for i in range(spectators)}
    members.update({f"p{i}": {"role": "player"} for i in range(3)})
    room = {"game_type": BIDDING, "seats": SIX}
    problem = voice._place_problem(room, {"members": members}, {"role": "spectator"})
    assert (problem is None) is free
    assert voice._place_problem(room, {"members": members}, {"role": "player"}) is None


def test_bidding_with_no_administrator_places_shares_two_with_spectators():
    voice = _voice(8, admin_places=0)
    room = {"game_type": BIDDING, "seats": SIX}
    assert voice._place_problem(room, {"members": {"s0": {"role": "spectator"}}}, {"role": "spectator"}) is None
    two = {"members": {f"s{i}": {"role": "spectator"} for i in range(2)}}
    assert voice._place_problem(room, two, {"role": "spectator"}) == "This voice channel is full"


def test_dehla_pakad_voice_places_are_four_players_two_spectators_two_administrators():
    voice = _voice(8)
    assert voice.capacity_for({"seats": ["a", "b", "c", "d"]})["spectator_places"] == 2
    room = {"game_type": DEHLA_PAKAD, "seats": ["a", "b", "c", "d"]}
    one = {"members": {"s0": {"role": "spectator"}}}
    assert voice._place_problem(room, one, {"role": "spectator"}) is None
    two = {"members": {f"s{i}": {"role": "spectator"} for i in range(2)}}
    assert voice._place_problem(room, two, {"role": "spectator"}) == "This voice channel is full"


@pytest.mark.parametrize("game_type, seats, players, spectators", [
    (DEHLA_PAKAD, ["a", "b", "c", "d"], 4, 4), (BIDDING, SIX, 6, 2)])
def test_v120_voice_division_is_eight_regular_places_plus_two_reserved_administrator_places(
        game_type, seats, players, spectators):
    # v1.2.0 production: VOICE_MAX_PARTICIPANTS=10, VOICE_ADMIN_PLACES=2.
    voice = _voice(10)
    room = {"game_type": game_type, "seats": seats}
    cap = voice.capacity_for(room)
    assert (cap["total"], cap["player_places"], cap["spectator_places"], cap["admin_places"]) == (
        10, players, spectators, 2)
    # With every regular place taken and no administrator present, the two administrator places stay
    # reserved: another spectator is refused, an administrator is not.
    full = {"members": {**{f"p{i}": {"role": "player"} for i in range(players)},
                        **{f"s{i}": {"role": "spectator"} for i in range(spectators)}}}
    assert voice._place_problem(room, full, {"role": "spectator"}) == "This voice channel is full"
    assert voice._place_problem(room, full, {"role": "spectator", "admin_spectator": True}) is None
