"""Persistent match pause and resume (v1.2.0 Phase 2B, match_pause.py).

A paused match is frozen: no player action, timer, bot or next round moves it, its remaining time is captured
once and restored exactly after a server-controlled countdown, before and after a restart. Individual
("admin") and maintenance holds are independent. Neither game's rules change."""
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
import maintenance  # noqa: E402
import match_pause  # noqa: E402
import server  # noqa: E402
from admin_ops import STAFF_ROLE_PERMISSIONS  # noqa: E402
from engine import Match  # noqa: E402
from fake_mongo import Database  # noqa: E402
from game_service import TURN_GRACE_SECONDS, MatchPaused, deadline_timestamp  # noqa: E402
from game_types import BIDDING  # noqa: E402

FRESH, STALE = {"fva": [2, -1]}, {"fva": [45, -1]}
PLATFORM = {"user_id": "admin1", "username": "boss", "role": "admin", "staff_role": "platform_admin"}
ADMIN_HOLD = {"reason": "Investigating a reported problem", "by": {"user_id": "admin1", "username": "boss"}}
MAINT_HOLD = {"reason": "Server upgrade", "maintenance_rev": 1}
TIMING = ("turn_deadline", "turn_grace_deadline", "deal_deadline", "next_round_at")


def run(coro):
    return asyncio.run(coro)


def stored(db, gid="g1"):
    return next(d for d in db.games.docs if d["id"] == gid)


def remaining(game, now):
    """Seconds left on every clock of the match (None where there is none)."""
    return {f: (None if deadline_timestamp(game.get(f)) is None else round(deadline_timestamp(game[f]) - now[0], 3))
            for f in TIMING}


def dehla(now, **state):
    db = base.make_db(base.make_game(**state))
    service = base.make_service(db, now)
    return db, service, service.games["g1"]


def fresh_dehla(now):
    game = base.make_game(table=None)
    game["state"] = Match.new(dealer=0, target=7).s
    db = base.make_db(game)
    service = base.make_service(db, now)
    return db, service, service.games["g1"]


async def resume_now(service, gid, now, kind="admin"):
    """Remove ``kind`` and run the countdown to its end."""
    outcome = await service.release_hold(gid, kind)
    game = service.games[gid]
    if outcome != "resuming":
        return outcome
    pause = game["pause"]
    now[0] = deadline_timestamp(pause["resume_at"]) + 0.001
    assert await service._finish_resume(gid, (pause["rev"], pause["resume_at"])) is True
    return outcome


# ---------------- phases of Dehla Pakad ----------------

async def _trump(service, game, now):
    return game


async def _dealing(service, game, now):
    selector = game["state"]["trump_selector"]
    await service.handle(game["players"][selector]["user_id"], {"game_id": "g1", "action": "select_trump", "suit": "H"})
    assert game["turn_phase"] == "dealing" and game["deal_deadline"]
    now[0] += 2


async def _playing(service, game, now):
    await _dealing(service, game, now)
    for uid in base.UIDS:
        await service.confirm_deal(uid, {"game_id": "g1", "round": game["state"]["round_no"]})
    assert game["turn_phase"] == "normal" and game["state"]["phase"] == "playing"
    now[0] += 7  # part of the turn is used


async def _grace(service, game, now):
    await _playing(service, game, now)
    now[0] = deadline_timestamp(game["turn_deadline"]) + 0.5
    assert await service._timeout_turn("g1", service._timer_token(game)) == "grace"
    now[0] += 1.2


@pytest.mark.parametrize("phase", ["trump", "dealing", "playing", "grace"])
def test_dehla_pause_freezes_the_clock_in_every_phase_and_resume_restores_exactly(phase):
    async def case():
        now = [base.T0]
        db, service, game = fresh_dehla(now)
        await {"trump": _trump, "dealing": _dealing, "playing": _playing, "grace": _grace}[phase](service, game, now)
        before = remaining(game, now)
        seq, turn_id = game["state"]["seq"], game["turn_id"]
        hands = copy.deepcopy(game["state"]["hands"])
        assert await service.pause_hold("g1", "admin", ADMIN_HOLD) == "paused"
        assert all(game[f] is None for f in TIMING) and all(stored(db)[f] is None for f in TIMING)
        assert stored(db)["pause"]["holds"]["admin"]["reason"] == ADMIN_HOLD["reason"]
        # Far past every deadline: nothing moves (no auto-play, no default, no first turn, no next round).
        now[0] += 10_000
        assert await service._timeout_turn("g1", service._timer_token(game)) is None
        async with service._locked("g1"):
            assert await service._advance_turn_timer_locked(game) is None
        assert service._ensure_turn_deadline(game) is False and game["turn_deadline"] is None
        assert game["state"]["seq"] == seq and game["state"]["hands"] == hands and game["turn_id"] == turn_id
        await resume_now(service, "g1", now)
        assert game["pause"] is None and stored(db)["pause"] is None and game["turn_id"] == turn_id
        after = remaining(game, now)
        for field, left in before.items():
            if left is None:
                assert after[field] is None
            elif field == "turn_deadline" and phase == "grace":
                assert after["turn_grace_deadline"] - after[field] == pytest.approx(TURN_GRACE_SECONDS, abs=0.002)
            else:
                assert after[field] == pytest.approx(left, abs=0.002)  # exact: the pause never counted

    run(case())


@pytest.mark.parametrize("decision", ["koth_decision", "gs_decision"])
def test_dehla_special_decisions_are_frozen_and_refused_while_paused(decision):
    async def case():
        now = [base.T0]
        extra = {"koth_decision": 0} if decision == "koth_decision" else {"gs_eligible": 0, "gs_pending": True}
        db, service, game = dehla(now, phase=decision, turn=0, **extra)
        service._ensure_turn_deadline(game)
        assert game["turn_deadline"]
        now[0] += 4
        left = remaining(game, now)["turn_deadline"]
        assert await service.pause_hold("g1", "admin", ADMIN_HOLD) == "paused"
        action = {"action": "koth", "declare": True} if decision == "koth_decision" else {"action": "grand_slam", "declare": False}
        reply = await service.handle("u0", {"game_id": "g1", **action})
        assert reply["code"] == "match_paused" and game["state"]["phase"] == decision
        now[0] += 999
        assert await service._timeout_turn("g1", service._timer_token(game)) is None  # never declined by the timer
        await resume_now(service, "g1", now)
        assert remaining(game, now)["turn_deadline"] == pytest.approx(left, abs=0.002)

    run(case())


