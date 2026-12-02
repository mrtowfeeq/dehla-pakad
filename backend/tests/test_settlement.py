"""Settlement: every match is paid, refunded, counted and recorded exactly once, whatever stops in between.

The real GameService, Wallet, Medals and stake start run on the strict in-memory database (fake_mongo.py).
The crash tests stop before and after EVERY write of a flow. "After" is a write that was stored but whose
reply was lost. After each stop the recovery a restart runs is repeated three times and everything is
compared with an uninterrupted run. test_settlement_mongo.py repeats the essentials on a real replica set.
"""
import asyncio
import copy
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_stakes  # noqa: E402,F401  (imports server with test settings; nothing connects to a database)
import server  # noqa: E402
import settlement as settlement_module  # noqa: E402
import wallet as wallet_module  # noqa: E402
from engine import Match  # noqa: E402
from fake_mongo import Crash, Database, matches  # noqa: E402
from game_service import GameService, Hub, SaveConflict  # noqa: E402
from medals import KEY_HISTORY as MEDAL_KEYS, Medals  # noqa: E402
from progression import ensure_streak_history  # noqa: E402
from settlement import ATTEMPT_SECONDS, LEASE_SECONDS, RECEIPT_DAYS, build_settlement  # noqa: E402
from wallet import KEY_HISTORY, STAKE_TIERS, InsufficientCoins, Wallet, tier_view  # noqa: E402

UIDS = ["u0", "u1", "u2", "u3"]
REF = "ROOM01-abc"
ENV = "preview"
T0 = 1_800_000_000.0
SECONDS = "match_duration_seconds_total"
RESULT = {"round": 1, "winner_team": 0, "type": "normal", "points": 1, "reason": "three_tens", "tricks_won": [7, 6]}


def run(coro):
    return asyncio.run(coro)


def trick(winner, *cards):
    return {"winner": winner, "cards": [[(winner + i) % 4, c] for i, c in enumerate(cards)],
            "tens": [c for c in cards if c[:-1] == "10"]}


def stake(tier="chai"):
    view = tier_view(tier)
    return {"tier": tier, "name": view["name"], "entry": view["entry"], "payout": view["payout"], "ref": REF}


def make_user(uid, **extra):
    return {"env": ENV, "user_id": uid, "username": uid, "display_name": uid, "coins": 900, "medals": 50,
            "wallet_keys": ["starting_coins:start", f"stake_entry:{REF}"],
            "settlement_receipts": {"g1": {"entry": "stake_entry", "at": T0}},
            "stats": {"games_played": 0, "wins": 0, "losses": 0},
            "progression": {"metrics_initialized": True, "current_win_streak": 0, "best_win_streak": 0}, **extra}


def make_game(*, table="chai", bots=(), **state):
    """A match one card before its end: seat 3 ends it with AD (team 1 wins) or QD (team 0 wins)."""
    match = Match.new(dealer=0, target=5)
    prior = [trick(i % 2, f"{r}C", f"{r}H", f"{r}S", f"{r}D") for i, r in
             enumerate(["2", "3", "4", "5", "6", "7", "8", "9", "J", "Q", "K", "A"])]
    match.s.update(phase="playing", trump="S", turn=3, deal_stage=3, deck=[], trick=[[0, "KD"], [1, "2D"], [2, "3D"]],
                   hands=[["AC"], ["3C"], ["4C"], ["AD", "QD"]], tens=[["10S", "10C"], ["10D", "10H"]], tricks=prior,
                   tricks_won=[6, 6], scores=[4, 4], round_no=1)
    match.s.update(copy.deepcopy(state))
    return {"env": ENV, "id": "g1", "room_code": "ROOM01", "is_public": False, "has_bots": bool(bots), "host_id": "u0",
            "players": [{"user_id": u, "seat": i, "team": i % 2, "username": u, "is_bot": i in bots}
                        for i, u in enumerate(UIDS)],
            "state": match.s, "status": "active", "turn_duration": 30, "created_at": "2026-11-26T10:00:00+00:00",
            "updated_at": "2026-11-26T10:10:00+00:00", **({"stake": stake(table)} if table else {})}


def make_db(game=None, users=None):
    return Database({"users": users or [make_user(u) for u in UIDS], "games": [game] if game else [],
                     "rooms": [{"env": ENV, "code": "ROOM01", "status": "playing", "game_id": "g1"}]})


def make_service(db, now=None, live=True):
    now = now or [T0]
    service = GameService(db, Hub(), clock=lambda: now[0], schedule_turn_timers=False, env=ENV)
    service.kick_bots = lambda gid: None
    service._schedule_next = lambda gid: None
    service.wallet, service.medals = Wallet(db, service.hub, env=ENV), Medals(db, service.hub, env=ENV)
    if live:
        for doc in db.games.docs:
            if doc["status"] == "active":
                game = copy.deepcopy(doc)
                service.games[game["id"]] = game
                service.saved_seq[game["id"]] = game["state"]["seq"]
                service._ensure_turn_deadline(game)
    return service


async def play(service, card):
    return await service.handle("u3", {"game_id": "g1", "action": "play", "card": card})


async def restart(snapshot, now, times=3):
    """What a new process does with what was stored, several times over; each run also lets leases expire."""
    db = Database(snapshot)
    for _ in range(times):
        now[0] += max(LEASE_SECONDS, 3600)
        service = make_service(db, now, live=False)
        await service.load_active()
        await service.settlements.recover_due()
        await service.drain_background_tasks()
    return db


async def count_writes(snapshot, work):
    """The flow's writes in order, as (label, payload)."""
    labels, db = [], Database(snapshot)

    def hook(when, label, payload):
        if when == "before":
            labels.append(label)
    db.hook = hook
    await work(db)
    db.hook = None
    return labels, db


async def stopped(snapshot, work, number, when):
    """Run the flow and stop it before or after write ``number``. Returns what is stored."""
    db, seen = Database(snapshot), {"before": -1, "after": -1}

    def hook(moment, label, payload):
        if moment in seen:
            seen[moment] += 1
            if (moment, seen[moment]) == (when, number):
                raise Crash(label)
    db.hook = hook
    try:
        await work(db)
    except Crash:
        pass
    db.hook = None
    return db.snapshot()


def facts(db, *, gid="g1"):
    """Everything a player could gain or lose, and whether the books balance."""
    users = {d["user_id"]: d for d in db.users.docs}
    game = next(d for d in db.games.docs if d["id"] == gid)
    plan = game.get("settlement") or {}
    out = {
        "coins": {u: d.get("coins") for u, d in users.items()},
        "stats": {u: {k: v for k, v in d["stats"].items() if k != SECONDS} for u, d in users.items()},
        "medals": {u: d.get("medals") for u, d in users.items()},
        "progress": {u: {k: v for k, v in d["progression"].items() if k not in ("last_completed_match_at", SECONDS)}
                     for u, d in users.items()},
        # The length of a match uses the real clock: compare that it was added exactly once, not its seconds.
        "duration_once": all(d["stats"].get(SECONDS, 0) == sum(m["duration_seconds"] for m in db.matches.docs
                                                              if "duration_seconds" in m) * bool(d["stats"]["games_played"])
                             for d in users.values()),
        "unlocks": {u: sorted(d.get("achievement_unlocks") or {}) for u, d in users.items()},
        "ledger": sorted((e["user_id"], e["key"], e["amount"], e["balance_after"]) for e in db.coin_ledger.docs),
        "outbox": sorted(e["key"] for d in users.values() for e in d.get("wallet_outbox") or []),
        "awards": sorted((e["user_id"], e["key"], e["change"]) for e in db.medal_awards.docs),
        "events": sorted((e["user_id"], e["id"]) for e in db.progression_events.docs),
        "history": [(m["game_id"], m["winner_team"], m["profile_pending"], m["medals"]["totals"]) for m in db.matches.docs],
        "room": [d["status"] for d in db.rooms.docs],
        "game": (game["status"], game["state"].get("winner_team"), plan.get("outcome"), plan.get("status"), plan.get("review")),
        "receipts": {u: {k: sorted(v) if isinstance(v, dict) else v
                         for k, v in (d.get("settlement_receipts") or {}).get(gid, {}).items() if k != "at"}
                     for u, d in users.items()},
    }
    return out


def settlement_of(db, gid="g1"):
    return next(d for d in db.games.docs if d["id"] == gid)["settlement"]


def balance(db):
    return {d["user_id"]: d["coins"] for d in db.users.docs}


# ---------- the final card: stopped at every write ----------

async def finish(db, now=None, card="AD"):
    service = make_service(db, now or [T0])
    reply = await play(service, card)
    await service.drain_background_tasks()
    return reply


def final_flow_writes():
    async def case():
        return await count_writes(make_db(make_game()).snapshot(), finish)
    return run(case())


FINAL_WRITES, FINAL_DB = final_flow_writes()
COMMIT = FINAL_WRITES.index("games.update_one")  # the final result and its plan, in one update


def test_an_uninterrupted_stake_match_is_settled_completely():
    f = facts(FINAL_DB)
    assert f["game"] == ("finished", 1, "winner", "complete", [])
    assert f["coins"] == {"u0": 900, "u1": 1080, "u2": 900, "u3": 1080}
    assert f["ledger"] == [("u1", f"stake_win:{REF}", 180, 1080), ("u3", f"stake_win:{REF}", 180, 1080)]
    entry, payout = stake()["entry"], stake()["payout"]
    assert 4 * entry == 2 * payout + tier_view("chai")["fee"]  # losers pay nothing beyond their entry
    for uid, won in (("u0", 0), ("u1", 1), ("u2", 0), ("u3", 1)):
        s = f["stats"][uid]
        assert (s["games_played"], s["wins"], s["losses"], s.get("rounds_won", 0)) == (1, won, 1 - won, won)
        assert f["progress"][uid]["xp"] == (150 if won else 100) and f["progress"][uid]["current_win_streak"] == won
    assert f["unlocks"] == {"u0": [], "u1": ["first_victory"], "u2": [], "u3": ["first_victory"]}
    assert f["history"][0][:3] == ("g1", 1, []) and f["room"] == ["finished"] and f["outbox"] == []
    assert settlement_of(FINAL_DB)["steps"] == {s: "done" for s in settlement_module.STEPS}
    # Nothing is paid, counted or awarded before the result and its plan are stored together.
    assert set(FINAL_WRITES[:COMMIT]) == {"game_events.insert_one"}


