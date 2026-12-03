"""Administrative match cancellation ("admin_void", v1.2.0 Phase 1) in both games.

The real GameService, Wallet and Medals run on the strict in-memory database (fake_mongo.py), as in
test_settlement.py. The crash tests stop before and after EVERY write of the cancellation and compare the
recovered result with an uninterrupted run. test_admin_cancel_mongo.py repeats the essentials on a real
replica set.
"""
import asyncio
import copy
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_settlement as base  # noqa: E402  (imports the app with test settings)
import test_bidding_rewards as bidding  # noqa: E402
import settlement as settlement_module  # noqa: E402
from engine import GameError  # noqa: E402
from fake_mongo import Database  # noqa: E402
from game_types.bidding.engine import Bidding as BiddingMatch  # noqa: E402
from medals import bidding_round_breakdown, match_is_eligible  # noqa: E402
from settlement import build_settlement  # noqa: E402

UIDS, ENV, T0 = base.UIDS, base.ENV, base.T0
ADMIN = {"user_id": "admin1", "username": "boss"}
REASON = "Server issue affecting this table"


def run(coro):
    return asyncio.run(coro)


def cancel_by_admin(service_maker=base.make_service):
    async def flow(db, now=None):
        service = service_maker(db, now or [T0])
        result = await service.admin_cancel("g1", ADMIN, REASON)
        await service.drain_background_tasks()
        return result
    return flow


CANCEL = cancel_by_admin()


def dehla_db(**game_extra):
    return base.make_db({**base.make_game(), **game_extra})


def facts(db):
    out = base.facts(db)
    out["cancelled_rows"] = sorted((r["game_id"], r["kind"], r["reason"], tuple(sorted(r["player_ids"])),
                                    tuple(sorted(r["refunds"].items())))
                                   for r in db.cancelled_matches.docs)
    return out


CANCEL_WRITES, CANCEL_DB = run(base.count_writes(dehla_db().snapshot(), CANCEL))
COMMIT = CANCEL_WRITES.index("games.update_one")


# ---------- the plan ----------

def test_the_plan_refunds_every_person_their_entry_with_no_fee_no_forfeit_and_no_counted_history():
    game = base.make_game()
    plan = build_settlement(game, "admin_void", T0)
    assert plan["outcome"] == "admin_void" and plan["winner_team"] is None and plan["forfeit"] is False
    assert [(p["coin_action"], p["coin_amount"]) for p in plan["players"]] == [("refund", game["stake"]["entry"])] * 4
    assert plan["history"] is False and plan["profiles"] is False and plan["cancellation_history"] is True
    assert plan["coins"]["table_keeps"] == 0


def test_bots_get_nothing_and_a_free_table_moves_no_coins():
    plan = build_settlement(base.make_game(table=None, bots=(1,)), "admin_void", T0)
    assert all(p["coin_action"] is None for p in plan["players"])
    assert plan["cancellation_history"] is True and plan["profiles"] is False


def test_other_outcomes_never_write_a_cancellation_row():
    for outcome in ("winner", "draw_refund", "exit_refund", "start_refund"):
        assert build_settlement(base.make_game(), outcome, T0, exited_by="u0")["cancellation_history"] is False


# ---------- Dehla Pakad ----------

def test_an_admin_cancellation_refunds_everybody_once_and_counts_nothing():
    db = CANCEL_DB
    game = db.games.docs[0]
    assert game["status"] == "cancelled" and game["cancel_kind"] == "admin"
    assert game["cancelled_by_admin"] == ADMIN and game["cancel_reason"] == REASON
    assert game["state"]["phase"] == "cancelled" and game["state"]["admin_cancelled"] is True
    assert game["state"].get("winner_team") is None and game["state"]["scores"] == [4, 4]
    assert game["settlement"]["status"] == "complete" and game["settlement"]["outcome"] == "admin_void"
    # Every entry back, no fee: 900 + 100.
    assert base.balance(db) == {u: 1000 for u in UIDS}
    assert sorted(e["key"] for e in db.coin_ledger.docs) == sorted(f"stake_refund:{base.REF}" for _ in UIDS)
    # No competitive history, statistics, streaks or XP.
    assert db.matches.docs == []
    assert all(d["stats"] == {"games_played": 0, "wins": 0, "losses": 0} for d in db.users.docs)
    assert all(d["progression"].get("current_win_streak") == 0 and not d["progression"].get("xp") for d in db.users.docs)
    assert db.rooms.docs[0]["status"] == "cancelled"
    # The informational row, once.
    [row] = db.cancelled_matches.docs
    assert row["kind"] == "admin_cancelled" and row["reason"] == REASON and sorted(row["player_ids"]) == UIDS
    assert row["refunds"] == {u: 100 for u in UIDS} and row["stake"]["entry"] == 100