def test_round_over_waits_for_the_resume_before_the_next_round_is_dealt():
    async def case():
        now = [base.T0]
        db, service, game = dehla(now, phase="round_over")
        game["next_round_at"] = match_pause._iso(now[0] + 6)
        assert await service.pause_hold("g1", "admin", ADMIN_HOLD) == "paused"
        token_before = None
        now[0] += 500
        await service._next_round_later("g1")  # a stale next-round timer: nothing is dealt
        assert game["state"]["phase"] == "round_over" and game["next_round_at"] is token_before
        await resume_now(service, "g1", now)
        assert remaining(game, now)["next_round_at"] == pytest.approx(6, abs=0.002)

    run(case())


# ---------------- holds, repetition, countdown ----------------

def test_holds_are_independent_and_removing_one_never_resumes_while_another_remains():
    async def case():
        now = [base.T0]
        db, service, game = dehla(now)
        assert await service.pause_hold("g1", "admin", ADMIN_HOLD) == "paused"
        frozen = copy.deepcopy(game["pause"]["frozen"])
        now[0] += 60
        assert await service.pause_hold("g1", "maintenance", MAINT_HOLD) == "paused"
        assert game["pause"]["frozen"] == frozen  # never captured again
        assert await service.release_hold("g1", "maintenance") == "still_paused"
        assert game["pause"]["holds"].keys() == {"admin"} and not match_pause.resuming(game)
        assert (await service.handle("u3", {"game_id": "g1", "action": "play", "card": "AD"}))["code"] == "match_paused"
        assert await service.release_hold("g1", "maintenance") == "not_held"
        assert await service.release_hold("g1", "admin") == "resuming"

    run(case())


def test_repeated_requests_never_overwrite_the_remaining_time_or_extend_the_countdown():
    async def case():
        now = [base.T0]
        db, service, game = dehla(now)
        assert await service.pause_hold("g1", "admin", ADMIN_HOLD) == "paused"
        pause = copy.deepcopy(game["pause"])
        now[0] += 30
        assert await service.pause_hold("g1", "admin", {**ADMIN_HOLD, "reason": "Another reason entirely"}) == "already_held"
        assert game["pause"] == pause and stored(db)["pause"] == pause
        assert await service.release_hold("g1", "admin") == "resuming"
        countdown = copy.deepcopy(game["pause"])
        now[0] += 1
        assert await service.release_hold("g1", "admin") == "not_held"  # a double click
        assert game["pause"] == countdown  # the countdown was not reset or extended

    run(case())


def test_actions_are_refused_during_the_countdown_and_a_new_pause_cancels_it():
    async def case():
        now = [base.T0]
        db, service, game = dehla(now)
        await service.pause_hold("g1", "admin", ADMIN_HOLD)
        frozen = copy.deepcopy(game["pause"]["frozen"])
        assert await service.release_hold("g1", "admin") == "resuming"
        reply = await service.handle("u3", {"game_id": "g1", "action": "play", "card": "AD"})
        assert reply["code"] == "match_paused" and "resuming" in reply["message"]
        token = (game["pause"]["rev"], game["pause"]["resume_at"])
        assert await service.pause_hold("g1", "maintenance", MAINT_HOLD) == "paused"
        assert game["pause"]["resume_at"] is None and game["pause"]["frozen"] == frozen
        now[0] += 60
        assert await service._finish_resume("g1", token) is False  # the stale countdown does nothing
        assert match_pause.frozen(game)

    run(case())


def test_a_pause_applies_what_was_already_due_first():
    async def case():
        now = [base.T0]
        db, service, game = dehla(now, **{"hands": [["AC", "5C"], ["3C", "6C"], ["4C", "7C"], ["AD", "QD"]],
                                          "scores": [0, 0], "target": 7})
        now[0] = deadline_timestamp(game["turn_deadline"]) + TURN_GRACE_SECONDS + 1  # turn and grace both over
        assert await service.pause_hold("g1", "admin", ADMIN_HOLD) == "paused"
        assert game["state"]["phase"] == "round_over"  # the automatic card was played before the pause
        assert game["pause"]["frozen"]["next_round_ms"] > 0

    run(case())


def test_a_paused_match_refuses_exit_and_the_service_raises_match_paused():
    async def case():
        now = [base.T0]
        db, service, game = dehla(now)
        await service.pause_hold("g1", "admin", ADMIN_HOLD)
        with pytest.raises(MatchPaused):
            await service.cancel("g1", "u1")
        assert (await service.handle("u1", {"game_id": "g1", "action": "exit"}))["code"] == "match_paused"
        assert game["status"] == "active"

    run(case())


def test_deal_confirmations_during_a_pause_start_the_first_turn_right_after_the_resume():
    async def case():
        now = [base.T0]
        db, service, game = fresh_dehla(now)
        selector = game["state"]["trump_selector"]
        await service.handle(game["players"][selector]["user_id"], {"game_id": "g1", "action": "select_trump", "suit": "H"})
        await service.pause_hold("g1", "admin", ADMIN_HOLD)
        for uid in base.UIDS:
            await service.confirm_deal(uid, {"game_id": "g1", "round": game["state"]["round_no"]})
        assert game["turn_phase"] == "dealing" and game["turn_deadline"] is None  # no turn started while paused
        await resume_now(service, "g1", now)
        assert game["turn_phase"] == "normal"
        assert remaining(game, now)["turn_deadline"] == pytest.approx(game["turn_duration"], abs=0.01)

    run(case())