@pytest.mark.parametrize("when", ["before", "after"])
@pytest.mark.parametrize("number", range(len(FINAL_WRITES)))
def test_a_stop_at_any_write_of_the_final_card_settles_exactly_once(number, when):
    async def case():
        now = [T0]
        snapshot = await stopped(make_db(make_game()).snapshot(), finish, number, when)
        stored = number > COMMIT or (number == COMMIT and when == "after")
        assert (snapshot["games"][0]["status"] == "finished") == stored
        db = await restart(snapshot, now)
        if not stored:
            # It never happened: nothing was applied, and the card can be played again.
            assert balance(db) == {u: 900 for u in UIDS} and not db.matches.docs and not db.medal_awards.docs
            assert all(d["stats"] == {"games_played": 0, "wins": 0, "losses": 0} for d in db.users.docs)
            service = make_service(db, now)
            service.games["g1"]["turn_deadline"] = None
            assert await play(service, "AD") is None
            await service.drain_background_tasks()
            db = await restart(db.snapshot(), now)
        assert facts(db) == facts(FINAL_DB)

    run(case())


@pytest.mark.parametrize("second", range(0, 40, 3))
@pytest.mark.parametrize("first", range(COMMIT + 1, len(FINAL_WRITES), 4))
def test_two_stops_in_a_row_still_settle_exactly_once(first, second):
    async def case():
        now = [T0]
        snapshot = await stopped(make_db(make_game()).snapshot(), finish, first, "after")

        async def recover(db):
            now[0] += 3600
            service = make_service(db, now, live=False)
            await service.load_active()
            await service.drain_background_tasks()

        snapshot = await stopped(snapshot, recover, second, "before")
        assert facts(await restart(snapshot, now)) == facts(FINAL_DB)

    run(case())


@pytest.mark.parametrize("when", ["before", "after"])
@pytest.mark.parametrize("number", range(len(FINAL_WRITES)))
def test_a_database_error_at_any_write_without_a_crash_heals_by_itself(number, when):
    """The process keeps running. "after" is a stored write reported as failed."""
    async def case():
        now = [T0]
        db, seen = make_db(make_game()), {"before": -1, "after": -1}

        def hook(moment, label, payload):
            if moment in seen:
                seen[moment] += 1
                if (moment, seen[moment]) == (when, number):
                    raise ConnectionError("temporary database error")
        service = make_service(db, now)
        db.hook = hook
        try:
            await play(service, "AD")
        except ConnectionError:
            assert number <= COMMIT  # only a result that was not stored is reported to the player
        db.hook = None
        for _ in range(3):
            now[0] += 3600
            await service.settlements.recover_due()
        if db.games.docs[0]["status"] == "active":
            service.games["g1"]["turn_deadline"] = None
            async with service._locked("g1"):
                assert service.games["g1"]["state"]["phase"] == "playing"  # reloaded, not left at the lost result
                service.games["g1"]["turn_deadline"] = None
            assert await play(service, "AD") is None
        await service.settlements.recover_due()
        await service.drain_background_tasks()
        assert service.active_game_for("u0") is None  # players are free
        assert facts(db) == facts(FINAL_DB)
        for task in service._resync_tasks.values():
            task.cancel()

    run(case())


@pytest.mark.parametrize("number", range(COMMIT + 1))
def test_replaying_a_different_final_card_rewards_only_the_stored_result(number):
    """Before: medals and round wins of the lost result stayed, and the other team got the coins."""
    async def case():
        now = [T0]
        snapshot = await stopped(make_db(make_game()).snapshot(), finish, number, "before")
        db = await restart(snapshot, now)
        service = make_service(db, now)
        service.games["g1"]["turn_deadline"] = None
        assert await play(service, "QD") is None
        await service.drain_background_tasks()
        expected = make_db(make_game())
        await finish(expected, card="QD")
        assert facts(db) == facts(expected)
        assert facts(db)["coins"] == {"u0": 1080, "u1": 900, "u2": 1080, "u3": 900}

    run(case())


@pytest.mark.parametrize("end", ["win", "exit"])
def test_a_stored_result_whose_reply_was_lost_is_settled_at_once_and_reported_as_done(end):
    async def case():
        db = make_db(make_game())
        service, lost = make_service(db), []

        def hook(when, label, payload):
            if when == "after" and label == "games.update_one" and "settlement" in payload.get("$set", {}) and not lost:
                lost.append(True)
                raise ConnectionError
        db.hook = hook
        assert await (play(service, "AD") if end == "win" else service.cancel("g1", "u0")) is None
        await service.drain_background_tasks()
        assert lost and "g1" not in service.games and "g1" not in service.unsynced
        assert settlement_of(db)["status"] == "complete"

    run(case())


def test_an_exit_that_cannot_be_saved_leaves_the_match_in_play():
    async def case():
        db = make_db(make_game())
        service = make_service(db)

        def hook(when, label, payload):
            if when == "before" and label == "games.update_one":
                raise ConnectionError
        db.hook = hook
        with pytest.raises(ConnectionError):
            await service.cancel("g1", "u0")
        db.hook = None
        assert "g1" in service.games and "g1" in service.unsynced  # kept, and reloaded before it is used
        async with service._locked("g1"):
            assert service.games["g1"]["state"]["phase"] == "playing" and service.active_game_for("u1")
        assert balance(db) == {u: 900 for u in UIDS}
        for task in service._resync_tasks.values():
            task.cancel()

    run(case())


def test_a_cancelled_task_while_the_result_is_saved_does_not_lose_it():
    """E.g. the turn timer that plays the last card, cancelled while its save is on its way."""
    async def case():
        for moment in ("before", "after"):
            db, now = make_db(make_game()), [T0]
            service, gate = make_service(db, now), asyncio.Event()

            async def hook(when, label, payload):
                if when == moment and label == "games.update_one" and "settlement" in payload.get("$set", {}):
                    gate.set()
                    await asyncio.sleep(3600)
            db.hook = hook
            task = asyncio.create_task(play(service, "AD"))
            await gate.wait()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            db.hook = None
            async with service._locked("g1"):
                live = service.games.get("g1")
            if moment == "before":
                assert live["state"]["phase"] == "playing"
                live["turn_deadline"] = None
                assert await play(service, "AD") is None
            else:
                assert live is None
            now[0] += 3600
            await service.settlements.recover_due()
            await service.drain_background_tasks()
            assert facts(db) == facts(FINAL_DB), moment
            for background in service._resync_tasks.values():
                background.cancel()

    run(case())


def test_a_refresh_cannot_cancel_the_timer_that_is_playing_the_last_card():
    """The timer task plays the card, logs it and saves the result. While it logs, the match is still marked
    active but has no turn any more: setting the timers then would cancel that very task."""
    async def case():
        db, now = make_db(make_game()), [T0]
        service, refreshed = make_service(db, now), []
        service.games["g1"]["state"]["hands"][3] = ["AD"]

        async def no_wait(_):
            await asyncio.sleep(0)
        service.schedule_turn_timers, service.sleep = True, no_wait

        async def hook(when, label, payload):
            if when == "before" and label == "game_events.insert_one" and payload["type"] == "turn_auto_play":
                refreshed.append(asyncio.create_task(service.get("g1")))
                for _ in range(20):
                    await asyncio.sleep(0)
        db.hook = hook
        now[0] += 3600
        service._schedule_turn_timeout(service.games["g1"])
        for _ in range(500):
            await asyncio.sleep(0)
        await service.drain_background_tasks()
        assert (await refreshed[0])["status"] == "finished"
        assert not service.unsynced and not service._resync_tasks
        assert settlement_of(db)["status"] == "complete" and settlement_of(db)["attempts"] == 1
        assert balance(db) == {"u0": 900, "u1": 1080, "u2": 900, "u3": 1080}

    run(case())


def test_a_refresh_never_touches_the_timers_while_a_change_is_being_saved():
    async def case():
        db = make_db(make_game())
        service = make_service(db)
        touched = []

        async def hook(when, label, payload):
            if when == "before" and label == "games.update_one" and "settlement" in payload.get("$set", {}):
                task = asyncio.create_task(service.get("g1"))
                for _ in range(20):
                    await asyncio.sleep(0)
                touched.append(task)
        original = service._schedule_turn_timeout
        calls = []
        db.hook = hook
        service._schedule_turn_timeout = lambda game: (calls.append(1), original(game))
        assert await play(service, "AD") is None
        assert (await touched[0])["status"] == "finished" and calls == []
        await service.drain_background_tasks()

    run(case())


# ---------- round results ----------

def round_game():
    """Seat 3 ends round 1 (not the match)."""
    return make_game(scores=[0, 0])


async def round_flow(db, now=None):
    service = make_service(db, now or [T0])
    reply = await play(service, "AD")
    return reply


ROUND_WRITES, ROUND_DB = run(count_writes(make_db(round_game()).snapshot(), round_flow))


