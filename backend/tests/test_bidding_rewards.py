"""Bidding rewards (docs/bidding-rules.md v1.1, sections 10-11): coin tables, forfeits, XP, medals, statistics,
achievements, practice matches, rankings and crash-safe settlement, on the strict in-memory database.

The real GameService, Wallet, Medals and Settlements run here, as in test_settlement.py, whose crash helpers
(stop before or after every write, then restart several times) are reused for Bidding's flows."""
import asyncio
import copy
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_settlement as base  # noqa: E402  (imports the app with test settings)
import game_types  # noqa: E402
import server  # noqa: E402
from engine import GameError  # noqa: E402
from fake_mongo import Database  # noqa: E402
from game_types import BIDDING, DEFAULT_GAME_TYPE  # noqa: E402
from game_types.bidding.engine import Bidding as BiddingMatch  # noqa: E402
from medals import Medals, bidding_round_breakdown, match_is_eligible  # noqa: E402
from progression import bidding_profile_update, bidding_view  # noqa: E402
from settlement import build_settlement  # noqa: E402
from wallet import STAKE_TIERS, Wallet, tier_view  # noqa: E402

ENV, REF, T0 = base.ENV, base.REF, base.T0
SIX = ["p0", "p1", "p2", "p3", "p4", "p5"]
START = 20000
APPROVED = {  # table: (entry, level, payout per winner, forfeit winner, forfeit teammate, table keeps)
    "chai": (100, 1, 180, 133, 100, 1), "city": (500, 3, 900, 666, 500, 2),
    "royal": (2500, 6, 4500, 3333, 2500, 1), "maharaja": (10000, 10, 18000, 13333, 10000, 1),
}


def run(coro):
    return asyncio.run(coro)


def stake(tier):
    view = tier_view(tier, BIDDING)
    return {"tier": tier, "name": view["name"], "entry": view["entry"], "payout": view["payout"], "ref": REF}


def make_user(uid, tier="chai", charged=True, **extra):
    entry = STAKE_TIERS[tier]["entry"] if charged else 0
    doc = {"env": ENV, "user_id": uid, "username": uid, "display_name": uid, "coins": START - entry, "medals": 50,
           "wallet_keys": ["starting_coins:start"] + ([f"stake_entry:{REF}"] if charged else []),
           "stats": {"games_played": 0, "wins": 0, "losses": 0},
           "progression": {"metrics_initialized": True, "current_win_streak": 0, "best_win_streak": 0}}
    if charged:
        doc["settlement_receipts"] = {"g1": {"entry": "stake_entry", "at": T0}}
    doc.update(extra)
    return doc


def round_result(number, bid, winner, *, hath=False):
    return {"round": number, "winner_team": winner, "type": "hath_band" if hath else "normal", "made": winner == 1,
            "points": bid, "bid": bid, "bidder": 1, "dealer": 0, "next_dealer": 0, "tricks_won": [0, 0], "trump": "S"}


def make_game(*, table="chai", bots=(), target=30, scores=(0, 25), earlier=((1, 7, 1),)):
    """A Bidding match one card before its end: seat 1 (team 1, bid 6) plays AS, makes the bid and reaches the
    target lead, so team 1 wins. ``earlier``: completed rounds (number, bid, winner) with their medals."""
    match = BiddingMatch.new(target=target, dealer=0)
    s = match.s
    rounds = [round_result(n, b, w) for n, b, w in earlier]
    s.update(phase="playing", round_no=len(rounds) + 1, rounds=rounds, scores=list(scores), bidder=1, contract=6,
             high_bid=6, high_bidder=1, hath_band=False, trump="S", turn=1, active_seats=list(range(6)),
             hands=[[], ["AS"], [], [], [], []], tricks_won=[1, 5], tricks=[],
             trick=[[2, "3H"], [3, "4H"], [4, "5H"], [5, "6H"], [0, "7H"]])
    players = [{"user_id": f"bot_{i}" if i in bots else u, "seat": i, "team": i % 2, "username": u,
                "is_bot": i in bots} for i, u in enumerate(SIX)]
    game = {"env": ENV, "id": "g1", "game_type": BIDDING, "room_code": "ROOM01", "is_public": False,
            "has_bots": bool(bots), "host_id": "p0", "players": players, "state": s, "status": "active",
            "turn_duration": 30, "created_at": "2026-12-02T10:00:00+00:00", "updated_at": "2026-12-02T10:30:00+00:00",
            **({"stake": stake(table)} if table else {})}
    game["medal_rounds"] = [bidding_round_breakdown(game, r) for r in rounds] if match_is_eligible(game) else []
    return game


