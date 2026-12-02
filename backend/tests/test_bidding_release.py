"""Bidding's production switch (BIDDING_ENABLED) and its rollback guard: off by default, "true" opens rooms,
matchmaking and coin tables on the live site, "paused" stops new matches only, and in every state a Bidding
match that already exists is still played and settled (docs/multi-game.md, Production switch)."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_bidding_rewards as rewards  # noqa: E402  (imports the app with test settings)
import server  # noqa: E402
from fake_mongo import Database  # noqa: E402
from game_types import BIDDING, DEHLA_PAKAD  # noqa: E402
from test_stakes import env, member, run  # noqa: E402,F401  (env is a fixture)

BACKEND = Path(__file__).resolve().parents[1]
SIX = ["u0", "u1", "u2", "u3", "u4", "u5"]


@pytest.fixture
def live(monkeypatch):
    """The live site: the local development switches are set too, and must change nothing."""
    monkeypatch.setattr(server, "ENV", "live")
    monkeypatch.setenv("BIDDING_DEV_ROOMS", "true")
    monkeypatch.setenv("BIDDING_DEV_COMPETITIVE", "true")

    def switch(value):
        if value is None:
            monkeypatch.delenv("BIDDING_ENABLED", raising=False)
        else:
            monkeypatch.setenv("BIDDING_ENABLED", value)
    return switch


def bidding_listing():
    return next(g for g in run(server.list_games(member("u0"))) if g["game_type"] == BIDDING)


@pytest.mark.parametrize("value, shown", [
    (None, {"private_rooms": False, "matchmaking": False, "stakes": False, "listed": False, "paused": False}),
    ("false", {"private_rooms": False, "matchmaking": False, "stakes": False, "listed": False, "paused": False}),
    ("true", {"private_rooms": True, "matchmaking": True, "stakes": True, "listed": True, "paused": False}),
    ("paused", {"private_rooms": False, "matchmaking": False, "stakes": False, "listed": True, "paused": True}),
])
def test_the_live_site_offers_bidding_only_as_the_production_switch_says(env, live, value, shown):
    env({"u0": 1000})
    live(value)
    listing = bidding_listing()
    assert {k: listing[k] for k in shown} == shown and listing["local_development"] is False
    dehla = next(g for g in run(server.list_games(member("u0"))) if g["game_type"] == DEHLA_PAKAD)
    assert dehla["private_rooms"] and dehla["matchmaking"] and dehla["stakes"] and dehla["listed"]


def test_when_open_six_players_can_host_queue_and_choose_coin_tables_on_the_live_site(env, live):
    queued = [f"q{i}" for i in range(6)]
    db, _ = env({u: 50000 for u in SIX + queued})
    live("true")
    created = run(server.create_room(server.RoomCreateIn(game_type=BIDDING, target=30), member("u0")))
    assert created["game_type"] == BIDDING and len(created["seats"]) == 6
    run(server.room_settings(created["code"], server.RoomSettingsIn(stake_tier="chai"), member("u0")))
    assert db.rooms.docs[0]["stake_tier"] == "chai"
    for uid in queued[:5]:
        assert run(server.mm_join(server.MatchmakingJoinIn(game_type=BIDDING), member(uid)))["queued"]
    formed = run(server.mm_join(server.MatchmakingJoinIn(game_type=BIDDING), member("q5")))
    room = next(r for r in db.rooms.docs if r["code"] == formed["room_code"])
    assert room["game_type"] == BIDDING and sorted(room["seats"]) == sorted(queued) and room["is_public"]


@pytest.mark.parametrize("value", [None, "paused"])
def test_when_off_or_paused_no_new_bidding_room_queue_or_coin_table_is_allowed(env, live, value):
    db, _ = env({u: 50000 for u in SIX})
    live(value)
    for attempt in (lambda: server.create_room(server.RoomCreateIn(game_type=BIDDING), member("u0")),
                    lambda: server.mm_join(server.MatchmakingJoinIn(game_type=BIDDING), member("u0")),
                    lambda: server.mm_join(server.MatchmakingJoinIn(game_type=BIDDING, tier="chai"), member("u0"))):
        with pytest.raises(server.HTTPException) as refused:
            run(attempt())
        assert refused.value.status_code == 409
    assert db.rooms.docs == [] and server._queued_key("u0") is None


def test_a_queue_formed_before_a_drain_is_matched_after_it_when_bidding_is_open(env, live, monkeypatch):
    db, _ = env({u: 1000 for u in SIX})
    live("true")
    monkeypatch.setitem(server.mm_game_queues, (BIDDING, "free"), list(SIX))
    run(server._rematch_queues())
    assert [r["game_type"] for r in db.rooms.docs] == [BIDDING] and server.mm_game_queues[(BIDDING, "free")] == []


@pytest.mark.parametrize("value", [None, "false", "paused"])
@pytest.mark.parametrize("flow", ["final_card", "exit"])
def test_switching_bidding_off_or_pausing_it_never_stops_an_existing_match_from_finishing_and_settling(
        monkeypatch, value, flow):
    """The deciding card, or an exit, of a coin-table match after the switch was turned off: it is played and
    settled in full (coins, XP, medals, statistics, history), exactly as when Bidding is open."""
    outcomes = {}
    for setting in (value, "true"):
        if setting is None:
            monkeypatch.delenv("BIDDING_ENABLED", raising=False)
        else:
            monkeypatch.setenv("BIDDING_ENABLED", setting)
        for name in ("BIDDING_DEV_ROOMS", "BIDDING_DEV_COMPETITIVE"):
            monkeypatch.delenv(name, raising=False)
        db = rewards.make_db(rewards.make_game(table="city"), tier="city")
        run(rewards.finish(db) if flow == "final_card" else rewards.exit_by("p0")(db))
        game = db.games.docs[0]
        assert game["status"] == "finished" and game["settlement"]["status"] == "complete"
        assert len(db.matches.docs) == 1
        outcomes[setting] = rewards.facts(db)
    assert outcomes[value] == outcomes["true"]


def test_an_active_bidding_match_is_still_loaded_on_restart_when_bidding_is_off(monkeypatch):
    monkeypatch.delenv("BIDDING_ENABLED", raising=False)
    db = rewards.make_db(rewards.make_game(table="chai"))
    service = rewards.base.make_service(db, [rewards.T0])
    run(service.load_active())
    assert "g1" in service.games and service.view_for(service.games["g1"], "p0")["state"]["phase"] == "playing"


def test_the_rollback_guard_file_exists_and_names_its_systemd_line():
    guard = BACKEND / "release_guards" / "bidding_settlement.txt"
    text = guard.read_text(encoding="utf-8")
    assert "AssertPathExists=/opt/dehla-pakad/current/backend/release_guards/bidding_settlement.txt" in text