@pytest.mark.parametrize("when", ["before", "after"])
@pytest.mark.parametrize("number", range(len(ROUND_WRITES)))
def test_a_stop_at_any_write_of_a_round_result_counts_it_once(number, when):
    async def case():
        now = [T0]
        snapshot = await stopped(make_db(round_game()).snapshot(), round_flow, number, when)
        db = await restart(snapshot, now)
        if db.games.docs[0]["state"]["phase"] == "playing":
            service = make_service(db, now)
            service.games["g1"]["turn_deadline"] = None
            assert await play(service, "AD") is None
            db = await restart(db.snapshot(), now)
        assert {d["user_id"]: d["stats"].get("rounds_won", 0) for d in db.users.docs} == {"u0": 0, "u1": 1, "u2": 0, "u3": 1}
        for key in ("medals", "awards", "events", "coins"):
            assert facts(db)[key] == facts(ROUND_DB)[key]

    run(case())


def test_round_stats_and_medals_that_fail_do_not_stop_the_match_and_are_caught_up():
    async def case():
        db, now = make_db(round_game()), [T0]
        service = make_service(db, now)
        service.hub.add("u0", socket := AsyncMock())

        def hook(when, label, payload):
            if when == "before" and label.startswith("users."):
                raise ConnectionError("users cannot be written")
        db.hook = hook
        assert await play(service, "AD") is None and socket.send_json.await_count  # the result is still announced
        db.hook = None
        db = await restart(db.snapshot(), now)
        assert facts(db)["medals"] == facts(ROUND_DB)["medals"]
        assert next(d for d in db.users.docs if d["user_id"] == "u1")["stats"]["rounds_won"] == 1

    run(case())


# ---------- one final result only ----------

def test_only_the_first_stored_result_counts_when_two_processes_disagree():
    async def case():
        db = make_db(make_game())
        first, second = make_service(db), make_service(db)
        assert await play(first, "AD") is None
        reply = await play(second, "QD")  # the second process still has the match at its last card
        assert reply["type"] == "error"
        async with second._locked("g1"):
            pass  # reloads the stored result
        assert second.games.get("g1") is None
        for service in (first, second):
            await service.drain_background_tasks()
            for task in service._resync_tasks.values():
                task.cancel()
        assert facts(db) == facts(FINAL_DB)

    run(case())


@pytest.mark.parametrize("win_first", [True, False])
def test_an_exit_and_a_win_in_two_processes_never_both_pay(win_first):
    async def case():
        db = make_db(make_game())
        a, b = make_service(db), make_service(db)
        if win_first:
            await play(a, "AD")
            await b.cancel("g1", "u0")
            expected = {"u0": 900, "u1": 1080, "u2": 900, "u3": 1080}
        else:
            await a.cancel("g1", "u0")
            assert (await play(b, "AD"))["type"] == "error"
            expected = {"u0": 900, "u1": 1000, "u2": 1000, "u3": 1000}
        for service in (a, b):
            await service.drain_background_tasks()
            for task in service._resync_tasks.values():
                task.cancel()
        assert balance(db) == expected and settlement_of(db)["status"] == "complete"

    run(case())


def test_an_old_process_can_never_reopen_an_ended_match():
    async def case():
        db = make_db(make_game(scores=[0, 0], trick=[[0, "KD"]], turn=1, hands=[["AC"], ["2D"], ["3D"], ["AD"]]))
        stale, ender = make_service(db), make_service(db)
        await ender.cancel("g1", "u0")
        before = db.snapshot()["games"]
        reply = await stale.handle("u1", {"game_id": "g1", "action": "play", "card": "2D"})
        assert reply["type"] == "error" and db.snapshot()["games"] == before
        for task in stale._resync_tasks.values():
            task.cancel()

    run(case())


def test_a_result_based_on_an_outdated_match_is_refused():
    async def case():
        db = make_db(make_game())
        service = make_service(db)
        db.games.docs[0]["state"]["seq"] += 1  # another change was stored meanwhile
        assert (await play(service, "AD"))["type"] == "error"
        assert "settlement" not in db.games.docs[0] and balance(db) == {u: 900 for u in UIDS}
        for task in service._resync_tasks.values():
            task.cancel()

    run(case())


# ---------- exits ----------

async def exit_flow(db, now=None):
    service = make_service(db, now or [T0])
    await service.cancel("g1", "u0")


EXIT_WRITES, EXIT_DB = run(count_writes(make_db(make_game()).snapshot(), exit_flow))


@pytest.mark.parametrize("when", ["before", "after"])
@pytest.mark.parametrize("number", range(len(EXIT_WRITES)))
def test_a_stop_at_any_write_of_an_exit_refunds_exactly_once(number, when):
    async def case():
        now = [T0]
        db = await restart(await stopped(make_db(make_game()).snapshot(), exit_flow, number, when), now)
        if db.games.docs[0]["status"] == "active":  # it was not stored: the player can exit again
            assert balance(db) == {u: 900 for u in UIDS}
            await exit_flow(db, now)
            db = await restart(db.snapshot(), now)
        assert facts(db) == facts(EXIT_DB)
        assert balance(db) == {"u0": 900, "u1": 1000, "u2": 1000, "u3": 1000}
        assert db.matches.docs == [] and db.rooms.docs[0]["status"] == "cancelled"
        assert all(d["stats"]["games_played"] == 0 for d in db.users.docs)

    run(case())


def test_a_refresh_during_an_exit_never_revives_the_match():
    """Before: the match became active again after its refunds and could also pay winners."""
    async def case():
        db = make_db(make_game())
        service = make_service(db)
        refreshes = []

        async def hook(when, label, payload):
            if label.startswith("games.") and when in ("before", "after"):
                refreshes.append(asyncio.create_task(service.get("g1")))
                for _ in range(10):
                    await asyncio.sleep(0)
        db.hook = hook
        await service.cancel("g1", "u0")
        db.hook = None
        results = await asyncio.gather(*refreshes)
        assert len(refreshes) > 2 and results[-1]["status"] == "cancelled"
        assert "g1" not in service.games and (await service.get("g1"))["status"] == "cancelled"
        assert (await play(service, "AD"))["type"] == "error"
        assert sum(balance(db).values()) == 3900

    run(case())


def test_a_slow_load_that_began_before_an_exit_never_revives_the_match():
    async def case():
        db = make_db(make_game())
        service = make_service(db, live=False)
        read, go, original = asyncio.Event(), asyncio.Event(), db.games.find_one

        async def slow(*args, **kwargs):
            found = await original(*args, **kwargs)
            if not read.is_set():
                read.set()  # this reader has the active match in hand, and is slow to continue
                await go.wait()
            return found
        db.games.find_one = slow
        slow_refresh = asyncio.create_task(service.get("g1"))
        await read.wait()
        await service.get("g1")  # another player loads it, and somebody exits
        await service.cancel("g1", "u0")
        go.set()
        assert (await slow_refresh)["status"] == "cancelled"
        assert "g1" not in service.games and service.active_game_for("u1") is None

    run(case())


def test_players_stay_in_a_match_whose_result_could_not_be_saved():
    """It is still active in the database: they must not be able to join a second one."""
    async def case():
        db = make_db(make_game())
        service = make_service(db)

        def hook(when, label, payload):
            if label.startswith("games."):
                raise ConnectionError
        db.hook = hook
        with pytest.raises(ConnectionError):
            await play(service, "AD")
        assert all(service.active_game_for(uid) for uid in UIDS)
        db.hook = None
        async with service._locked("g1"):
            assert service.games["g1"]["state"]["phase"] == "playing"
        for task in service._resync_tasks.values():
            task.cancel()

    run(case())


# ---------- starting a stake table ----------

@pytest.fixture
def starts(monkeypatch):
    """The real stake start with the real GameService and Wallet. Returns a function that uses a database."""
    monkeypatch.setattr(server, "ENV", ENV)
    monkeypatch.setattr(server, "IN_ENV", {"env": ENV})
    monkeypatch.setattr(server, "broadcast_room", AsyncMock(side_effect=lambda r: r))
    monkeypatch.setattr(server.hub, "send_many", AsyncMock())

    def use(db, now=None):
        service = make_service(db, now or [T0], live=False)
        service.broadcast = AsyncMock()
        monkeypatch.setattr(server, "db", db)
        monkeypatch.setattr(server, "games", service)
        monkeypatch.setattr(server, "wallet", service.wallet)
        server._starting_rooms.clear()
        return service
    return use


def lobby(**extra):
    return {"env": ENV, "code": "ROOM01", "status": "lobby", "seats": list(UIDS), "ready": {u: True for u in UIDS},
            "bots": {}, "stake_tier": "chai", "dealer_seat": 0, "target": 5, "is_public": False, "host_id": "u0",
            "turn_duration": 30, **extra}


def start_db(coins=1000):
    users = [make_user(u, coins=coins, wallet_keys=["starting_coins:start"], settlement_receipts={}) for u in UIDS]
    return Database({"users": users, "rooms": [lobby()]})


async def start_table():
    return await server._start(copy.deepcopy(server.db.rooms.docs[0]))


async def recover_start(use, snapshot, now):
    db = Database(snapshot)
    for _ in range(3):
        now[0] += 3600
        service = use(db, now)
        await server.recover_stake_holds()
        await service.load_active()
    return db, service


def check_started_or_returned(db, service):
    """Either the match exists and every entry is in it, or nobody paid anything. Never both."""
    room, real = db.rooms.docs[0], [g for g in db.games.docs if g["status"] != "void"]
    assert "stake_hold" not in room or room["status"] == "playing"
    if real:
        assert len(real) == 1 and real[0]["status"] == "active" and len(db.games.docs) == 1
        assert balance(db) == {u: 900 for u in UIDS}
        assert all(not e["key"].startswith("stake_refund") for e in db.coin_ledger.docs)
        assert (room["status"], room["game_id"]) == ("playing", real[0]["id"])
        assert real[0]["id"] in service.games
    else:
        assert balance(db) == {u: 1000 for u in UIDS} and room["status"] == "lobby"
        assert all(g["settlement"]["status"] == "complete" for g in db.games.docs)
        entries = [e["user_id"] for e in db.coin_ledger.docs if e["key"].startswith("stake_entry")]
        refunds = [e["user_id"] for e in db.coin_ledger.docs if e["key"].startswith("stake_refund")]
        assert sorted(entries) == sorted(refunds)