def test_a_bot_that_was_waiting_does_not_move_a_paused_match():
    async def case():
        now = [base.T0]
        db, service, game = dehla(now, bots=(3,))
        seq = game["state"]["seq"]

        async def no_wait(_):
            await service.pause_hold("g1", "admin", ADMIN_HOLD)  # the pause lands while the bot "thinks"
        service.sleep = no_wait
        await service._run_bots("g1")
        assert game["state"]["seq"] == seq and match_pause.frozen(game)

    run(case())


def test_pause_and_play_at_the_same_moment_leave_one_consistent_order():
    async def case():
        now = [base.T0]
        db, service, game = dehla(now, **{"hands": [["AC", "5C"], ["3C", "6C"], ["4C", "7C"], ["AD", "QD"]],
                                          "scores": [0, 0], "target": 7})
        play = service.handle("u3", {"game_id": "g1", "action": "play", "card": "AD"})
        pause = service.pause_hold("g1", "admin", ADMIN_HOLD)
        reply, outcome = await asyncio.gather(play, pause)
        assert outcome == "paused" and match_pause.frozen(game)
        played = reply is None
        assert (game["state"]["phase"] == "round_over") == played
        assert stored(db)["state"]["seq"] == game["state"]["seq"]

    run(case())


# ---------------- end of match, settlement ----------------

def test_an_administrator_can_cancel_a_paused_stake_match_and_entries_are_refunded_once():
    async def case():
        now = [base.T0]
        db, service, game = dehla(now)
        await service.pause_hold("g1", "admin", ADMIN_HOLD)
        result = await service.admin_cancel("g1", PLATFORM, "Stuck table, refunding")
        assert result["result"] == "cancelled"
        doc = stored(db)
        assert doc["status"] == "cancelled" and doc["pause"] is None and "g1" not in service.games
        await service.drain_background_tasks()
        await service.settlements.settle("g1")
        refunds = [p for p in stored(db)["settlement"]["players"] if p.get("coin_action") == "refund"]
        assert len(refunds) == 4 and base.balance(db) == {u: 900 + p["coin_amount"]
                                                         for u, p in zip(base.UIDS, refunds)}
        assert await service.pause_hold("g1", "admin", ADMIN_HOLD) == "not_active"
        assert await service.release_hold("g1", "admin") == "not_active"

    run(case())


def test_a_paused_then_resumed_match_finishes_and_settles_once():
    async def case():
        now = [base.T0]
        db, service, game = dehla(now)
        await service.pause_hold("g1", "admin", ADMIN_HOLD)
        await resume_now(service, "g1", now)
        assert await service.handle("u3", {"game_id": "g1", "action": "play", "card": "AD"}) is None
        await service.drain_background_tasks()
        assert stored(db)["status"] == "finished" and stored(db)["settlement"]["status"] == "complete"
        coins = base.balance(db)
        await service.settlements.settle("g1")
        assert base.balance(db) == coins  # never paid twice

    run(case())


# ---------------- restart ----------------

def test_a_paused_match_stays_paused_after_a_restart_and_downtime_is_never_counted():
    async def case():
        now = [base.T0]
        db, service, game = fresh_dehla(now)
        now[0] += 3
        left = remaining(game, now)["turn_deadline"]
        await service.pause_hold("g1", "admin", ADMIN_HOLD)
        now[0] += 7200  # two hours down
        restarted = base.make_service(Database(db.snapshot()), now, live=False)
        await restarted.load_active()
        game2 = restarted.games["g1"]
        assert match_pause.frozen(game2) and all(game2[f] is None for f in TIMING)
        assert restarted.view_for(game2, "u0")["paused"]["reason"] == ADMIN_HOLD["reason"]
        await resume_now(restarted, "g1", now)
        assert remaining(game2, now)["turn_deadline"] == pytest.approx(left, abs=0.002)

    run(case())


def test_a_restart_during_the_countdown_gives_the_whole_countdown_again_and_keeps_the_time():
    async def case():
        now = [base.T0]
        db, service, game = fresh_dehla(now)
        left = remaining(game, now)["turn_deadline"]
        await service.pause_hold("g1", "admin", ADMIN_HOLD)
        assert await service.release_hold("g1", "admin") == "resuming"
        now[0] += 600
        snapshot_db = Database(db.snapshot())
        restarted = base.make_service(snapshot_db, now, live=False)
        await restarted.load_active()
        game2 = restarted.games["g1"]
        pause = game2["pause"]
        assert deadline_timestamp(pause["resume_at"]) == pytest.approx(now[0] + match_pause.RESUME_COUNTDOWN_SECONDS, abs=0.01)
        now[0] = deadline_timestamp(pause["resume_at"]) + 0.001
        assert await restarted._finish_resume("g1", (pause["rev"], pause["resume_at"])) is True
        assert remaining(game2, now)["turn_deadline"] == pytest.approx(left, abs=0.002)

    run(case())


def test_a_pause_that_cannot_be_stored_still_freezes_the_match_and_is_written_later():
    async def case():
        now = [base.T0]
        db, service, game = dehla(now)
        original = service._games.update_one
        calls = {"n": 0}

        async def flaky(query, update, *a, **kw):
            if "pause" in (update.get("$set") or {}) and calls["n"] == 0:
                calls["n"] += 1
                raise ConnectionError("temporary database error")
            return await original(query, update, *a, **kw)
        service._games.update_one = flaky
        assert await service.pause_hold("g1", "admin", ADMIN_HOLD) == "unsaved"
        assert match_pause.frozen(game) and stored(db).get("pause") is None  # fail closed in memory
        assert (await service.handle("u3", {"game_id": "g1", "action": "play", "card": "AD"}))["code"] == "match_paused"
        assert await service.release_hold("g1", "admin") == "unsaved"  # never resumed from an unconfirmed pause
        await service.retry_pause_writes()
        assert stored(db)["pause"]["rev"] == game["pause"]["rev"] and "g1" not in service.pause_unsaved
        assert stored(db)["turn_deadline"] is None

    run(case())