def make_db(game, users=None, tier="chai"):
    humans = [p["user_id"] for p in game["players"] if not p["is_bot"]]
    return Database({"users": users or [make_user(u, tier, charged="stake" in game) for u in humans],
                     "games": [game], "rooms": [{"env": ENV, "code": "ROOM01", "status": "playing", "game_id": "g1"}]})


async def finish(db, now=None):
    service = base.make_service(db, now or [T0])
    reply = await service.handle("p1", {"game_id": "g1", "action": "play", "card": "AS"})
    await service.drain_background_tasks()
    return reply


def exit_by(uid):
    async def flow(db, now=None):
        service = base.make_service(db, now or [T0])
        await service.cancel("g1", uid)
        await service.drain_background_tasks()
    return flow


def users(db):
    return {d["user_id"]: d for d in db.users.docs}


def facts(db):
    """Everything a Bidding player can gain or lose, and the books."""
    game = db.games.docs[0]
    plan = game.get("settlement") or {}
    return {
        "coins": {u: d.get("coins") for u, d in users(db).items()},
        "medals": {u: d.get("medals") for u, d in users(db).items()},
        "xp": {u: (d.get("progression") or {}).get("xp") for u, d in users(db).items()},
        "dehla_pakad": {u: d.get("stats") for u, d in users(db).items()},
        # Unlock dates use the real clock: compare which achievements are unlocked.
        "bidding": {u: {k: sorted(v) if k == "achievement_unlocks" else v
                        for k, v in (((d.get("game_stats") or {}).get("bidding")) or {}).items()
                        if k != "progression"} for u, d in users(db).items()},
        "streaks": {u: {k: v for k, v in ((((d.get("game_stats") or {}).get("bidding")) or {}).get("progression") or {}).items()
                        if k != "last_completed_match_at"} for u, d in users(db).items()},
        "ledger": sorted((e["user_id"], e["key"], e["amount"], e["balance_after"]) for e in db.coin_ledger.docs),
        "outbox": sorted(e["key"] for d in db.users.docs for e in d.get("wallet_outbox") or []),
        "awards": sorted((e["user_id"], e["key"], e["change"]) for e in db.medal_awards.docs),
        "history": [(m["game_id"], m["winner_team"], m["profile_pending"], m["medals"]["totals"], m.get("practice"))
                    for m in db.matches.docs],
        "room": [d["status"] for d in db.rooms.docs],
        "game": (game["status"], game["state"].get("winner_team"), plan.get("outcome"), plan.get("status"),
                 plan.get("review")),
    }