@pytest.mark.parametrize("when", ["before", "after"])
@pytest.mark.parametrize("number", range(30))
def test_a_stop_at_any_write_of_a_stake_start_starts_the_match_or_returns_every_entry(starts, number, when):
    async def case():
        now = [T0]

        async def work(db):
            starts(db, now)
            await start_table()

        labels, _ = await count_writes(start_db().snapshot(), work)
        assert len(labels) <= 30
        if number >= len(labels):
            return
        snapshot = await stopped(start_db().snapshot(), work, number, when)
        if snapshot["rooms"][0]["status"] == "starting" and "stake_hold" not in snapshot["rooms"][0]:
            assert [u["coins"] for u in snapshot["users"]] == [1000] * 4  # nobody is charged without a hold
            snapshot["rooms"][0]["status"] = "lobby"  # what startup does
        db, service = await recover_start(starts, snapshot, now)
        check_started_or_returned(db, service)

    run(case())


@pytest.mark.parametrize("when", ["before", "after"])
@pytest.mark.parametrize("number", range(30))
def test_a_database_error_at_any_write_of_a_stake_start_never_refunds_a_match_that_is_played(starts, number, when):
    """Before: a failed log entry refunded everybody while the match went on and paid its winners."""
    async def case():
        db, now, seen = start_db(), [T0], {"before": -1, "after": -1}
        service = starts(db, now)

        def hook(moment, label, payload):
            if moment in seen:
                seen[moment] += 1
                if (moment, seen[moment]) == (when, number):
                    raise ConnectionError("temporary database error")
        db.hook = hook
        try:
            await start_table()
        except (ConnectionError, server.HTTPException):
            pass
        db.hook = None
        for _ in range(3):  # the recovery worker, in the same process
            now[0] += 3600
            await server.recover_stake_holds()
            await service.settlements.recover_due()
        room = db.rooms.docs[0]
        if room["status"] == "starting":
            # Only possible before anybody was charged, or once the match is stored (linked at its end).
            real = [g for g in db.games.docs if g["status"] == "active"]
            assert "stake_hold" not in room and (real or balance(db) == {u: 1000 for u in UIDS})
            return
        check_started_or_returned(db, service)

    run(case())


@pytest.mark.parametrize("free", [True, False])
def test_a_failed_log_entry_never_makes_a_stored_match_look_like_a_failed_start(starts, free):
    """A free table has no void record to fall back on: its room went back to the lobby during the match."""
    async def case():
        db = start_db()
        if free:
            db.rooms.docs[0].pop("stake_tier")
        service = starts(db)

        def hook(when, label, payload):
            if label == "game_events.insert_one":
                raise ConnectionError
        db.hook = hook
        assert (await start_table())["status"] == "playing"
        saved = db.rooms.docs[0]
        assert len(db.games.docs) == 1 and db.games.docs[0]["status"] == "active"
        assert (saved["status"], saved["game_id"]) == ("playing", db.games.docs[0]["id"]) and saved["game_id"] in service.games

    run(case())


def test_an_undecided_start_keeps_its_hold_and_is_decided_later(starts):
    async def case():
        db, now = start_db(), [T0]
        service = starts(db, now)

        def hook(when, label, payload):
            # From the claim on: a games collection that is unreachable before it leaves the lobby untouched.
            if label.startswith("games.") and db.rooms.docs[0]["status"] == "starting":
                raise ConnectionError("games is unreachable")
        db.hook = hook
        with pytest.raises(ConnectionError):
            await start_table()
        assert db.rooms.docs[0]["status"] == "starting" and db.rooms.docs[0]["stake_hold"]["game_id"]
        assert balance(db) == {u: 900 for u in UIDS}
        await server.recover_stake_holds()  # still unreachable: nothing is guessed
        assert balance(db) == {u: 900 for u in UIDS} and db.rooms.docs[0]["status"] == "starting"
        db.hook = None
        await server.recover_stake_holds()
        check_started_or_returned(db, service)
        assert balance(db) == {u: 1000 for u in UIDS}

    run(case())


def test_a_charge_that_arrives_after_the_start_was_given_up_is_refused(starts):
    async def case():
        db = start_db()
        service = starts(db)
        terms = stake()
        await service.wallet.apply("u0", -100, "stake_entry", REF, require_funds=True, game_id="late", slot="entry")
        assert await service.void_start("late", "ROOM01", terms, UIDS) is None
        late = await service.wallet.apply("u1", -100, "stake_entry", REF, require_funds=True, game_id="late", slot="entry")
        assert late["applied"] is False and late["conflict"] is True
        assert balance(db) == {u: 1000 for u in UIDS} and settlement_of(db, "late")["status"] == "complete"
        with pytest.raises(Exception):
            await service.create(lobby(), stake=terms, game_id="late")  # its id is taken for good
        assert "late" not in service.games

    run(case())


def test_a_start_in_progress_is_left_alone_by_the_recovery_worker(starts):
    async def case():
        db = start_db()
        starts(db)
        seen = []

        async def hook(when, label, payload):
            if when == "after" and label == "users.find_one_and_update" and not seen:
                seen.append(True)
                await server.recover_stake_holds()
        db.hook = hook
        view = await start_table()
        assert seen and view["status"] == "playing" and balance(db) == {u: 900 for u in UIDS}
        assert db.games.docs[0]["status"] == "active"

    run(case())


def test_a_player_without_enough_coins_returns_every_entry(starts):
    async def case():
        db = start_db()
        db.users.docs[2]["coins"] = 50
        starts(db)
        with pytest.raises(server.HTTPException) as error:
            await start_table()
        assert error.value.status_code == 409 and balance(db) == {"u0": 1000, "u1": 1000, "u2": 50, "u3": 1000}
        assert db.rooms.docs[0]["status"] == "lobby" and settlement_of(db, db.games.docs[0]["id"])["status"] == "complete"

    run(case())


def test_stake_tables_wait_until_the_unique_indexes_are_confirmed(starts):
    async def case():
        db = start_db()
        service = starts(db)
        service.settlements.ready = False
        with pytest.raises(server.HTTPException) as error:
            await start_table()
        assert error.value.status_code == 503 and db.rooms.docs[0]["status"] == "lobby"
        assert balance(db) == {u: 1000 for u in UIDS}
        db.rooms.docs[0].pop("stake_tier")
        assert (await start_table())["status"] == "playing"  # free tables are not affected

    run(case())


def test_results_wait_safely_while_the_indexes_are_not_confirmed():
    async def case():
        db, now = make_db(make_game()), [T0]
        service = make_service(db, now)
        service.settlements.ready = False
        assert await play(service, "AD") is None
        assert settlement_of(db)["status"] == "pending" and balance(db) == {u: 900 for u in UIDS}
        assert service.active_game_for("u0") is None
        service.settlements.ready = True
        await service.settlements.recover_due()
        await service.drain_background_tasks()
        assert facts(db) == facts(FINAL_DB)

    run(case())


def index(*fields, **extra):
    return {"key": {f: 1 for f in fields}, "unique": True, **extra}


@pytest.mark.parametrize("change,expected", [
    (None, True), ("missing", False), ("not_unique", False), ("partial", False), ("other_fields", False), ("error", False),
])
def test_every_required_unique_index_is_checked(monkeypatch, change, expected):
    for target in server.SETTLEMENT_UNIQUE_INDEXES:
        async def load(collection):
            fields = server.SETTLEMENT_UNIQUE_INDEXES[collection]
            if collection != target or change is None:
                return [index("_id"), index(*fields)]
            if change == "error":
                raise ConnectionError
            return {"missing": [index("_id")], "not_unique": [{**index(*fields), "unique": False}],
                    "partial": [index(*fields, partialFilterExpression={"x": 1})],
                    "other_fields": [index(*fields, "extra")]}[change]
        monkeypatch.setattr(server, "_load_index_metadata", load)
        monkeypatch.setattr(server.games.settlements, "ready", not expected)
        assert run(server.confirm_settlement_indexes()) is expected
        assert server.games.settlements.ready is expected
    monkeypatch.setattr(server.games.settlements, "ready", True)


def test_the_declared_indexes_include_every_required_unique_index():
    for collection, fields in server.SETTLEMENT_UNIQUE_INDEXES.items():
        assert any(tuple(m.document["key"]) == fields and m.document.get("unique") and
                   not m.document.get("partialFilterExpression") for m in server.INDEXES[collection]), collection


# ---------- coins ----------

@pytest.mark.parametrize("tier", list(STAKE_TIERS))
@pytest.mark.parametrize("winner", [0, 1])
def test_every_table_pays_its_saved_amounts(tier, winner):
    async def case():
        db = make_db(make_game(table=tier), [make_user(u, coins=0) for u in UIDS])
        await finish(db, card="QD" if winner == 0 else "AD")
        payout = tier_view(tier)["payout"]
        assert balance(db) == {u: payout if i % 2 == winner else 0 for i, u in enumerate(UIDS)}

    run(case())


def test_a_payout_is_never_repeated_however_late_the_retry_is():
    """Before: after 200 other changes the key was gone and the same payout was paid again."""
    async def case():
        for with_receipt in (True, False):
            db = make_db()
            wallet = Wallet(db, env=ENV)
            gid = "g1" if with_receipt else None
            assert (await wallet.settle("u1", "win", 180, REF, gid))["applied"]
            for i in range(KEY_HISTORY + 5):
                await wallet.apply("u1", 1, "other", str(i))
            assert f"stake_win:{REF}" not in db.users.docs[1]["wallet_keys"]
            before = balance(db)
            assert (await wallet.settle("u1", "win", 180, REF, gid))["duplicate"]
            assert (await wallet.settle("u1", "refund", 100, REF, gid))["conflict"]
            assert balance(db) == before
            assert sum(e["key"] == f"stake_win:{REF}" for e in db.coin_ledger.docs) == 1

    run(case())


