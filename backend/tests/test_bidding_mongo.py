"""Bidding settlement on a REAL MongoDB replica set (docs/bidding-rules.md v1.1, sections 10-11): six-player
entries, normal and forfeit settlement, coin conservation, crash recovery of a real process killed at every
write, round medals, XP, statistics and achievements, the leaderboards' real queries, and the audit.

Like tests/test_settlement_mongo.py (whose guards and helpers it reuses), it is skipped unless
SETTLEMENT_TEST_MONGO_URL points to a replica set on THIS computer, uses only synthetic data in its own new
databases, and deletes only those. It must pass before Bidding is released.
"""
import asyncio
import os
import sys
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_settlement_mongo as real  # noqa: E402  (skips this module too without a local replica set)
import test_bidding_rewards as rewards  # noqa: E402
import test_settlement as base  # noqa: E402
import server  # noqa: E402
from game_types import BIDDING, DEFAULT_GAME_TYPE  # noqa: E402
from medals import Medals  # noqa: E402
from settlement_audit import audit, blocks_rollback  # noqa: E402
from wallet import STAKE_TIERS, Wallet  # noqa: E402

AS_SCRIPT = __name__ == "__main__"
SIX = rewards.SIX


def data(table="city"):
    return rewards.make_db(rewards.make_game(table=table), tier=table).snapshot()


async def play(db, action, now):
    """The deciding card ("final") or the exit of p0 ("exit"), from a backend that was just started."""
    service = base.make_service(db, now, live=False)
    await service.load_active()
    if "g1" in service.games:
        if action == "exit":
            await service.cancel("g1", "p0")
        else:
            service.games["g1"]["turn_deadline"] = None
            await service.handle("p1", {"game_id": "g1", "action": "play", "card": "AS"})
    await service.settlements.recover_due()
    await service.drain_background_tasks()
    for task in service._resync_tasks.values():
        task.cancel()


def child(name, action, number=0, when="before"):
    environment = {**os.environ, "SETTLEMENT_TEST_MONGO_URL": real.URL}
    return real.subprocess.Popen([sys.executable, "-B", __file__, real.URL, name, action, str(number), when],
                                 stdout=real.subprocess.DEVNULL, stderr=real.subprocess.PIPE, env=environment)


def expected(action, table="city"):
    db = rewards.make_db(rewards.make_game(table=table), tier=table)
    asyncio.run(rewards.finish(db) if action == "final" else rewards.exit_by("p0")(db))
    return rewards.facts(db)


def conserved(saved, table="city"):
    """Coins after settlement plus what the table keeps equal the coins before the entries were taken."""
    entry = STAKE_TIERS[table]["entry"]
    plan = saved.games.docs[0]["settlement"]
    assert plan["coins"]["pot"] == 6 * entry and plan["coins"]["paid_out"] <= plan["coins"]["pot"]
    total = sum(d["coins"] for d in saved.users.docs)
    return total + plan["coins"]["table_keeps"] == 6 * rewards.START


# ---------- tests ----------

@pytest.mark.parametrize("action", ["final", "exit"])
def test_a_bidding_match_settles_once_with_every_reward_and_conserves_coins(action):
    want = expected(action)

    async def work(client, db):
        assert not await real.wait_for(child(db.name, action))
        await real.recover(db, [base.T0])
        saved = await real.read(db)
        assert rewards.facts(saved) == want and conserved(saved)
        plan = saved.games.docs[0]["settlement"]
        assert plan["status"] == "complete" and plan["game_type"] == BIDDING and plan["forfeit"] is (action == "exit")
        users = rewards.users(saved)
        if action == "final":  # 900 to each of the three winners, nothing to the losers (City Table, 10% fee)
            assert [users[u]["coins"] - (rewards.START - 500) for u in SIX] == [0, 900, 0, 900, 0, 900]
            assert [users[u]["progression"]["xp"] for u in SIX] == [100, 150, 100, 150, 100, 150]
        else:  # p0 exits: p2, p4 refunded 500; each winner 666; the table keeps 2
            assert [users[u]["coins"] - (rewards.START - 500) for u in SIX] == [0, 666, 500, 666, 500, 666]
            assert [users[u]["progression"]["xp"] for u in SIX] == [0, 150, 0, 150, 0, 150]
        stats = {u: users[u]["game_stats"]["bidding"]["stats"] for u in SIX}
        assert all(stats[u]["games_played"] == 1 for u in SIX)
        assert [stats[u]["wins"] for u in SIX] == [0, 1, 0, 1, 0, 1]
        assert all(users[u]["stats"]["games_played"] == 0 for u in SIX)  # Dehla Pakad's untouched
        assert "first_victory" in users["p1"]["game_stats"]["bidding"]["achievement_unlocks"]
        # Round medals: the earlier round (bid 7, team 1) +-3, and in a completed match the last (bid 6) +-2.
        medal_change = 5 if action == "final" else 3
        assert [users[u]["medals"] - 50 for u in SIX] == [-medal_change, medal_change] * 3
        assert len(saved.matches.docs) == 1
        await real.recover(db, [base.T0 + 10 ** 6])  # settling again changes nothing
        assert rewards.facts(await real.read(db)) == want

    real.with_database(data(), work)