def test_a_resume_that_cannot_be_stored_keeps_the_match_paused():
    async def case():
        now = [base.T0]
        db, service, game = dehla(now)
        await service.pause_hold("g1", "admin", ADMIN_HOLD)
        original = service._games.update_one

        async def broken(query, update, *a, **kw):
            raise ConnectionError("down")
        service._games.update_one = broken
        assert await service.release_hold("g1", "admin") == "unsaved"
        assert game["pause"]["holds"].keys() == {"admin"}
        service._games.update_one = original
        assert await service.release_hold("g1", "admin") == "resuming"

    run(case())


# ---------------- views ----------------

def test_players_and_spectators_see_the_reason_and_countdown_but_no_name_and_no_hidden_card():
    async def case():
        now = [base.T0]
        db, service, game = dehla(now)
        await service.pause_hold("g1", "admin", ADMIN_HOLD)
        view = service.view_for(game, "u0")
        spectator = service.spectator_view(game)
        for paused in (view["paused"], spectator["paused"]):
            assert paused["source"] == "administrator" and paused["reason"] == ADMIN_HOLD["reason"]
            assert "boss" not in json.dumps(paused) and "admin1" not in json.dumps(paused)
        assert view["turn_deadline"] is None and "hands" not in json.dumps(spectator["paused"])
        assert "hands" not in spectator["state"] and "deck" not in spectator["state"]  # no hidden card
        await service.release_hold("g1", "admin")
        view = service.view_for(game, "u0")
        assert view["paused"]["resuming"] is True and view["paused"]["resume_at"]
        assert match_pause.admin_view(game)["holds"] == {}

    run(case())


# ---------------- Bidding ----------------

@pytest.fixture
def bidding_open(monkeypatch):
    monkeypatch.setenv("BIDDING_ENABLED", "true")
    monkeypatch.setitem(game_types.GAMES, BIDDING,
                        dataclasses.replace(game_types.GAMES[BIDDING], open_to_players=True))


@pytest.mark.parametrize("phase", ["deal", "bidding", "trump_choice", "hath_band_play"])
def test_bidding_pause_freezes_every_phase_and_resumes_exactly(bidding_open, phase):
    import test_bidding_service as bid

    async def case():
        now = [bid.T0]
        db, service, game = await bid.new_match(now)
        if phase != "deal":
            await bid.confirm_all(service, game)
        first = bid.right_of(game["state"]["dealer"])
        if phase == "trump_choice":
            bid.scenario(game)  # seat 4 cannot follow clubs and calls for trump
            service._assign_turn_deadline(game)
            assert await bid.act(service, game, 4, "call_trump") is None
            assert game["state"]["phase"] == "trump_choice"
        if phase == "hath_band_play":
            assert await bid.act(service, game, first, "bid", bid=8) is None
            assert game["state"]["hath_band"] is True
        now[0] += 2
        before = remaining(game, now)
        state = copy.deepcopy(game["state"])
        assert await service.pause_hold(game["id"], "admin", ADMIN_HOLD) == "paused"
        seat = service._turn_seat(game)
        if seat is not None:
            reply = await bid.act(service, game, seat, "pass")
            assert reply["code"] == "match_paused"
        now[0] += 5000
        assert await service._timeout_turn(game["id"], service._timer_token(game)) is None
        assert game["state"] == state
        await resume_now(service, game["id"], now)
        after = remaining(game, now)
        for field, left in before.items():
            assert (after[field] is None) == (left is None)
            if left is not None:
                assert after[field] == pytest.approx(left, abs=0.002)

    run(case())


def test_bidding_paused_match_survives_a_restart(bidding_open):
    import test_bidding_service as bid

    async def case():
        now = [bid.T0]
        db, service, game = await bid.new_match(now)
        await bid.confirm_all(service, game)
        left = remaining(game, now)["turn_deadline"]
        await service.pause_hold(game["id"], "maintenance", MAINT_HOLD)
        now[0] += 900
        restarted = bid.make_service(Database(db.snapshot()), now)
        restarted.games.clear()
        await restarted.load_active()
        game2 = restarted.games[game["id"]]
        assert match_pause.frozen(game2) and game2["pause"]["holds"].keys() == {"maintenance"}
        await resume_now(restarted, game["id"], now, kind="maintenance")
        assert remaining(game2, now)["turn_deadline"] == pytest.approx(left, abs=0.002)

    run(case())


# ---------------- endpoints ----------------

@pytest.fixture
def live(monkeypatch):
    now = [base.T0]
    db, service, game = dehla(now)
    monkeypatch.setattr(server, "db", db)
    monkeypatch.setattr(server, "games", service)
    monkeypatch.setenv("MATCH_PAUSE_ENABLED", "true")
    yield db, service, game, now


def pause_call(claims=FRESH, admin=PLATFORM, reason="Investigating a reported problem", code="ROOM01", resume=False):
    endpoint = server.admin_resume_match if resume else server.admin_pause_match
    return run(endpoint("g1", server.MatchPauseIn(reason=reason, confirm_code=code),
                        request("/api/admin/matches/g1/" + ("resume" if resume else "pause"), "POST", claims), admin))


def test_only_super_and_platform_admins_can_pause():
    holders = sorted(role for role, perms in STAFF_ROLE_PERMISSIONS.items() if "admin:matches:pause" in perms)
    assert holders == ["platform_admin", "super_admin"]