def test_a_delayed_settlement_pays_once_after_many_other_changes():
    async def case():
        now = [T0]
        # Stopped right after the first winner was paid, before anything else was recorded about it.
        paid = [i for i, label in enumerate(FINAL_WRITES) if label == "users.find_one_and_update"][0]
        db = Database(await stopped(make_db(make_game()).snapshot(), finish, paid, "after"))
        assert balance(db)["u1"] == 1080
        wallet = Wallet(db, env=ENV)
        for uid in UIDS:
            for i in range(KEY_HISTORY + 5):
                await wallet.apply(uid, 1, "other", str(i))
        db = await restart(db.snapshot(), now)
        bonus = KEY_HISTORY + 5
        assert balance(db) == {"u0": 900 + bonus, "u1": 1080 + bonus, "u2": 900 + bonus, "u3": 1080 + bonus}
        assert settlement_of(db)["status"] == "complete"

    run(case())


@pytest.mark.parametrize("when", ["before", "after"])
@pytest.mark.parametrize("number", range(4))
def test_a_missing_history_entry_is_added_later_with_its_original_balance(number, when):
    async def case():
        snapshot = make_db().snapshot()

        async def work(db):
            await Wallet(db, env=ENV).apply("u0", 50, "bonus", "x")

        labels, _ = await count_writes(snapshot, work)
        assert len(labels) == 4  # starting coins check, the change with its entry, the history row, the outbox
        db = Database(await stopped(snapshot, work, number, when))
        wallet = Wallet(db, env=ENV)
        changed = balance(db)["u0"] == 950
        await wallet.apply("u0", 7, "other", "1")  # a later change must not alter the earlier entry
        for _ in range(3):
            await wallet.flush_all()
        rows = {e["key"]: (e["amount"], e["balance_after"]) for e in db.coin_ledger.docs}
        assert rows.get("bonus:x") == ((50, 950) if changed else None)
        assert rows["other:1"] == (7, balance(db)["u0"]) and not db.users.docs[0].get("wallet_outbox")
        assert len(db.coin_ledger.docs) == len(rows)

    run(case())


def test_starting_coins_and_their_history_entry_are_stored_together():
    async def case():
        db = make_db(users=[{"env": ENV, "user_id": "new"}])

        def hook(when, label, payload):
            if when == "before" and label == "coin_ledger.insert_one":
                raise ConnectionError
        db.hook = hook
        wallet = Wallet(db, env=ENV)
        assert await wallet.ensure("new") == 1000 and db.coin_ledger.docs == []
        db.hook = None
        assert await wallet.ensure("new") == 1000
        await wallet.flush_all()
        assert [(e["key"], e["balance_after"]) for e in db.coin_ledger.docs] == [("starting_coins:start", 1000)]

    run(case())


def test_simultaneous_changes_keep_every_balance_and_history_entry_exact():
    async def case():
        db = make_db(users=[make_user("u0", coins=1000)])
        wallets = [Wallet(db, env=ENV) for _ in range(3)]
        jobs = [w.apply("u0", 10, "gain", str(i)) for i in range(6) for w in wallets]
        jobs += [w.apply("u0", -700, "spend", str(i), require_funds=True) for i in range(2) for w in wallets]
        results = await asyncio.gather(*jobs)
        spent = sum(r["applied"] for r in results[18:])
        assert sum(r["applied"] for r in results[:18]) == 6 and spent == 1
        await wallets[0].flush_all()
        assert balance(db)["u0"] == 1000 + 60 - 700
        rows = db.coin_ledger.docs
        assert len(rows) == 7 and sum(e["amount"] for e in rows) == -640
        running = 1000
        for row in sorted(rows, key=lambda e: db.users.docs[0]["wallet_keys"].index(e["key"])):
            running += row["amount"]
            assert row["balance_after"] == running

    run(case())


def test_the_free_top_up_limit_still_holds_when_the_balance_changes_meanwhile():
    async def case():
        db = make_db(users=[make_user("u0", coins=50)])
        wallet = Wallet(db, env=ENV)
        done = []

        async def hook(when, label, payload):
            if when == "before" and label == "users.find_one_and_update" and not done:
                done.append(True)
                db.users.docs[0]["coins"] = 500  # another change lands first
        db.hook = hook
        with pytest.raises(wallet_module.WalletError):
            await wallet.claim_topup("u0")
        assert balance(db)["u0"] == 500

    run(case())


# ---------- anything doubtful waits for a person ----------

def entry_keys(*without):
    return [make_user(u, **({"wallet_keys": ["starting_coins:start"], "settlement_receipts": {}} if u in without else {}))
            for u in UIDS]


def ledger_row(uid, key, amount, after):
    reason, ref = key.split(":")
    return {"env": ENV, "user_id": uid, "key": key, "reason": reason, "ref": ref, "amount": amount, "balance_after": after}


@pytest.mark.parametrize("name,code", [
    ("no_entry", "entry_not_proven"), ("loser_refunded", "conflicting_outcome"), ("winner_refunded", "conflicting_outcome"),
    ("refund_only_in_history", "conflicting_outcome"), ("loser_paid", "conflicting_outcome"),
    ("bad_payout", "invalid_stake"), ("zero_entry", "invalid_stake"), ("text_entry", "invalid_stake"),
])
def test_a_contradiction_pays_nobody_and_is_marked_for_review(name, code):
    async def case():
        game, users = make_game(), [make_user(u) for u in UIDS]
        rows = []
        if name == "no_entry":
            users = entry_keys("u0")
        elif name == "loser_refunded":
            users[0]["wallet_keys"].append(f"stake_refund:{REF}")
        elif name == "winner_refunded":
            users[1]["settlement_receipts"]["g1"]["coin"] = "stake_refund"
        elif name == "refund_only_in_history":
            rows.append(ledger_row("u3", f"stake_refund:{REF}", 100, 1000))
        elif name == "loser_paid":
            rows.append(ledger_row("u2", f"stake_win:{REF}", 180, 1080))
        else:
            game["stake"].update({"bad_payout": {"payout": 201}, "zero_entry": {"entry": 0}, "text_entry": {"entry": "100"}}[name])
        db, now = make_db(game, users), [T0]
        db.coin_ledger.docs = rows
        await finish(db)
        db = await restart(db.snapshot(), now)
        plan = settlement_of(db)
        assert (plan["status"], plan["review"], plan["steps"]["coins"]) == ("needs_review", [code], "review")
        assert balance(db) == {u: 900 for u in UIDS}
        # Everything that does not depend on it was still done, once.
        assert len(db.matches.docs) == 1 and all(d["stats"]["games_played"] == 1 for d in db.users.docs)
        assert db.rooms.docs[0]["status"] == "finished"

    run(case())


def test_a_missing_winner_is_flagged_and_their_partner_is_still_paid():
    """Before: the payout to a missing account was skipped silently."""
    async def case():
        db, now = make_db(make_game(), [make_user(u) for u in ("u0", "u2", "u3")]), [T0]
        db.coin_ledger.docs = [ledger_row("u1", f"stake_entry:{REF}", -100, 900)]
        await finish(db)
        db = await restart(db.snapshot(), now)
        plan = settlement_of(db)
        assert plan["status"] == "needs_review" and "account_missing" in plan["review"]
        assert plan["steps"]["coins"] == "review"  # not only because their stats are missing too
        assert balance(db) == {"u0": 900, "u2": 900, "u3": 1080}

    run(case())


@pytest.mark.parametrize("saved,code", [(None, "ledger_missing"), (999, "ledger_mismatch")])
def test_a_wrong_or_lost_coin_history_entry_is_flagged_and_never_invented(saved, code):
    async def case():
        users = [make_user(u) for u in UIDS]
        users[1]["wallet_keys"].append(f"stake_win:{REF}")  # paid by an older version, balance already raised
        users[1]["coins"] = 1080
        db, now = make_db(make_game(), users), [T0]
        if saved:
            db.coin_ledger.docs = [ledger_row("u1", f"stake_win:{REF}", saved, 1080)]
        await finish(db)
        db = await restart(db.snapshot(), now)
        assert settlement_of(db)["status"] == "needs_review" and settlement_of(db)["review"] == [code]
        assert balance(db)["u1"] == 1080 and sum(e["user_id"] == "u1" for e in db.coin_ledger.docs) == (1 if saved else 0)

    run(case())


@pytest.mark.parametrize("amount,after", [(180, 5000), (999, 1080)])
def test_a_waiting_entry_that_contradicts_the_coin_history_is_kept_for_review(amount, after):
    """Even when only the balance differs: the waiting entry is the evidence, so it must not be dropped."""
    async def case():
        users, key = [make_user(u) for u in UIDS], f"stake_win:{REF}"
        waiting = {**ledger_row("u1", key, 180, 1080)}
        users[1]["settlement_receipts"]["g1"]["coin"] = "stake_win"
        users[1].update(coins=1080, wallet_outbox=[dict(waiting)])
        users[1]["wallet_keys"].append(key)
        db, now = make_db(make_game(), users), [T0]
        stored = ledger_row("u1", key, amount, after)
        db.coin_ledger.docs = [dict(stored)]
        await finish(db)
        db = await restart(db.snapshot(), now)
        plan = settlement_of(db)
        assert (plan["status"], plan["review"]) == ("needs_review", ["ledger_mismatch"])
        u1 = next(d for d in db.users.docs if d["user_id"] == "u1")
        assert u1["wallet_outbox"] == [waiting] and balance(db) == {"u0": 900, "u1": 1080, "u2": 900, "u3": 1080}
        rows = [{k: v for k, v in e.items() if k != "_id"} for e in db.coin_ledger.docs if e["key"] == key and e["user_id"] == "u1"]
        assert rows == [stored]

    run(case())