@pytest.mark.parametrize("action", ["final", "exit"])
def test_a_real_process_killed_at_every_write_settles_a_bidding_match_exactly_once(action):
    want = expected(action)
    for when in ("before", "after"):
        for number in range(1, 400):
            async def work(client, db, number=number, when=when):
                killed = await real.wait_for(child(db.name, action, number, when))
                now = [base.T0]
                await real.recover(db, now)
                saved = await real.read(db)
                if saved.games.docs[0]["status"] == "active":
                    await play(db, action, now)
                    await real.recover(db, now)
                    saved = await real.read(db)
                assert rewards.facts(saved) == want, (when, number)
                assert conserved(saved), (when, number)
                return killed
            if not real.with_database(data(), work):
                assert number > 10
                break
        else:
            raise AssertionError("the flow never finished")


def test_separate_processes_that_disagree_store_and_settle_one_bidding_result():
    wanted = [expected("final"), expected("exit")]

    async def work(client, db):
        processes = [child(db.name, a) for a in ("final", "exit", "final", "exit")]
        for process in processes:
            assert not await real.wait_for(process)
        await real.recover(db, [base.T0 + 10 ** 6])
        saved = await real.read(db)
        assert rewards.facts(saved) in wanted and conserved(saved)

    for _ in range(3):
        real.with_database(data(), work)


def test_six_entries_are_taken_exactly_once_and_a_game_and_its_refund_never_both_exist(monkeypatch):
    monkeypatch.setenv("BIDDING_ENABLED", "true")
    room = {"env": rewards.ENV, "code": "ROOM01", "game_type": BIDDING, "is_public": False, "host_id": "p0",
            "status": "starting", "target": 30, "dealer_seat": 0, "seats": list(SIX), "bots": {},
            "ready": {u: True for u in SIX}, "stake_tier": "royal"}

    async def work(client, db):
        wallet = Wallet(db, env=rewards.ENV)
        for i in range(10):
            gid, stake = f"start-{i}", {**rewards.stake("royal"), "ref": f"REF-{i}"}
            # Three backends race to take the same six entries for the same start.
            await asyncio.gather(*[Wallet(db, env=rewards.ENV).collect_entries(SIX, "royal", stake["ref"], game_id=gid,
                                                                                 entry=2500) for _ in range(3)],
                                 return_exceptions=True)
            await wallet.flush_all()
            created, voided = await asyncio.gather(
                base.make_service(db, live=False).create(room, stake=stake, game_id=gid),
                base.make_service(db, live=False).void_start(gid, "ROOM01", stake, SIX, BIDDING),
                return_exceptions=True)
            docs = await db.games.find({"id": gid}).to_list(None)
            assert len(docs) == 1 and docs[0]["game_type"] == BIDDING
            if docs[0]["status"] == "void":
                assert voided is None or voided["id"] == gid
            else:
                assert created["id"] == gid and len(created["players"]) == 6
        saved = await real.read(db)
        for uid in SIX:
            rows = [e for e in saved.coin_ledger.docs if e["user_id"] == uid and e["key"].startswith("stake_entry:")]
            assert len(rows) == 10 and all(e["amount"] == -2500 for e in rows)  # one entry per start, never two
        voids = sum(d["status"] == "void" for d in saved.games.docs)
        await base.make_service(db, live=False).settlements.recover_due()
        await wallet.flush_all()
        saved = await real.read(db)
        # Every void start refunds its six entries once; a created game keeps them in the pot.
        assert all(d["coins"] == 50000 - 2500 * (10 - voids) for d in saved.users.docs)

    users = [rewards.make_user(u, "royal", charged=False, coins=50000) for u in SIX]
    real.with_database({"users": users}, work)