def test_the_pause_endpoint_checks_reason_code_recent_sign_in_and_seat(live):
    db, service, game, now = live
    with pytest.raises(HTTPException) as error:
        pause_call(reason="short")
    assert error.value.status_code == 400
    with pytest.raises(HTTPException) as error:
        pause_call(code="WRONG")
    assert error.value.status_code == 400
    with pytest.raises(server.RecentAuthRequired):
        pause_call(claims=STALE)
    with pytest.raises(HTTPException) as error:
        pause_call(admin={**PLATFORM, "user_id": "u1"})
    assert error.value.status_code == 403
    assert not match_pause.frozen(game)
    assert pause_call()["result"] == "paused"
    assert pause_call()["result"] == "already_paused"
    actions = [d["action"] for d in db.admin_audit_logs.docs]
    assert "match_pause_requested" in actions and "match_paused" in actions


def test_pause_is_refused_when_switched_off_but_resume_still_works(live, monkeypatch):
    db, service, game, now = live
    assert pause_call()["result"] == "paused"
    monkeypatch.setenv("MATCH_PAUSE_ENABLED", "false")
    with pytest.raises(HTTPException) as error:
        pause_call()
    assert error.value.status_code == 409
    assert match_pause.frozen(game)  # switching it off never resumes anything
    assert pause_call(resume=True)["result"] == "resuming"


def test_no_pause_without_its_audit_record(live, monkeypatch):
    db, service, game, now = live

    async def broken(*a, **kw):
        raise ConnectionError("audit down")
    monkeypatch.setattr(service, "audit_admin", broken)
    with pytest.raises(HTTPException) as error:
        pause_call()
    assert error.value.status_code == 503 and not match_pause.frozen(game)


def test_the_exit_endpoint_refuses_while_paused(live):
    db, service, game, now = live
    run(service.pause_hold("g1", "admin", ADMIN_HOLD))
    with pytest.raises(HTTPException) as error:
        run(server.exit_game("g1", {"user_id": "u1"}))
    assert error.value.status_code == 409 and error.value.detail["code"] == "match_paused"


# ---------------- maintenance ----------------

def test_maintenance_modes_and_transitions():
    doc = maintenance.normalize({"state": "active", "rev": 3})
    assert doc["mode"] == "drain" and maintenance.desired_mode(doc) == "drain"
    assert maintenance.normalize({"state": "active", "mode": "???"})["mode"] == "pause"  # fail closed
    assert maintenance.planned(doc, "pause_all")["mode"] == "pause"
    with pytest.raises(maintenance.InvalidChange):
        maintenance.planned(maintenance.blank(), "pause_all")  # only during maintenance
    paused = {**doc, "mode": "pause"}
    assert maintenance.desired_mode(paused) == "pause"
    assert maintenance.planned(paused, "resume_all")["mode"] == "drain"
    assert maintenance.planned(paused, "reopen")["mode"] == "drain"
    assert maintenance.planned(maintenance.blank(), "activate", mode="pause")["mode"] == "pause"


@pytest.fixture
def maint(monkeypatch):
    now = [base.T0]
    db, service, game = dehla(now)
    monkeypatch.setattr(server, "db", db)
    monkeypatch.setattr(server, "games", service)
    service.new_match_hold = server._maintenance_hold_for_new_match
    state = {"doc": maintenance.normalize({"state": "active", "rev": 5, "reason": "Upgrade", "mode": "pause"}),
             "loaded": True}
    monkeypatch.setitem(server.MAINTENANCE, "doc", state["doc"])
    monkeypatch.setitem(server.MAINTENANCE, "loaded", True)
    yield db, service, game, now


def test_the_maintenance_pass_pauses_every_match_and_reports_only_confirmed_pauses(maint):
    db, service, game, now = maint
    progress = run(server.run_pause_pass())
    assert progress["desired"] == "pause" and progress["paused"] == ["g1"] and progress["complete"] is True
    assert game["pause"]["holds"]["maintenance"]["reason"] == "Upgrade"
    assert "maintenance_matches_paused" in [d["action"] for d in db.admin_audit_logs.docs]


def test_resume_all_keeps_an_individual_pause(maint):
    db, service, game, now = maint
    run(service.pause_hold("g1", "admin", ADMIN_HOLD))
    run(server.run_pause_pass())
    server.MAINTENANCE["doc"] = {**server.MAINTENANCE["doc"], "mode": "drain", "rev": 6}
    progress = run(server.run_pause_pass())
    assert progress["desired"] == "drain" and game["pause"]["holds"].keys() == {"admin"}


def test_an_unconfirmed_maintenance_pause_is_not_reported_as_paused(maint):
    db, service, game, now = maint
    original = service._games.update_one

    async def broken(query, update, *a, **kw):
        if "pause" in (update.get("$set") or {}):
            raise ConnectionError("down")
        return await original(query, update, *a, **kw)
    service._games.update_one = broken
    progress = run(server.run_pause_pass())
    assert progress["paused"] == [] and progress["pending"] == ["g1"] and progress["complete"] is False
    assert match_pause.frozen(game)  # but the match is frozen in memory (fail closed)


def test_a_stale_pass_never_applies_after_maintenance_switched_back(maint):
    db, service, game, now = maint
    assert run(service.pause_hold("g1", "maintenance", MAINT_HOLD, still_wanted=lambda: False)) == "stale"
    assert not match_pause.frozen(game)


def test_nothing_changes_while_the_maintenance_state_is_unknown(maint, monkeypatch):
    db, service, game, now = maint
    run(service.pause_hold("g1", "maintenance", MAINT_HOLD))
    monkeypatch.setitem(server.MAINTENANCE, "loaded", False)
    run(server.run_pause_pass())
    assert game["pause"]["holds"].keys() == {"maintenance"}  # not resumed: fail closed


def test_a_match_that_was_already_starting_is_paused_as_soon_as_it_exists(maint, bidding_open):
    import test_bidding_service as bid

    async def case():
        now = [bid.T0]
        db, service, game = await bid.new_match(now)
        assert not match_pause.frozen(game)
        service.new_match_hold = server._maintenance_hold_for_new_match
        room = {"code": "BID002", "game_type": BIDDING, "seats": list(bid.SIX), "target": 30, "dealer_seat": 0,
                "turn_duration": 30, "is_public": False, "bots": {}}
        db.games.docs.clear()
        service.games.clear()
        started = await service.create(room)
        assert started["pause"]["holds"].keys() == {"maintenance"}

    run(case())