def test_a_different_history_row_for_the_same_match_is_flagged():
    async def case():
        db, now = make_db(make_game()), [T0]
        db.matches.docs = [{"env": ENV, "game_id": "g1", "winner_team": 0, "players": [], "player_ids": []}]
        await finish(db)
        db = await restart(db.snapshot(), now)
        assert settlement_of(db)["review"] == ["history_mismatch"] and settlement_of(db)["steps"]["profiles"] == "waiting"
        assert all(d["stats"]["games_played"] == 0 for d in db.users.docs)

    run(case())


# ---------- outcomes ----------

def test_a_draw_returns_every_entry_and_is_recorded_once():
    async def case():
        game = make_game(phase="match_over", winner_team=None, turn=None, rounds=[])
        db, now = make_db(game), [T0]
        db = await restart(db.snapshot(), now)
        assert balance(db) == {u: 1000 for u in UIDS} and settlement_of(db)["outcome"] == "draw_refund"
        assert all((d["stats"]["draws"], d["stats"]["losses"]) == (1, 0) for d in db.users.docs)

    run(case())


def test_a_forfeit_pays_the_other_team_once():
    async def case():
        db, now = make_db(make_game()), [T0]
        service = make_service(db, now)
        assert await service.handle("u1", {"game_id": "g1", "action": "forfeit"}) is None
        await service.drain_background_tasks()
        db = await restart(db.snapshot(), now)
        assert balance(db) == {"u0": 1080, "u1": 900, "u2": 1080, "u3": 900}
        assert db.matches.docs[0]["forfeited_by"] == 1 and settlement_of(db)["status"] == "complete"

    run(case())


@pytest.mark.parametrize("kind,points", [("koth", 2), ("grand_slam", 3)])
def test_special_wins_count_once_under_their_own_name(kind, points):
    async def case():
        db, now = make_db(make_game(phase="playing")), [T0]
        service = make_service(db, now)
        game = service.games["g1"]
        result = {**RESULT, "type": kind, "points": points}
        game["state"].update(phase="match_over", winner_team=0, scores=[7, 4], turn=None, rounds=[result])
        async with service._locked("g1"):
            await service._after_change(game, 0)
        await service.drain_background_tasks()
        db = await restart(db.snapshot(), now)
        assert {d["user_id"]: d["stats"].get(f"{kind}_wins", 0) for d in db.users.docs} == {"u0": 1, "u1": 0, "u2": 1, "u3": 0}

    run(case())


def test_the_server_playing_the_last_card_after_a_timeout_settles_once():
    async def case():
        db, now = make_db(make_game()), [T0]
        service = make_service(db, now)
        now[0] += 3600
        async with service._locked("g1"):
            assert await service._advance_turn_timer_locked(service.games["g1"]) == "auto_play"
        await service.drain_background_tasks()
        db = await restart(db.snapshot(), now)
        assert settlement_of(db)["status"] == "complete" and len(db.matches.docs) == 1
        assert sum(balance(db).values()) == 3960

    run(case())


def test_a_bot_match_changes_no_totals_and_is_still_completed():
    async def case():
        db, now = make_db(make_game(table=None, bots=(1, 2, 3))), [T0]
        service = make_service(db, now)
        game = service.games["g1"]
        game["state"].update(phase="match_over", winner_team=0, scores=[5, 4], turn=None, rounds=[RESULT])
        async with service._locked("g1"):
            await service._after_change(game, 0)
        await service.drain_background_tasks()
        db = await restart(db.snapshot(), now)
        assert settlement_of(db)["status"] == "complete" and len(db.matches.docs) == 1
        assert all(d["stats"] == {"games_played": 0, "wins": 0, "losses": 0} and d["medals"] == 50 for d in db.users.docs)

    run(case())


# ---------- simultaneous and repeated work ----------

@pytest.mark.parametrize("workers", [2, 5])
@pytest.mark.parametrize("leases_expire", [False, True])
def test_many_workers_settle_once_even_when_every_lease_has_expired(workers, leases_expire):
    async def case():
        now = [T0]
        snapshot = await stopped(make_db(make_game()).snapshot(), finish, COMMIT, "after")
        db = Database(snapshot)
        services = [make_service(db, now, live=False) for _ in range(workers)]
        if leases_expire:
            def hook(when, label, payload):
                if when == "after" and label == "games.find_one_and_update":
                    db.games.docs[0]["settlement"]["lease_until"] = 0.0
            db.hook = hook
        await asyncio.gather(*(s.settlements.process("g1", force=True) for s in services for _ in range(3)))
        db.hook = None
        db = await restart(db.snapshot(), now)
        assert facts(db) == facts(FINAL_DB)

    run(case())


def test_an_old_worker_that_wakes_up_after_completion_changes_nothing():
    async def case():
        now = [T0]
        db = Database(await stopped(make_db(make_game()).snapshot(), finish, COMMIT, "after"))
        old, gate, go = make_service(db, now, live=False), asyncio.Event(), asyncio.Event()
        original = old.wallet.settle

        async def slow(*args):
            gate.set()
            await go.wait()
            return await original(*args)
        old.wallet.settle = slow
        stuck = asyncio.create_task(old.settlements.process("g1", force=True))
        await gate.wait()
        now[0] += LEASE_SECONDS + 1
        await make_service(db, now, live=False).settlements.recover_due()
        assert settlement_of(db)["status"] == "complete"
        before = db.snapshot()
        go.set()
        await stuck
        assert db.snapshot() == before

    run(case())


def test_one_attempt_has_a_time_limit_shorter_than_its_lease(monkeypatch):
    assert ATTEMPT_SECONDS < LEASE_SECONDS < RECEIPT_DAYS * 86400
    monkeypatch.setattr(settlement_module, "ATTEMPT_SECONDS", 0.01)

    async def case():
        now = [T0]
        db = Database(await stopped(make_db(make_game()).snapshot(), finish, COMMIT, "after"))
        service = make_service(db, now, live=False)

        async def never(*_):
            await asyncio.sleep(3600)
        service.wallet.stake_evidence = never
        # The outer limit only makes this test fail, instead of hang, if the attempt has no limit of its own.
        await asyncio.wait_for(service.settlements.process("g1", force=True), 5)
        plan = settlement_of(db)
        assert (plan["status"], plan["last_error"], plan["lease_until"]) == ("pending", "TimeoutError", 0.0)
        monkeypatch.setattr(settlement_module, "ATTEMPT_SECONDS", ATTEMPT_SECONDS)
        assert facts(await restart(db.snapshot(), now)) == facts(FINAL_DB)

    run(case())


def test_a_complete_settlement_is_never_opened_again():
    async def case():
        db, now = Database(FINAL_DB.snapshot()), [T0 + 10 ** 6]
        service = make_service(db, now, live=False)
        for _ in range(3):
            assert await service.settlements.process("g1", force=True) is None
        assert facts(db) == facts(FINAL_DB)

    run(case())


def test_failed_attempts_wait_longer_and_one_bad_settlement_does_not_stop_the_others():
    async def case():
        now = [T0]
        base = await stopped(make_db(make_game()).snapshot(), finish, COMMIT, "after")
        bad = copy.deepcopy(base["games"][0])
        bad.update(id="bad", room_code="OTHER")
        bad["settlement"]["players"] = None  # damaged
        base["games"].insert(0, bad)
        db = Database(base)
        service = make_service(db, now, live=False)
        delays = []
        for _ in range(7):
            await service.settlements.recover_due()
            plan = settlement_of(db, "bad")
            assert plan["status"] == "pending" and plan["last_error"]
            delays.append(plan["next_attempt_at"] - now[0])
            attempts = plan["attempts"]
            now[0] += delays[-1] - 1
            await service.settlements.recover_due()
            assert settlement_of(db, "bad")["attempts"] == attempts  # not before its time
            now[0] += 1
        assert delays == [5, 15, 60, 300, 900, 900, 900]
        assert settlement_of(db)["status"] == "complete" and balance(db)["u1"] == 1080

    run(case())


def test_refreshing_a_finished_match_does_not_skip_the_retry_delay():
    async def case():
        now = [T0]
        db = Database(await stopped(make_db(make_game()).snapshot(), finish, COMMIT, "after"))
        plan = settlement_of(db)
        plan.update(attempts=3, next_attempt_at=now[0] + 60)
        service = make_service(db, now, live=False)
        for _ in range(5):
            await service.get("g1")
        assert (plan["attempts"], plan["status"]) == (3, "pending") and balance(db) == {u: 900 for u in UIDS}
        now[0] += 60
        await service.get("g1")
        await service.drain_background_tasks()
        assert facts(db) == facts(FINAL_DB)

    run(case())


def test_nothing_private_is_logged(caplog):
    async def case():
        db, now = make_db(make_game(), entry_keys("u0")), [T0]
        service = make_service(db, now)

        def hook(when, label, payload):
            if when == "before" and label == "matches.update_one":
                raise ConnectionError("mongodb+srv://user:password@host")
        db.hook = hook
        await play(service, "AD")
        await service.drain_background_tasks()

    run(case())
    text = caplog.text
    assert "g1" in text and "ConnectionError" in text
    assert not any(secret in text for secret in ("mongodb", "password", *UIDS, REF))


# ---------- startup ----------