@pytest.mark.parametrize("when", ["before", "after"])
@pytest.mark.parametrize("number", range(len(CANCEL_WRITES)))
def test_a_stop_at_any_write_of_an_admin_cancellation_refunds_exactly_once(number, when):
    async def case():
        now = [T0]
        db = await base.restart(await base.stopped(dehla_db().snapshot(), CANCEL, number, when), now)
        game = db.games.docs[0]
        if number < COMMIT or (number == COMMIT and when == "before"):
            # Not stored: the recovery never cancels an active match by itself, and nobody was refunded.
            assert game["status"] == "active" and "settlement" not in game
            assert base.balance(db) == {u: 900 for u in UIDS} and db.cancelled_matches.docs == []
            await CANCEL(db, now)
            db = await base.restart(db.snapshot(), now)
        assert facts(db) == facts(CANCEL_DB)
        assert base.balance(db) == {u: 1000 for u in UIDS}

    run(case())


def test_a_request_recorded_before_a_crash_never_cancels_the_match_on_restart():
    async def case():
        now = [T0]
        snapshot = await base.stopped(dehla_db().snapshot(), CANCEL, COMMIT, "before")
        db = await base.restart(snapshot, now)
        service = base.make_service(db, now, live=False)
        await service.load_active()
        assert "g1" in service.games and service.games["g1"]["status"] == "active"
        reply = await base.play(service, "AD")  # the match goes on normally
        assert reply is None or "error" not in (reply or {})

    run(case())


def test_rewards_of_completed_rounds_are_kept_and_the_unfinished_round_counts_for_nothing():
    async def case():
        game = base.round_game()
        db = base.make_db(game)
        service = base.make_service(db)
        await base.round_flow(db)  # completes one round: its stats and medals are applied
        before = {d["user_id"]: (copy.deepcopy(d["stats"]), d.get("medals")) for d in db.users.docs}
        service = base.make_service(db)
        result = await service.admin_cancel("g1", ADMIN, REASON)
        await service.drain_background_tasks()
        assert result["result"] == "cancelled"
        db = await base.restart(db.snapshot(), [T0])
        after = {d["user_id"]: (d["stats"], d.get("medals")) for d in db.users.docs}
        assert after == before  # nothing taken away, nothing added
        assert db.matches.docs == []
        assert db.games.docs[0]["settlement"]["status"] == "complete"

    run(case())


def test_an_unproven_entry_holds_every_refund_for_review():
    async def case():
        users = [base.make_user(u) for u in UIDS]
        users[2]["wallet_keys"] = ["starting_coins:start"]
        users[2]["settlement_receipts"] = {}
        db = base.make_db(base.make_game(), users)
        await CANCEL(db)
        plan = base.settlement_of(db)
        assert plan["status"] == "needs_review" and "entry_not_proven" in plan["review"]
        assert base.balance(db) == {u: 900 for u in UIDS} and db.coin_ledger.docs == []

    run(case())


def test_a_conflicting_outcome_holds_every_refund_for_review():
    async def case():
        users = [base.make_user(u) for u in UIDS]
        users[1]["wallet_keys"].append(f"stake_win:{base.REF}")
        db = base.make_db(base.make_game(), users)
        await CANCEL(db)
        plan = base.settlement_of(db)
        assert plan["status"] == "needs_review" and "conflicting_outcome" in plan["review"]
        assert base.balance(db) == {u: 900 for u in UIDS} and db.coin_ledger.docs == []

    run(case())


def test_a_second_cancellation_and_a_cancellation_of_an_ended_match_change_nothing():
    async def case():
        db = dehla_db()
        service = base.make_service(db)
        first = await service.admin_cancel("g1", ADMIN, REASON)
        second = await service.admin_cancel("g1", ADMIN, REASON)
        await service.drain_background_tasks()
        assert first["result"] == "cancelled" and second["result"] == "not_active"
        assert base.balance(db) == {u: 1000 for u in UIDS} and len(db.cancelled_matches.docs) == 1

    run(case())


@pytest.mark.parametrize("first", ["finish", "exit", "admin"])
def test_a_cancellation_racing_a_normal_end_or_an_exit_gives_one_result_only(first):
    async def case():
        db = dehla_db()
        service = base.make_service(db)
        ends = {"finish": lambda: base.play(service, "AD"), "exit": lambda: service.cancel("g1", "u0"),
                "admin": lambda: service.admin_cancel("g1", ADMIN, REASON)}
        others = [k for k in ends if k != first]
        await asyncio.gather(ends[first](), *(ends[k]() for k in others))
        await service.drain_background_tasks()
        db = await base.restart(db.snapshot(), [T0])
        game = db.games.docs[0]
        outcome = {"finish": "winner", "exit": "exit_refund", "admin": "admin_void"}[first]
        assert game["settlement"]["outcome"] == outcome and game["settlement"]["status"] == "complete"
        assert len(db.cancelled_matches.docs) == (1 if first == "admin" else 0)
        # Never both paid: each player got at most one stake outcome.
        keys = [e["key"].split(":")[0] for e in db.coin_ledger.docs]
        assert len(keys) == len({(e["user_id"]) for e in db.coin_ledger.docs})

    run(case())