# ---------------- rollback ----------------

def load_compat():
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "release_compat", Path(__file__).resolve().parents[2] / "deploy" / "scripts" / "release_compat.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class CompatDB:
    def __init__(self, mode="drain", state="active", paused=0):
        self.admin_state = type("C", (), {"find_one": lambda s, q, p=None: {"state": state, "mode": mode}})()
        self.games = type("G", (), {"count_documents": lambda s, q, limit=None: paused if "pause" in q else 0})()


def test_an_older_release_is_refused_while_a_match_is_paused_or_maintenance_pauses_matches():
    compat = load_compat()
    assert compat.missing_guards(Path(__file__).resolve().parents[2]) == set()
    assert any("paused matches exist" in p for p in compat.problems_for(CompatDB(paused=1), "live", {"pause"}))
    assert any("pause running matches" in p for p in compat.problems_for(CompatDB(mode="pause"), "live", {"pause"}))
    assert compat.problems_for(CompatDB(), "live", {"pause"}) == []


# ---------------- review fixes: startup recovery, durable pause requests, reopening ----------------

def operational(rev=7):
    return maintenance.normalize({"state": "operational", "rev": rev, "mode": "drain"})


def in_pause_mode(rev=7):
    return maintenance.normalize({"state": "active", "rev": rev, "reason": "Upgrade", "mode": "pause"})


async def sync_players(service, gid="g1"):
    """Every human player reconnects after the restart and receives the match state (server.py sync reply)."""
    for p in service.games[gid]["players"]:
        if not p.get("is_bot"):
            await service.player_synced(gid, p["user_id"])


async def finish_countdown(service, now, gid="g1"):
    """The 3-second resume countdown that follows the reconnection hold ends."""
    game = service.games[gid]
    pause = game.get("pause")
    assert pause and match_pause.resuming(game)
    now[0] = deadline_timestamp(pause["resume_at"]) + 0.001
    assert await service._finish_resume(gid, (pause["rev"], pause["resume_at"])) is True
    for task in list(service.resume_tasks.values()) + list(service.restart_wait_tasks.values()):
        task.cancel()


async def players_back(service, now, gid="g1"):
    await sync_players(service, gid)
    await finish_countdown(service, now, gid)


@pytest.fixture
def restart(monkeypatch):
    """A backend restart: the stored database, a new service holding every match it loads (as server.startup
    does), and a maintenance state that is not read yet."""
    monkeypatch.setitem(server.MAINTENANCE, "loaded", False)
    monkeypatch.setitem(server.MAINTENANCE, "doc", None)
    monkeypatch.setitem(server.STARTUP, "matches_loaded", True)
    monkeypatch.setattr(server, "PENDING_PAUSE_REQUESTS", set())

    async def boot(db, now):
        restarted_db = Database(db.snapshot())
        service = base.make_service(restarted_db, now, live=False)
        monkeypatch.setattr(server, "db", restarted_db)
        monkeypatch.setattr(server, "games", service)
        await service.load_active(hold=True)
        return restarted_db, service, service.games["g1"]

    def know(doc):
        monkeypatch.setitem(server.MAINTENANCE, "doc", doc)
        monkeypatch.setitem(server.MAINTENANCE, "loaded", True)
    return boot, know


def test_after_a_restart_nothing_plays_until_the_maintenance_state_is_known_then_the_clock_continues(restart):
    boot, know = restart

    async def case():
        now = [base.T0]
        db, service, game = dehla(now)
        now[0] += 5  # five seconds down
        db2, service2, game2 = await boot(db, now)
        before = copy.deepcopy(stored(db2))
        assert match_pause.frozen(game2) and match_pause.recovering(game2)
        assert all(game2[f] is None for f in TIMING)
        assert (await service2.handle("u3", {"game_id": "g1", "action": "play", "card": "AD"}))["code"] == "match_paused"
        view = service2.view_for(game2, "u0")["paused"]
        held = game2["recovery"]["frozen"]["turn_ms"] / 1000  # the clock at load (a normal load repairs it the same way)
        assert view["source"] == "server" and view["remaining_seconds"] == pytest.approx(held, abs=0.1)
        await server.run_pause_pass()  # the maintenance state cannot be read: still held
        now[0] += 600  # unreadable for ten minutes; the turn would have expired long ago
        async with service2._locked("g1"):
            assert await service2._advance_turn_timer_locked(game2) is None  # no timeout, no auto-play
        await server.run_pause_pass()
        assert match_pause.recovering(game2) and stored(db2) == before  # nothing written while unknown
        know(operational())
        progress = await server.run_pause_pass()
        assert match_pause.recovering(game2) and progress["recovering"] == ["g1"]  # waits for its player
        await players_back(service2, now)
        progress = await server.run_pause_pass()
        assert not match_pause.frozen(game2) and "recovery" not in stored(db2)
        assert remaining(game2, now)["turn_deadline"] == pytest.approx(held, abs=0.01)  # the wait never counted
        assert remaining(stored(db2), now)["turn_deadline"] == pytest.approx(held, abs=0.01)
        assert progress["recovering"] == [] and progress["complete"] is True

    run(case())


def test_after_a_restart_in_pause_mode_the_match_is_paused_with_the_time_it_had(restart):
    boot, know = restart

    async def case():
        now = [base.T0]
        db, service, game = dehla(now)
        left = remaining(game, now)["turn_deadline"]
        db2, service2, game2 = await boot(db, now)
        now[0] += 30
        know(in_pause_mode())
        await server.run_pause_pass()
        assert not match_pause.recovering(game2) and match_pause.holds(game2).keys() == {"maintenance"}
        assert stored(db2)["pause"]["holds"].keys() == {"maintenance"} and stored(db2)["turn_deadline"] is None
        assert game2["pause"]["frozen"]["turn_ms"] == pytest.approx(left * 1000, abs=10)
        await resume_now(service2, "g1", now, kind="maintenance")
        assert remaining(game2, now)["turn_deadline"] == pytest.approx(left, abs=0.01)

    run(case())