def test_the_leaderboards_rank_correctly_with_real_mongodb_queries(monkeypatch):
    rows = [("ann", 300, 5, 2, 3), ("bob", 300, 3, 4, 9), ("cat", 300, 7, 0, 0), ("dan", 120, 9, 4, 4),
            ("eve", 120, 9, 4, 5), ("fay", 50, 0, 0, 0), ("gus", 300, None, 9, 9)]
    users = []
    for uid, medals, dp_wins, bid_wins, bid_played in rows:
        doc = {"user_id": uid, "env": server.ENV, "username": uid, "medals": medals}
        if dp_wins is not None:  # gus has never played Dehla Pakad
            doc["stats"] = {"wins": dp_wins, "games_played": 20}
        if bid_played:
            doc["game_stats"] = {"bidding": {"stats": {"wins": bid_wins, "games_played": bid_played,
                                                       "losses": bid_played - bid_wins}}}
        users.append(doc)

    async def work(client, db):
        monkeypatch.setattr(server, "db", db)
        monkeypatch.setattr(server, "medals", Medals(db, env=server.ENV))
        overall = await server.leaderboard("medals", member={"user_id": "cat"})
        # 300 medals: gus 0+9=9, then ann 5+2, bob 3+4, cat 7+0 (all 7: by account); 120: dan, eve; 50: fay.
        assert [r["username"] for r in overall["rows"]] == ["gus", "ann", "bob", "cat", "dan", "eve", "fay"]
        assert [r["all_wins"] for r in overall["rows"]] == [9, 7, 7, 7, 13, 13, 0]
        assert overall["me"]["rank"] == 4 and overall["total"] == 7
        page = await server.leaderboard("medals", page=2, page_size=5, member={"user_id": "fay"})  # 5 is the minimum
        assert [(r["username"], r["rank"]) for r in page["rows"]] == [("eve", 6), ("fay", 7)]
        assert page["me"] == {**page["me"], "rank": 7, "page": 2} and page["pages"] == 2
        bidding = await server.leaderboard("bidding", member={"user_id": "ann"})
        assert [(r["username"], r["rank"]) for r in bidding] == [("gus", 1), ("dan", 2), ("eve", 3), ("bob", 4), ("ann", 5)]
        dehla = await server.leaderboard("wins", member={"user_id": "ann"})
        assert [r["username"] for r in dehla][:3] == ["dan", "eve", "cat"]

    real.with_database({"users": users}, work)


def test_the_audit_counts_each_game_and_blocks_a_rollback_while_a_bidding_settlement_is_unfinished():
    dehla = base.make_db(base.make_game())
    asyncio.run(base.finish(dehla, card="AD"))
    dehla_game = {**dehla.games.docs[0], "id": "dp-1"}  # an older-style plan: no game type stored
    dehla_game["settlement"] = {k: v for k, v in dehla_game["settlement"].items() if k != "game_type"}

    async def work(client, db):
        await db.games.insert_one(dict(dehla_game))
        assert await real.wait_for(child(db.name, "final", 30, "after"))  # killed in the middle of settling
        report = await audit(db, rewards.ENV)
        assert report["settlements_by_game"][BIDDING]["pending"] == 1 and blocks_rollback(report)
        assert report["settlements_by_game"][DEFAULT_GAME_TYPE]["complete"] == 1
        await real.recover(db, [base.T0])
        report = await audit(db, rewards.ENV)
        assert report["settlements_by_game"][BIDDING]["complete"] == 1 and not blocks_rollback(report)
        assert report["settlements_by_game"][DEFAULT_GAME_TYPE]["complete"] == 1
        assert report["settlements"]["complete"] == 2 and report["unreadable_matches"] == 0

    real.with_database(data(), work)


async def run_child(name, action, number, when):
    if not name.startswith(real.PREFIX):
        raise RuntimeError("not a test database")
    checker = real.connect()
    await real.check_replica_set(checker)
    checker.close()
    client = real.connect(real.KillAt(number, when)) if number else real.connect()
    await play(client[name], action, [base.T0])
    client.close()


if AS_SCRIPT:
    asyncio.run(run_child(sys.argv[2], sys.argv[3], int(sys.argv[4]), sys.argv[5]))