# ---------------- coin tables ----------------
@pytest.mark.parametrize("tier", list(APPROVED))
def test_every_bidding_table_has_the_approved_entry_level_payouts_and_forfeit_shares(tier):
    entry, level, payout, win, teammate, kept = APPROVED[tier]
    view = tier_view(tier, BIDDING)
    assert (view["entry"], view["min_level"], view["payout"]) == (entry, level, payout)
    assert (view["pot"], view["fee"]) == (6 * entry, 6 * entry // 10)  # the approved 10% table fee
    assert view["forfeit"] == {"winner": win, "teammate": teammate, "exiting": 0, "table": kept}
    assert 3 * win + 2 * teammate + kept == 6 * entry  # a forfeit pays out the pot, less the remainder only
    assert tier_view(tier) == {k: v for k, v in tier_view(tier).items()}  # Dehla Pakad's view is unchanged
    assert "forfeit" not in tier_view(tier) and tier_view(tier)["pot"] == 4 * entry


@pytest.mark.parametrize("tier", list(APPROVED))
def test_a_completed_stake_match_pays_each_winner_their_share_and_the_losers_nothing(tier):
    async def case():
        entry, _, payout, *_ = APPROVED[tier]
        db = make_db(make_game(table=tier), tier=tier)
        await finish(db)
        plan = db.games.docs[0]["settlement"]
        assert plan["status"] == "complete" and plan["outcome"] == "winner" and not plan["forfeit"]
        assert plan["coins"] == {"participants": 6, "entry": entry, "pot": 6 * entry, "paid_out": 3 * payout,
                                 "table_keeps": 6 * entry - 3 * payout}
        coins = facts(db)["coins"]
        for i, uid in enumerate(SIX):
            assert coins[uid] == START - entry + (payout if i % 2 == 1 else 0)
        assert sum(coins.values()) == 6 * (START - entry) + 3 * payout <= 6 * START  # never more than the pot
        wins = [e for e in db.coin_ledger.docs if e["reason"] == "stake_win"]
        assert sorted(e["user_id"] for e in wins) == ["p1", "p3", "p5"] and {e["amount"] for e in wins} == {payout}
        for e in wins:  # balance and coin history agree
            assert e["balance_after"] == users(db)[e["user_id"]]["coins"]

    run(case())


@pytest.mark.parametrize("tier", list(APPROVED))
def test_a_forfeit_returns_the_teammates_entries_and_shares_the_exiting_players_entry(tier):
    async def case():
        entry, _, _, win, teammate, kept = APPROVED[tier]
        db = make_db(make_game(table=tier), tier=tier)
        await exit_by("p2")(db)  # seat 2 (team 0) exits: team 1 wins
        plan = db.games.docs[0]["settlement"]
        assert (plan["status"], plan["outcome"], plan["forfeit"], plan["winner_team"]) == ("complete", "winner", True, 1)
        assert plan["coins"]["paid_out"] == 3 * win + 2 * teammate and plan["coins"]["table_keeps"] == kept
        coins = facts(db)["coins"]
        assert coins["p2"] == START - entry  # the exiting player loses their entry
        assert coins["p0"] == coins["p4"] == START - entry + teammate == START  # teammates get theirs back
        assert coins["p1"] == coins["p3"] == coins["p5"] == START - entry + win
        assert 6 * START - sum(coins.values()) == kept  # no table fee: only the remainder is kept

    run(case())


# ---------------- XP, statistics and medals ----------------
@pytest.mark.parametrize("target,scores", [(30, (0, 25)), (54, (10, 58))])
def test_a_completed_match_gives_150_xp_to_winners_and_100_to_losers_whatever_the_target(target, scores):
    async def case():
        db = make_db(make_game(table=None, target=target, scores=scores))
        await finish(db)
        f = facts(db)
        for i, uid in enumerate(SIX):
            won = i % 2 == 1
            assert f["xp"][uid] == (150 if won else 100)
            assert f["bidding"][uid]["stats"] == {"games_played": 1, "wins": int(won), "losses": int(not won),
                                                  "forfeit_wins": 0, "forfeit_losses": 0}
            assert f["dehla_pakad"][uid] == {"games_played": 0, "wins": 0, "losses": 0}  # never touched
        # Round 1 (bid 7, team 1) and the final round (bid 6, team 1): +3 +2 and -3 -2, from 50.
        assert f["medals"] == {u: 55 if i % 2 else 45 for i, u in enumerate(SIX)}
        assert db.matches.docs[0]["competitive"] is True and db.matches.docs[0]["practice"] is False

    run(case())


def test_a_forfeit_gives_150_xp_and_a_win_to_each_winner_and_nothing_but_a_loss_to_the_other_team():
    async def case():
        db = make_db(make_game(table=None))
        await exit_by("p2")(db)
        f = facts(db)
        for i, uid in enumerate(SIX):
            won = i % 2 == 1
            assert f["xp"][uid] == (150 if won else 0)
            stats = f["bidding"][uid]["stats"]
            assert (stats["wins"], stats["losses"], stats["forfeit_wins"], stats["forfeit_losses"]) == (
                (1, 0, 1, 0) if won else (0, 1, 0, 1))
        # Round 1's medals stay (+3 / -3); the unfinished round changes none.
        assert f["medals"] == {u: 53 if i % 2 else 47 for i, u in enumerate(SIX)}
        assert [r["round"] for r in db.games.docs[0]["medal_rounds"]] == [1]

    run(case())


@pytest.mark.parametrize("bid,medals", [(5, 1), (6, 2), (7, 3), (8, 4)])
def test_round_medals_follow_the_winning_bid_for_all_three_players_of_each_team(bid, medals):
    game = make_game(table=None)
    breakdown = bidding_round_breakdown(game, round_result(2, bid, 0, hath=bid == 8))
    assert [(p["seat"], p["requested"]) for p in breakdown["players"]] == [
        (seat, medals if seat % 2 == 0 else -medals) for seat in range(6)]  # Hath Band: also the two sitting out


def test_a_medal_balance_never_goes_below_zero():
    async def case():
        game = make_game(table=None)
        db = make_db(game, users=[make_user(u, charged=False, medals=2 if u == "p0" else 50) for u in SIX])
        breakdown = bidding_round_breakdown(game, round_result(2, 8, 1, hath=True))
        await Medals(db, env=ENV).award_round(game, breakdown)
        assert users(db)["p0"]["medals"] == 0 and breakdown["players"][0]["change"] == -2
        assert users(db)["p1"]["medals"] == 54

    run(case())


def test_a_practice_match_with_a_bot_gives_no_xp_medals_statistics_or_rankings_but_is_in_history():
    async def case():
        db = make_db(make_game(table=None, bots=(4,)))
        await finish(db)
        plan = db.games.docs[0]["settlement"]
        assert plan["status"] == "complete" and (plan["profiles"], plan["practice"]) == (False, True)
        f = facts(db)
        assert all(xp is None for xp in f["xp"].values()) and all(m == 50 for m in f["medals"].values())
        assert all(b == {} for b in f["bidding"].values()) and f["awards"] == []
        row = db.matches.docs[0]
        assert (row["practice"], row["competitive"], row["game_type"]) == (True, False, BIDDING)

    run(case())


def test_bots_are_refused_at_coin_tables_and_public_tables(monkeypatch):
    monkeypatch.setenv("BIDDING_DEV_COMPETITIVE", "true")  # even where coin tables and matchmaking are open

    async def case():
        db = Database({"users": [make_user(u) for u in SIX]})
        service = base.make_service(db, live=False)
        room = {"code": "BID001", "game_type": BIDDING, "seats": SIX[:5] + ["bot_5"], "target": 30, "dealer_seat": 0,
                "bots": {"bot_5": {"username": "Bot 5"}}, "is_public": False}
        with pytest.raises(GameError):
            await service.create({**room, "stake_tier": "chai"}, stake=stake("chai"), game_id="g9")
        with pytest.raises(GameError):
            await service.create({**room, "is_public": True})
        assert db.games.docs == []

    run(case())


# ---------------- statistics, streaks and achievements ----------------
def test_streaks_and_achievements_are_counted_from_bidding_matches_only():
    user = {"stats": {"games_played": 40, "wins": 30, "losses": 10}, "progression": {"xp": 3000}}
    unlocked = []
    for n in range(10):
        update = bidding_profile_update(user, game_id=f"g{n}", team=0, winner_team=0, forfeit=False,
                                        finished_at=f"2026-12-02T10:{n:02d}:00Z")
        user = {**user, "game_stats": {"bidding": update["game_stats"]}, "progression": {"xp": update["xp"]}}
        unlocked.append(sorted(update["game_stats"]["achievement_unlocks"]))
    assert user["progression"]["xp"] == 3000 + 10 * 150
    assert unlocked[0] == ["first_victory"] and "winning_streak" in unlocked[4] and "unstoppable" in unlocked[9]
    assert "getting_started" in unlocked[9] and "team_player" not in unlocked[9]
    view = bidding_view(user)
    assert (view["current_win_streak"], view["best_win_streak"], view["stats"]["win_rate"]) == (10, 10, 100)
    # A forfeit loss (also for the player who exits) ends the streak and gives no XP.
    update = bidding_profile_update(user, game_id="g10", team=1, winner_team=0, forfeit=True, finished_at="2026-12-02T11:00:00Z")
    assert update["game_stats"]["progression"]["current_win_streak"] == 0 and update["xp_gained"] == 0
    assert update["game_stats"]["progression"]["best_win_streak"] == 10
    assert user["stats"] == {"games_played": 40, "wins": 30, "losses": 10}  # Dehla Pakad's never change


def test_xp_derived_from_older_dehla_pakad_matches_is_kept_when_bidding_adds_xp():
    user = {"stats": {"games_played": 4, "wins": 2, "losses": 2}, "progression": {}}  # derived: 4*100 + 2*50
    update = bidding_profile_update(user, game_id="g1", team=0, winner_team=1, forfeit=False, finished_at="t")
    assert (update["xp"], update["xp_gained"]) == (600, 100)


# ---------------- crash safety ----------------
FINAL_WRITES, FINAL_DB = run(base.count_writes(make_db(make_game()).snapshot(), finish))
EXIT_WRITES, EXIT_DB = run(base.count_writes(make_db(make_game()).snapshot(), exit_by("p2")))


@pytest.mark.parametrize("when", ["before", "after"])
@pytest.mark.parametrize("number", range(len(FINAL_WRITES)))
def test_a_stop_at_any_write_of_the_final_card_settles_a_bidding_table_exactly_once(number, when):
    async def case():
        now = [T0]
        db = await base.restart(await base.stopped(make_db(make_game()).snapshot(), finish, number, when), now)
        if db.games.docs[0]["status"] == "active":  # nothing was stored: the card can be played again
            await finish(db, now)
            db = await base.restart(db.snapshot(), now)
        assert facts(db) == facts(FINAL_DB)
        assert facts(db)["game"] == ("finished", 1, "winner", "complete", [])

    run(case())


@pytest.mark.parametrize("when", ["before", "after"])
@pytest.mark.parametrize("number", range(len(EXIT_WRITES)))
def test_a_stop_at_any_write_of_a_bidding_forfeit_settles_exactly_once(number, when):
    async def case():
        now = [T0]
        db = await base.restart(await base.stopped(make_db(make_game()).snapshot(), exit_by("p2"), number, when), now)
        if db.games.docs[0]["status"] == "active":
            await exit_by("p2")(db, now)
            db = await base.restart(db.snapshot(), now)
        assert facts(db) == facts(EXIT_DB)
        assert facts(db)["coins"]["p1"] == START - 100 + 133

    run(case())


def test_repeated_settlement_and_recovery_never_pay_twice():
    async def case():
        now = [T0]
        db = make_db(make_game())
        await finish(db, now)
        before = facts(db)
        service = base.make_service(db, now, live=False)
        db.games.docs[0]["settlement"]["status"] = "pending"  # as if the completion was lost: everything again
        await service.settlements.process("g1", force=True)
        await service.settlements.recover_due()
        assert facts(db) == before

    run(case())


def test_a_plan_whose_amounts_do_not_add_up_is_held_for_review_and_pays_nobody():
    async def case():
        now = [T0]
        snapshot = make_db(make_game()).snapshot()
        commit = next(i for i, label in enumerate(FINAL_WRITES) if label == "games.update_one")
        stopped = await base.stopped(snapshot, finish, commit, "after")  # the plan is stored, nothing paid
        game = stopped["games"][0]
        assert game["settlement"]["status"] == "pending"
        game["settlement"]["players"][1]["coin_amount"] = 600  # more than the plan allows
        db = await base.restart(stopped, now)
        plan = db.games.docs[0]["settlement"]
        assert plan["status"] == "needs_review" and "invalid_amounts" in plan["review"]
        assert facts(db)["coins"] == {u: START - 100 for u in SIX}

    run(case())


# ---------------- Dehla Pakad compatibility ----------------
def test_dehla_pakad_plans_are_unchanged_and_older_plans_still_settle():
    async def case():
        game = base.make_game()
        game["state"]["winner_team"] = 1
        plan = build_settlement(game, "winner", T0)
        assert (plan["game_type"], plan["forfeit"], plan["practice"], plan["profiles"]) == (DEFAULT_GAME_TYPE, False, False, True)
        assert [p["coin_amount"] for p in plan["players"]] == [0, base.stake()["payout"], 0, base.stake()["payout"]]
        # A plan stored by Phase 3 (without the new fields) settles exactly as before.
        now = [T0]
        commit = base.FINAL_WRITES.index("games.update_one")
        stopped = await base.stopped(base.make_db(base.make_game()).snapshot(), base.finish, commit, "after")
        for key in ("forfeit", "coins", "practice"):
            stopped["games"][0]["settlement"].pop(key, None)
        db = await base.restart(stopped, now)
        assert base.facts(db) == base.facts(base.FINAL_DB)

    run(case())


# ---------------- coin-table access ----------------
@pytest.fixture
def local(monkeypatch):
    monkeypatch.setattr(server, "ENV", "preview")
    monkeypatch.setenv("BIDDING_DEV_ROOMS", "true")
    monkeypatch.setenv("BIDDING_DEV_COMPETITIVE", "true")
    monkeypatch.delenv("BIDDING_ENABLED", raising=False)
    db = Database({"users": [make_user("rich", coins=50000, charged=False), make_user("poor", coins=50, charged=False)]})
    monkeypatch.setattr(server, "db", db)
    monkeypatch.setattr(server, "wallet", Wallet(db, env=ENV))
    return db


def member(uid, xp):
    return {"user_id": uid, "stats": {}, "progression": {"xp": xp}}


def test_bidding_coin_tables_check_the_level_and_the_balance_on_the_server(local):
    assert run(server._require_stake_seat(member("rich", 2500), "royal", BIDDING))["payout"] == 4500  # level 6
    with pytest.raises(server.HTTPException) as level:
        run(server._require_stake_seat(member("rich", 0), "city", BIDDING))
    assert level.value.status_code == 403
    with pytest.raises(server.HTTPException) as coins:
        run(server._require_stake_seat(member("poor", 0), "chai", BIDDING))
    assert coins.value.status_code == 409


def test_competitive_bidding_is_open_only_through_the_local_development_switch(monkeypatch):
    monkeypatch.delenv("BIDDING_ENABLED", raising=False)
    monkeypatch.delenv("BIDDING_DEV_COMPETITIVE", raising=False)
    assert not game_types.can_start(BIDDING, is_public=False, stake="chai", env="preview")
    assert not game_types.matchmaking_open(BIDDING, "preview")
    monkeypatch.setenv("BIDDING_DEV_COMPETITIVE", "true")
    assert game_types.can_start(BIDDING, is_public=True, stake="chai", env="preview")
    assert game_types.matchmaking_open(BIDDING, "preview")
    for env in ("live", None):  # never on the live site, or when the environment is unknown
        assert not game_types.can_start(BIDDING, is_public=False, stake="chai", env=env)
        assert not game_types.matchmaking_open(BIDDING, env)


# ---------------- rankings ----------------
@pytest.fixture
def board(monkeypatch):
    db = Database()
    rows = [("ann", 300, 5, 2, 3), ("bob", 300, 3, 4, 9), ("cat", 300, 7, 0, 0), ("dan", 120, 9, 4, 4),
            ("eve", 120, 9, 4, 5), ("fay", 50, 0, 0, 0)]
    for uid, medals, dp_wins, bid_wins, bid_played in rows:
        doc = {"user_id": uid, "env": server.ENV, "username": uid, "medals": medals,
               "stats": {"wins": dp_wins, "games_played": 20}}
        if bid_played:
            doc["game_stats"] = {"bidding": {"stats": {"wins": bid_wins, "games_played": bid_played, "losses": bid_played - bid_wins}}}
        db.users.docs.append(doc)
    monkeypatch.setattr(server, "db", db)
    monkeypatch.setattr(server, "medals", Medals(db, env=server.ENV))
    return db


def test_the_bidding_leaderboard_ranks_by_bidding_wins_then_fewer_bidding_matches(board):
    rows = run(server.leaderboard("bidding", member={"user_id": "ann"}))
    assert [(r["username"], r["rank"], r["bidding"]["wins"], r["bidding"]["games_played"]) for r in rows] == [
        ("dan", 1, 4, 4), ("eve", 2, 4, 5), ("bob", 3, 4, 9), ("ann", 4, 2, 3)]
    assert "cat" not in {r["username"] for r in rows}  # no Bidding matches


def test_the_dehla_pakad_leaderboard_still_counts_only_dehla_pakad_wins(board):
    rows = run(server.leaderboard("wins", member={"user_id": "ann"}))
    assert [r["username"] for r in rows][:2] == ["dan", "eve"] and rows[0]["stats"]["wins"] == 9


def test_the_overall_medal_ranking_breaks_ties_by_wins_in_both_games_then_by_account(board):
    out = run(server.leaderboard("medals", member={"user_id": "ann"}))
    # 300 medals: bob 3+4=7, cat 7+0=7, ann 5+2=7 -> all tied on wins, so by account: ann, bob, cat.
    # 120 medals: dan 9+4=13, eve 9+4=13 -> by account.
    assert [r["username"] for r in out["rows"]] == ["ann", "bob", "cat", "dan", "eve", "fay"]
    board.users.docs[1]["game_stats"]["bidding"]["stats"]["wins"] = 5  # bob: 3 + 5 = 8 wins
    out = run(server.leaderboard("medals", member={"user_id": "cat"}))
    assert [r["username"] for r in out["rows"]][:3] == ["bob", "ann", "cat"]
    assert out["me"]["rank"] == 3
    assert {r["username"]: r["all_wins"] for r in out["rows"]}["bob"] == 8  # shown with the row



# ---------------- what the table shows ----------------
@pytest.mark.parametrize("tier", list(APPROVED))
def test_the_table_states_the_forfeit_terms_before_a_player_leaves(tier):
    entry, _, _, winner, teammate, table = APPROVED[tier]
    game = make_game(table=tier)
    service = base.make_service(make_db(game, tier=tier), [T0])
    view = service.view_for(game, "p0")
    assert view["forfeit_terms"] == {"entry": entry, "winner": winner, "teammate": teammate, "exiting": 0, "table": table}
    assert view["my_rewards"] is None  # no result yet
    free = make_game(table=None)
    assert base.make_service(make_db(free), [T0]).view_for(free, "p0")["forfeit_terms"] is None


def test_the_finished_match_shows_each_player_their_own_rewards():
    db = make_db(make_game(table="city"), tier="city")
    run(finish(db))
    game = db.games.docs[0]
    service = base.make_service(db, [T0])
    won, lost = service.view_for(game, "p1")["my_rewards"], service.view_for(game, "p0")["my_rewards"]
    assert (won["won"], won["coins"], won["entry"], won["xp"], won["settled"]) == (True, 900, 500, 150, True)
    assert (lost["won"], lost["coins"], lost["xp"]) == (False, 0, 100)