def test_after_a_restart_an_individual_pause_and_a_countdown_are_kept(restart):
    boot, know = restart

    async def case():
        now = [base.T0]
        db, service, game = dehla(now)
        left = remaining(game, now)["turn_deadline"]
        await service.pause_hold("g1", "admin", ADMIN_HOLD)
        db2, service2, game2 = await boot(db, now)
        know(operational())
        await server.run_pause_pass()
        assert not match_pause.recovering(game2) and match_pause.holds(game2).keys() == {"admin"}  # never removed
        assert stored(db2)["pause"]["holds"].keys() == {"admin"}
        # a countdown stored before the restart does not run until the maintenance state is known
        assert await service2.release_hold("g1", "admin") == "resuming"
        server.MAINTENANCE["loaded"] = False
        db3, service3, game3 = await boot(db2, now)
        pause = game3["pause"]
        now[0] = deadline_timestamp(pause["resume_at"]) + 1
        assert await service3._finish_resume("g1", (pause["rev"], pause["resume_at"])) is False
        assert match_pause.frozen(game3) and service3.view_for(game3, "u0")["paused"]["resuming"] is False
        know(operational(8))
        await server.run_pause_pass()
        await sync_players(service3)  # the countdown starts again once its player is back
        pause = game3["pause"]
        assert deadline_timestamp(pause["resume_at"]) == pytest.approx(now[0] + match_pause.RESUME_COUNTDOWN_SECONDS, abs=0.01)
        now[0] = deadline_timestamp(pause["resume_at"]) + 0.001
        assert await service3._finish_resume("g1", (pause["rev"], pause["resume_at"])) is True
        assert remaining(game3, now)["turn_deadline"] == pytest.approx(left, abs=0.01)

    run(case())


def test_a_match_held_after_a_restart_stays_held_until_its_clock_is_stored(restart):
    boot, know = restart

    async def case():
        now = [base.T0]
        db, service, game = dehla(now)
        db2, service2, game2 = await boot(db, now)
        original = service2._games.update_one

        async def broken(query, update, *a, **kw):
            raise ConnectionError("down")
        service2._games.update_one = broken
        know(operational())
        progress = await server.run_pause_pass()
        await sync_players(service2)  # its player is back, but the preserved clock cannot be stored
        progress = await server.run_pause_pass()
        assert match_pause.recovering(game2) and progress["recovering"] == ["g1"] and progress["complete"] is False
        service2._games.update_one = original
        await server.run_pause_pass()
        await finish_countdown(service2, now)
        assert not match_pause.frozen(game2)

    run(case())


def test_an_administrator_can_pause_a_match_held_after_a_restart_and_it_stays_paused(restart):
    boot, know = restart

    async def case():
        now = [base.T0]
        db, service, game = dehla(now)
        left = remaining(game, now)["turn_deadline"]
        db2, service2, game2 = await boot(db, now)
        assert await service2.pause_hold("g1", "admin", ADMIN_HOLD) == "paused"
        assert stored(db2)["turn_deadline"] is None
        assert game2["pause"]["frozen"]["turn_ms"] == pytest.approx(left * 1000, abs=10)
        know(operational())
        await server.run_pause_pass()
        assert match_pause.holds(game2).keys() == {"admin"} and not match_pause.recovering(game2)

    run(case())


def broken_pause_writes(service):
    original = service._games.update_one

    async def broken(query, update, *a, **kw):
        if "pause" in (update.get("$set") or {}):
            raise ConnectionError("down")
        return await original(query, update, *a, **kw)
    service._games.update_one = broken
    return original


def test_an_unsaved_pause_is_reported_pending_and_survives_a_crash_before_the_retry(live, restart):
    db, service, game, now = live
    boot, know = restart
    broken_pause_writes(service)
    response = pause_call()
    body = json.loads(response.body)
    assert response.status_code == 202 and body["result"] == "pending"  # never "paused"
    assert body["match"]["pause_state"] == "pending"
    assert match_pause.frozen(game) and stored(db).get("pause") is None  # frozen here, not stored
    request_doc = db.match_pause_requests.docs[0]
    assert request_doc["status"] == "pending" and request_doc["hold"]["reason"] == "Investigating a reported problem"
    assert "match_pause_pending" in [d["action"] for d in db.admin_audit_logs.docs]
    # the backend crashes before the retry stores the pause
    db2, service2, game2 = run(boot(db, now))
    assert not match_pause.holds(game2)  # the stored match was never paused ...
    run(server.apply_pause_requests())  # ... but the stored request pauses it again at startup
    assert stored(db2)["pause"]["holds"]["admin"]["reason"] == "Investigating a reported problem"
    assert db2.match_pause_requests.docs[0]["status"] == "applied"
    assert server.live_match_view(game2)["pause_state"] == "confirmed"
    retry = [d for d in db2.admin_audit_logs.docs if d["action"] == "match_paused"]
    assert retry and retry[-1]["new_value"]["source"] == "retry"
    know(operational())
    run(server.run_pause_pass())
    assert match_pause.holds(game2).keys() == {"admin"}  # still paused after the startup hold ended


def test_a_pending_pause_is_stored_by_the_retry_and_only_then_confirmed(live, restart):
    db, service, game, now = live
    original = broken_pause_writes(service)
    pause_call()
    assert server.live_match_view(game)["pause_state"] == "pending"
    run(server.apply_pause_requests())  # still failing: stays pending
    assert db.match_pause_requests.docs[0]["status"] == "pending"
    service._games.update_one = original
    run(service.retry_pause_writes())
    run(server.apply_pause_requests())
    assert db.match_pause_requests.docs[0]["status"] == "applied"
    assert server.live_match_view(game)["pause_state"] == "confirmed"