def test_one_damaged_active_match_does_not_stop_the_others_and_is_kept():
    async def case():
        db, now = make_db(make_game()), [T0]
        bad = copy.deepcopy(db.games.docs[0])
        bad["id"] = "damaged"
        del bad["state"]["phase"]
        db.games.docs.insert(0, bad)
        service = make_service(db, now, live=False)
        await service.load_active()
        assert "g1" in service.games and "damaged" not in service.games
        assert db.games.docs[0] == bad

    run(case())


def test_a_refresh_never_shows_a_result_that_could_not_be_saved():
    async def case():
        for game in (make_game(), round_game()):
            db = make_db(game)
            service = make_service(db)

            def hook(when, label, payload):
                if when == "before" and label == "games.update_one":
                    raise ConnectionError
            db.hook = hook
            with pytest.raises(ConnectionError):
                await play(service, "AD")
            assert service.games["g1"]["state"]["rounds"]  # still in memory, not stored
            db.hook = None
            shown = service.view_for(await service.get("g1"), "u0")
            assert (shown["status"], shown["state"]["phase"], shown["state"]["rounds"]) == ("active", "playing", [])
            for task in service._resync_tasks.values():
                task.cancel()

    run(case())


def test_a_match_left_alone_after_a_failed_save_is_reloaded_and_announced(monkeypatch):
    async def case():
        real_sleep, waits = asyncio.sleep, []

        async def quick(delay, *args):
            waits.append(delay)
            await real_sleep(0)
        db = make_db(make_game())
        service, fails = make_service(db), []
        service.hub.add("u0", socket := AsyncMock())

        def hook(when, label, payload):
            if label.startswith("games.") and len(fails) < 4:
                fails.append(label)
                raise ConnectionError
        db.hook = hook
        with pytest.raises(ConnectionError):
            await play(service, "AD")
        task = service._resync_tasks["g1"]
        monkeypatch.setattr("game_service.asyncio.sleep", quick)
        await task
        monkeypatch.setattr("game_service.asyncio.sleep", real_sleep)
        assert len(fails) == 4 and waits[0] == 1 and "g1" not in service.unsynced
        assert service.games["g1"]["state"]["phase"] == "playing"
        assert socket.send_json.await_args.args[0]["state"]["phase"] == "playing"

    run(case())


def test_voice_ends_when_a_reload_finds_that_the_match_has_ended():
    async def case():
        db = make_db(make_game())
        first, second = make_service(db), make_service(db)
        second.on_game_end = AsyncMock()
        await play(first, "AD")
        assert (await play(second, "QD"))["type"] == "error"
        assert (await second.get("g1"))["status"] == "finished"
        await second.drain_background_tasks()
        second.on_game_end.assert_awaited_once_with("g1", "ROOM01")
        for task in second._resync_tasks.values():
            task.cancel()
        await first.drain_background_tasks()

    run(case())


def test_startup_never_replaces_a_match_that_recovery_already_loaded():
    async def case():
        db = make_db(make_game())
        service = make_service(db, live=False)
        live = await service.get("g1")
        await service.load_active()
        assert service.games["g1"] is live

    run(case())


def test_the_worker_checks_older_matches_once_the_indexes_are_confirmed(monkeypatch):
    async def case():
        db = old_finished(old_users())
        service = make_service(db, live=False)
        service.settlements.ready = False
        await service.load_active()
        assert db.matches.docs == [] and "settlement" not in db.games.docs[0]
        monkeypatch.setattr(server, "games", service)
        monkeypatch.setattr(server, "db", db)
        monkeypatch.setattr(server, "ENV", ENV)
        checks = []

        async def confirm():
            checks.append(1)
            service.settlements.ready = len(checks) > 1
            return service.settlements.ready
        monkeypatch.setattr(server, "confirm_settlement_indexes", confirm)
        worker = asyncio.create_task(server.settlement_worker(interval=0))
        for _ in range(2000):
            await asyncio.sleep(0)
            if (db.games.docs[0].get("settlement") or {}).get("status") == "complete":
                break
        worker.cancel()
        with pytest.raises(asyncio.CancelledError):
            await worker
        assert len(checks) == 2 and len(db.matches.docs) == 1 and balance(db)["u1"] == 1080

    run(case())


# ---------- profiles ----------

def test_opening_a_profile_during_settlement_never_counts_the_match_twice():
    """Before: a new player's first win gave a streak of 2."""
    async def case():
        users = [make_user(u, progression={"xp": 0}) for u in UIDS]
        base = make_db(make_game(), users).snapshot()
        labels, _ = await count_writes(base, finish)
        for number in range(len(labels)):
            for when in ("before", "after"):
                db, seen = Database(base), {"before": -1, "after": -1}

                async def hook(moment, label, payload, number=number, when=when, seen=seen, db=db):
                    if moment in seen:
                        seen[moment] += 1
                        if (moment, seen[moment]) == (when, number):
                            for uid in UIDS:
                                await ensure_streak_history(db, uid, await db.users.find_one({"user_id": uid}), env=ENV)
                db.hook = hook
                await finish(db)
                db.hook = None
                for doc in db.users.docs:
                    won = doc["user_id"] in ("u1", "u3")
                    p = doc["progression"]
                    assert (p["current_win_streak"], p["best_win_streak"]) == (won, won), (number, when)
                    assert (doc["stats"]["games_played"], p["xp"]) == (1, 150 if won else 100)

    run(case())


def finished_game(gid, winner, minute):
    game = make_game(table=None, phase="match_over", winner_team=winner, turn=None, rounds=[], scores=[5, 0])
    at = f"2026-11-26T11:{minute:02d}:00+00:00"
    game.update(id=gid, room_code=f"R{gid}", status="finished", finished_at=at, updated_at=at)
    from game_service import match_result_summary
    game["result_summary"] = match_result_summary(game)
    game["settlement"] = build_settlement(game, "winner", T0)
    return game


@pytest.mark.parametrize("order", [(0, 1, 2, 3), (3, 2, 1, 0), (1, 3, 0, 2), (2, 0, 3, 1)])
def test_matches_settled_in_any_order_give_the_same_totals_and_streaks(order):
    """Team 0 wins, loses, wins, wins."""
    async def case():
        games = [finished_game(f"m{i}", winner, i) for i, winner in enumerate((0, 1, 0, 0))]
        db = Database({"users": [make_user(u, settlement_receipts={}) for u in UIDS], "games": games})
        service = make_service(db, live=False)
        for _ in order:  # a match whose player has an earlier one pending waits for it
            for i in order:
                await service.settlements.process(f"m{i}", force=True)
        assert all(g["settlement"]["status"] == "complete" for g in db.games.docs)
        u0, u1 = db.users.docs[:2]
        assert (u0["progression"]["current_win_streak"], u0["progression"]["best_win_streak"]) == (2, 2)
        assert (u1["progression"]["current_win_streak"], u1["progression"]["best_win_streak"]) == (0, 1)
        assert (u0["stats"]["games_played"], u0["stats"]["wins"], u0["progression"]["xp"]) == (4, 3, 550)
        assert u0["progression"]["last_completed_match_id"] == "m3"

    run(case())


def test_a_match_that_cannot_be_settled_does_not_hold_up_later_ones_for_good():
    async def case():
        games = [finished_game("m0", 1, 0), finished_game("m1", 0, 1)]
        games[0]["settlement"]["lease_until"] = float("inf")  # stands for an attempt that never succeeds
        db = Database({"users": [make_user(u, settlement_receipts={}) for u in UIDS], "games": games})
        service = make_service(db, live=False)
        for attempt in range(len(settlement_module.RETRY_SECONDS)):
            await service.settlements.process("m1", force=True)
            assert settlement_of(db, "m1")["last_error"] == "profiles:EarlierMatchPending", attempt
            assert settlement_of(db, "m1")["steps"]["history"] == "done"
        await service.settlements.process("m1", force=True)
        assert settlement_of(db, "m1")["status"] == "complete" and db.users.docs[0]["stats"]["games_played"] == 1

    run(case())


def test_a_late_match_never_lowers_a_best_streak_or_moves_an_achievement_date():
    async def case():
        games = [finished_game("m0", 1, 0), finished_game("m1", 0, 1)]
        users = [make_user(u, settlement_receipts={}) for u in UIDS]
        users[0]["progression"]["best_win_streak"] = 9
        users[0]["achievement_unlocks"] = {"winning_streak": "2026-01-01"}
        db = Database({"users": users, "games": games})
        service = make_service(db, live=False)
        games[1]["settlement"]["attempts"] = db.games.docs[1]["settlement"]["attempts"] = 9  # no longer waits for m0
        for gid in ("m1", "m0"):
            await service.settlements.process(gid, force=True)
        p = db.users.docs[0]
        assert p["progression"]["best_win_streak"] == 9 and p["progression"]["current_win_streak"] == 1
        assert p["achievement_unlocks"]["winning_streak"] == "2026-01-01"

    run(case())


def test_late_matches_never_move_the_last_match_back():
    """It decides whether the next one is late too: m1 (won) comes before m2 (lost), so it continues no streak."""
    async def case():
        games = [finished_game(f"m{i}", winner, i) for i, winner in enumerate((0, 0, 1))]
        for game in games:
            game["settlement"]["attempts"] = 9  # they no longer wait for each other
        db = Database({"users": [make_user(u, settlement_receipts={}) for u in UIDS], "games": games})
        service = make_service(db, live=False)
        for gid in ("m2", "m0", "m1"):
            await service.settlements.process(gid, force=True)
            progression = db.users.docs[0]["progression"]
            assert (progression["last_completed_match_id"], progression["last_completed_match_at"]) == (
                "m2", games[2]["finished_at"]), gid
            assert progression["current_win_streak"] == 0, gid
        assert progression["best_win_streak"] == 2 and db.users.docs[0]["stats"]["games_played"] == 3

    run(case())