def test_a_cancellation_saved_by_another_process_first_is_a_conflict_and_changes_nothing_here():
    async def case():
        db = dehla_db()
        a, b = base.make_service(db), base.make_service(db)
        await b.cancel("g1", "u0")  # another process ended it
        result = await a.admin_cancel("g1", ADMIN, REASON)
        assert result["result"] == "conflict"
        assert db.games.docs[0]["settlement"]["outcome"] == "exit_refund"
        assert a.games["g1"]["state"]["phase"] != "cancelled"  # nothing changed in memory before the save
        await a.drain_background_tasks()
        await b.drain_background_tasks()

    run(case())


def test_timers_bots_and_the_seat_are_released_and_every_player_is_told():
    async def case():
        db = base.make_db(base.make_game(bots=(2,), table=None))
        service = base.make_service(db)
        sent = []

        async def send_many(uids, message):
            sent.append((sorted(uids), message))
        service.hub.send_many = send_many
        closed = []

        async def on_end(gid, room):
            closed.append((gid, room))
        service.on_game_end = on_end
        timer = asyncio.create_task(asyncio.sleep(60))
        bot = asyncio.create_task(asyncio.sleep(60))
        service.timers["g1"], service.bot_tasks["g1"] = timer, bot
        result = await service.admin_cancel("g1", ADMIN, REASON)
        await asyncio.sleep(0)
        assert result["result"] == "cancelled"
        assert timer.cancelled() and bot.cancelled()
        assert "g1" not in service.games and service.active_game_for("u0") is None
        assert closed == [("g1", "ROOM01")]  # voice closed
        notice = [m for uids, m in sent if m.get("type") == "match_cancelled"]
        assert len(notice) == 1 and notice[0]["by_admin"] is True and notice[0]["reason"] == REASON
        assert [uids for uids, m in sent if m.get("type") == "match_cancelled"] == [["u0", "u1", "u3"]]  # no bot
        await service.drain_background_tasks()

    run(case())


def test_a_timer_waiting_for_the_lock_during_the_cancellation_does_nothing_afterwards():
    async def case():
        db = dehla_db()
        service = base.make_service(db)
        token = service._timer_token(service.games["g1"])
        async with service._locked("g1"):
            # The timer fires while the cancellation is about to take the lock: it waits behind it.
            cancel = asyncio.create_task(service.admin_cancel("g1", ADMIN, REASON))
            await asyncio.sleep(0)
        timer = asyncio.create_task(service._timeout_turn("g1", token))
        assert (await cancel)["result"] == "cancelled"
        before = copy.deepcopy(db.games.docs[0])
        assert not await timer
        assert db.games.docs[0] == before
        await service.drain_background_tasks()

    run(case())


# ---------- Bidding ----------

def bidding_db(**kw):
    return bidding.make_db(bidding.make_game(**kw))


BID_WRITES, BID_DB = run(base.count_writes(bidding_db().snapshot(), CANCEL))


def test_a_bidding_cancellation_refunds_all_six_with_no_forfeit_and_counts_nothing():
    db = BID_DB
    game = db.games.docs[0]
    assert game["status"] == "cancelled" and game["state"]["phase"] == "cancelled"
    assert game["state"].get("forfeited_by") is None and game["settlement"]["forfeit"] is False
    assert game["settlement"]["status"] == "complete"
    assert {u: d["coins"] for u, d in bidding.users(db).items()} == {u: bidding.START for u in bidding.SIX}
    assert db.matches.docs == []
    assert all(not (d.get("game_stats") or {}).get("bidding", {}).get("matches") for d in db.users.docs)
    assert len(db.cancelled_matches.docs) == 1 and db.cancelled_matches.docs[0]["game_type"] == "bidding"


@pytest.mark.parametrize("when", ["before", "after"])
@pytest.mark.parametrize("number", range(len(BID_WRITES)))
def test_a_stop_at_any_write_of_a_bidding_admin_cancellation_refunds_exactly_once(number, when):
    async def case():
        now = [T0]
        db = await base.restart(await base.stopped(bidding_db().snapshot(), CANCEL, number, when), now)
        if db.games.docs[0]["status"] == "active":
            await CANCEL(db, now)
            db = await base.restart(db.snapshot(), now)
        assert bidding.facts(db) == bidding.facts(BID_DB)
        assert len(db.cancelled_matches.docs) == 1

    run(case())


def test_bidding_round_medals_already_earned_are_kept():
    async def case():
        db = bidding_db()
        game = db.games.docs[0]
        assert game["medal_rounds"]  # one completed round with medals
        await CANCEL(db)
        db = await base.restart(db.snapshot(), [T0])
        awards = sorted((e["user_id"], e["change"]) for e in db.medal_awards.docs)
        expected = sorted((p["user_id"], p["change"]) for r in game["medal_rounds"] for p in r["players"] if p["change"])
        assert awards == expected

    run(case())


def test_exit_match_in_bidding_still_forfeits():
    from game_types.bidding.rules import BiddingRules
    with pytest.raises(GameError):
        BiddingRules().cancel(bidding.make_game()["state"], 2)


def test_admin_void_is_refused_once_a_match_has_ended():
    s = bidding.make_game()["state"]
    BiddingMatch(s).forfeit(1)
    with pytest.raises(GameError):
        BiddingMatch(s).admin_void()