def test_a_pause_request_that_cannot_be_stored_changes_nothing(live):
    db, service, game, now = live

    async def broken(*a, **kw):
        raise ConnectionError("down")
    db.match_pause_requests.insert_one = broken
    with pytest.raises(HTTPException) as error:
        pause_call()
    assert error.value.status_code == 503 and not match_pause.frozen(game)


def test_a_failed_pause_is_reported_as_failed(live, restart):
    db, service, game, now = live

    async def ended(*a, **kw):
        return "conflict"
    service.pause_hold = ended
    with pytest.raises(HTTPException) as error:
        pause_call()
    assert error.value.status_code == 409 and error.value.detail["code"] == "pause_failed"
    assert db.match_pause_requests.docs[0]["status"] == "abandoned"


def test_a_resume_withdraws_pending_requests_so_they_never_pause_again(live, restart):
    db, service, game, now = live
    assert pause_call()["result"] == "paused"
    db.match_pause_requests.docs[0]["status"] = "pending"  # its "applied" mark was lost
    assert pause_call(resume=True)["result"] == "resuming"
    assert db.match_pause_requests.docs[0]["status"] == "withdrawn"
    run(server.apply_pause_requests())
    assert not match_pause.holds(game)


def test_a_request_for_a_match_that_ended_is_abandoned(live, restart):
    db, service, game, now = live
    db.match_pause_requests.docs.append({"env": base.ENV, "id": "r1", "game_id": "gone", "hold": ADMIN_HOLD,
                                         "status": "pending"})
    run(server.apply_pause_requests())
    assert db.match_pause_requests.docs[-1]["status"] == "abandoned"


def test_reopening_removes_only_maintenance_holds_and_leaves_none_behind(maint):
    db, service, game, now = maint
    run(server.run_pause_pass())
    assert match_pause.holds(game).keys() == {"maintenance"}
    server.MAINTENANCE["doc"] = operational(6)  # reopened
    progress = run(server.run_pause_pass())
    assert match_pause.resuming(game) and stored(db)["pause"]["holds"] == {}
    assert progress["held"] == [] and progress["complete"] is True


def test_reopening_never_resumes_an_individually_paused_match(maint):
    db, service, game, now = maint
    run(service.pause_hold("g1", "admin", ADMIN_HOLD))
    run(server.run_pause_pass())
    server.MAINTENANCE["doc"] = operational(6)
    run(server.run_pause_pass())
    assert match_pause.holds(game).keys() == {"admin"} and not match_pause.resuming(game)
    assert stored(db)["pause"]["holds"].keys() == {"admin"}


def test_a_maintenance_hold_that_cannot_be_removed_stays_and_is_removed_by_the_next_pass(maint):
    db, service, game, now = maint
    run(server.run_pause_pass())
    server.MAINTENANCE["doc"] = operational(6)
    original = broken_pause_writes(service)
    progress = run(server.run_pause_pass())
    assert progress["failed"] == ["g1"] and progress["complete"] is False
    assert match_pause.holds(game).keys() == {"maintenance"}  # fail closed: still paused
    service._games.update_one = original
    progress = run(server.run_pause_pass())
    assert match_pause.resuming(game) and stored(db)["pause"]["holds"] == {} and progress["complete"] is True


def test_maintenance_reopened_while_the_backend_was_down_releases_its_holds_only(restart):
    boot, know = restart

    async def case():
        now = [base.T0]
        db, service, game = dehla(now)
        await service.pause_hold("g1", "maintenance", MAINT_HOLD)
        await service.pause_hold("g1", "admin", ADMIN_HOLD)
        db2, service2, game2 = await boot(db, now)
        know(operational())  # reopened from the server console meanwhile
        await server.run_pause_pass()
        assert match_pause.holds(game2).keys() == {"admin"} and stored(db2)["pause"]["holds"].keys() == {"admin"}
        assert not match_pause.recovering(game2)

    run(case())


@pytest.mark.parametrize("mode", ["drain", "pause"])
def test_bidding_after_a_restart_waits_for_the_maintenance_state(bidding_open, monkeypatch, mode):
    import test_bidding_service as bid

    async def case():
        now = [bid.T0]
        db, service, game = await bid.new_match(now)
        await bid.confirm_all(service, game)
        gid = game["id"]
        now[0] += 3
        monkeypatch.setitem(server.MAINTENANCE, "loaded", False)
        monkeypatch.setitem(server.STARTUP, "matches_loaded", True)
        restarted_db = Database(db.snapshot())
        restarted = bid.make_service(restarted_db, now)
        restarted.games.clear()
        monkeypatch.setattr(server, "db", restarted_db)
        monkeypatch.setattr(server, "games", restarted)
        await restarted.load_active(hold=True)
        game2 = restarted.games[gid]
        held = game2["recovery"]["frozen"]["turn_ms"] / 1000
        state = copy.deepcopy(game2["state"])
        seat = restarted._turn_seat(game2)
        assert (await bid.act(restarted, game2, seat, "pass"))["code"] == "match_paused"
        await server.run_pause_pass()
        now[0] += 300
        assert await restarted._timeout_turn(gid, restarted._timer_token(game2)) is None
        assert game2["state"] == state and match_pause.recovering(game2)
        doc = in_pause_mode() if mode == "pause" else operational()
        monkeypatch.setitem(server.MAINTENANCE, "doc", doc)
        monkeypatch.setitem(server.MAINTENANCE, "loaded", True)
        await server.run_pause_pass()
        if mode == "drain":
            await players_back(restarted, now, gid)
        assert not match_pause.recovering(game2)
        if mode == "pause":
            assert match_pause.holds(game2).keys() == {"maintenance"}
            await resume_now(restarted, gid, now, kind="maintenance")
        assert remaining(game2, now)["turn_deadline"] == pytest.approx(held, abs=0.01)

    run(case())