@pytest.mark.parametrize("attempts", [0, 9])
def test_matches_of_one_player_settled_together_lose_no_update(attempts):
    """After a few attempts they no longer wait for each other, so their profile updates really overlap."""
    async def case():
        games = [finished_game(f"m{i}", 0, i) for i in range(5)]
        for game in games:
            game["settlement"]["attempts"] = attempts
        db = Database({"users": [make_user(u, settlement_receipts={}) for u in UIDS], "games": games})
        services = [make_service(db, live=False) for _ in range(5)]
        for _ in range(5):
            await asyncio.gather(*(s.settlements.process(f"m{i}", force=True) for i, s in enumerate(services)))
        u0 = db.users.docs[0]
        assert (u0["stats"]["games_played"], u0["progression"]["xp"]) == (5, 750)
        assert (u0["progression"]["current_win_streak"], u0["progression"]["best_win_streak"]) == (5, 5)

    run(case())


# ---------- medals ----------

def test_a_medal_change_is_not_repeated_after_its_key_was_dropped():
    async def case():
        db = make_db()
        medals = Medals(db, env=ENV)
        applied, change, after, record = await medals._apply_once("u0", "g1:1", 5, "g1", 1)
        assert (applied, change, after) == (True, 5, 55)
        for i in range(MEDAL_KEYS + 5):
            await medals._apply_once("u0", f"x:{i}", 1, "x", i)
        assert "g1:1" not in db.users.docs[0]["medal_keys"]
        total = db.users.docs[0]["medals"]
        assert await medals._apply_once("u0", "g1:1", 5, "g1", 1) == (False, 5, 55, record)
        assert db.users.docs[0]["medals"] == total

    run(case())


# ---------- receipts ----------

def test_receipts_are_kept_while_needed_and_removed_a_week_after_completion():
    async def case():
        now = [T0]
        db = Database(FINAL_DB.snapshot())
        service = make_service(db, now, live=False)
        plan = settlement_of(db)

        def has(uid="u1"):
            return "g1" in next(d for d in db.users.docs if d["user_id"] == uid)["settlement_receipts"]
        now[0] = plan["completed_ts"] + RECEIPT_DAYS * 86400 - 60
        await service.settlements.prune_receipts("u1")
        assert has()
        for doc in db.users.docs:  # older than the limit, but not settled completely
            doc["settlement_receipts"]["g1"]["at"] = 0
        for status in ("pending", "needs_review"):
            plan["status"] = status
            now[0] = plan["completed_ts"] + 10 ** 8
            await service.settlements.prune_receipts("u1")
            assert has()
        plan["status"] = "complete"
        await service.settlements.prune_receipts("u1")
        assert not has() and has("u3")
        # The permanent coin history still refuses the same payout and a refund.
        before = balance(db)
        db.users.docs[1]["wallet_keys"] = []
        assert (await service.wallet.settle("u1", "win", 180, REF, "g1"))["duplicate"]
        assert (await service.wallet.settle("u1", "refund", 100, REF, "g1"))["conflict"]
        assert balance(db) == before

    run(case())


# ---------- matches from older versions ----------

def old_finished(users, *, history=False, rows=(), status="finished", **extra):
    game = {**make_game(phase="match_over", winner_team=1, turn=None, scores=[4, 5], rounds=[RESULT]),
            "status": status, "finished_at": "2026-11-26T10:30:00+00:00", **extra}
    db = make_db(game, users)
    db.coin_ledger.docs = list(rows)
    if history:
        db.matches.docs = [{"env": ENV, "game_id": "g1", "winner_team": 1, "players": game["players"],
                            "player_ids": UIDS, "finished_at": game["finished_at"]}]
    return db


def old_users(filler=0, **extra):
    keys = ["starting_coins:start", f"stake_entry:{REF}", *(f"daily:{i}" for i in range(filler))]
    return [make_user(u, wallet_keys=list(keys), settlement_receipts={}, **extra) for u in UIDS]


@pytest.mark.parametrize("status", ["finished", "cancelled"])
def test_an_older_ended_match_with_history_or_a_cancellation_is_never_changed(status):
    async def case():
        db = old_finished(old_users(), history=status == "finished", status=status)
        if status == "cancelled":
            db.games.docs[0]["state"]["phase"] = "cancelled"
        before = db.snapshot()
        after = await restart(before, [T0])
        assert after.snapshot() == before
        service = make_service(after, live=False)
        await service.get("g1")
        assert after.snapshot() == before

    run(case())


@pytest.mark.parametrize("filler,paid", [(0, True), (KEY_HISTORY - 3, True), (KEY_HISTORY - 2, False)])
def test_an_older_match_without_history_is_paid_only_when_every_key_list_is_complete(filler, paid):
    """199 keys prove that none was dropped; 200 do not."""
    async def case():
        users = old_users(filler)
        assert len(users[0]["wallet_keys"]) == filler + 2
        db, now = old_finished(users), [T0]
        db = await restart(db.snapshot(), now)
        assert len(db.matches.docs) == 1 and all(d["stats"]["games_played"] == 1 for d in db.users.docs)
        assert all(d["stats"].get("rounds_won", 0) == 0 for d in db.users.docs)  # counted by the older version
        if paid:
            assert balance(db) == {"u0": 900, "u1": 1080, "u2": 900, "u3": 1080}
            assert settlement_of(db)["status"] == "complete"
        else:
            assert balance(db) == {u: 900 for u in UIDS}
            assert (settlement_of(db)["status"], settlement_of(db)["review"]) == ("needs_review", ["older_match_not_proven"])

    run(case())


@pytest.mark.parametrize("doubt", ["one_entry_missing", "win_key", "refund_key", "win_row", "account_missing"])
def test_an_older_match_without_history_and_with_any_doubt_is_not_paid(doubt):
    async def case():
        users, rows = old_users(), []
        if doubt == "one_entry_missing":
            users[0]["wallet_keys"] = ["starting_coins:start"]
        elif doubt == "win_key":
            users[1]["wallet_keys"].append(f"stake_win:{REF}")
        elif doubt == "refund_key":
            users[2]["wallet_keys"].append(f"stake_refund:{REF}")
        elif doubt == "win_row":
            rows = [ledger_row("u3", f"stake_win:{REF}", 180, 1080)]
        else:
            users = users[:3]
        db = old_finished(users, rows=rows)
        before = balance(db)
        db = await restart(db.snapshot(), [T0])
        assert settlement_of(db)["status"] == "needs_review" and balance(db) == before

    run(case())


def test_a_match_already_counted_by_an_older_version_is_not_counted_again():
    async def case():
        users = old_users()
        users[0]["progression"].update(last_completed_match_id="g1", xp=100)
        users[0]["stats"].update(games_played=1, losses=1)
        db = await restart(old_finished(users).snapshot(), [T0])
        assert [d["stats"]["games_played"] for d in db.users.docs] == [1, 1, 1, 1]
        assert db.users.docs[0]["progression"]["xp"] == 100

    run(case())


def test_rounds_saved_by_an_older_version_are_not_counted_again_when_its_match_ends():
    async def case():
        game = make_game(rounds=[{**RESULT, "winner_team": 1}], round_no=2)
        users = [make_user(u, settlement_receipts={}) for u in UIDS]  # entries proven by their keys only
        users[1]["stats"]["rounds_won"] = users[3]["stats"]["rounds_won"] = 1
        db, now = make_db(game, users), [T0]
        await finish(db)
        db = await restart(db.snapshot(), now)
        assert [d["stats"].get("rounds_won", 0) for d in db.users.docs] == [0, 2, 0, 2]
        assert balance(db) == {"u0": 900, "u1": 1080, "u2": 900, "u3": 1080} and settlement_of(db)["status"] == "complete"

    run(case())


def test_an_older_interrupted_start_is_still_recovered(starts):
    async def case():
        db = start_db()
        db.rooms.docs[0].update(status="starting", stake_hold={"tier": "chai", "ref": "OLD"})
        starts(db)
        await server.wallet.apply("u0", -100, "stake_entry", "OLD", require_funds=True)
        for _ in range(3):
            await server.recover_stake_holds()
        assert balance(db) == {u: 1000 for u in UIDS} and db.rooms.docs[0]["status"] == "lobby"
        assert "stake_hold" not in db.rooms.docs[0]

    run(case())


# ---------- other data stays out of reach ----------

def test_a_room_reused_by_another_match_is_left_alone():
    async def case():
        now = [T0]
        db = Database(await stopped(make_db(make_game()).snapshot(), finish, COMMIT, "after"))
        db.rooms.docs[0].update(game_id="next-match", status="playing")
        db = await restart(db.snapshot(), now)
        assert (db.rooms.docs[0]["game_id"], db.rooms.docs[0]["status"]) == ("next-match", "playing")
        assert settlement_of(db)["status"] == "complete"

    run(case())


def test_another_environment_is_never_settled():
    async def case():
        snapshot = await stopped(make_db(make_game()).snapshot(), finish, COMMIT, "after")
        for name in snapshot:
            for doc in snapshot[name]:
                doc["env"] = "live"
        db = await restart(snapshot, [T0])
        assert db.snapshot() == snapshot

    run(case())


def test_players_never_see_internal_settlement_data():
    service = make_service(Database(FINAL_DB.snapshot()), live=False)
    game = run(service.get("g1"))
    for text in (str(service.view_for(game, "u0")), str(service.spectator_view(game)),
                 str(server.public_user(FINAL_DB.users.docs[0]))):
        assert not any(word in text for word in ("plan_id", "settlement", "receipts", "wallet_outbox", "round_effects", REF + "'}]"))


def test_the_fake_database_rejects_what_it_does_not_support():
    with pytest.raises(NotImplementedError):
        matches({"a": 1}, {"a": {"$regex": "x"}})
    with pytest.raises(NotImplementedError):
        run(Database().users.update_one({}, {"$rename": {"a": "b"}}, upsert=True))
    assert SaveConflict and InsufficientCoins
