"""The settlement audit only reads, stays in its environment, prints totals only and never guesses."""
import asyncio
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import settlement_audit  # noqa: E402
from fake_mongo import Database  # noqa: E402
from wallet import KEY_HISTORY  # noqa: E402

UIDS = ["secret-u0", "secret-u1", "secret-u2", "secret-u3"]
REF = "SECRETROOM-ref"
ENV = "preview"


def run(coro):
    return asyncio.run(coro)


def user(uid, *outcomes, entry=True, filler=0, env=ENV, **extra):
    keys = ["starting_coins:start", *([f"stake_entry:{REF}"] if entry else []),
            *(f"{o}:{REF}" for o in outcomes), *(f"daily:{i}" for i in range(filler))]
    return {"env": env, "user_id": uid, "coins": 900, "wallet_keys": keys, **extra}


def row(uid, reason, env=ENV):
    return {"env": env, "user_id": uid, "key": f"{reason}:{REF}", "reason": reason, "ref": REF, "amount": 1}


def game(status="finished", winner=0, env=ENV, **extra):
    return {"env": env, "id": "secret-game", "status": status, "stake": {"tier": "chai", "ref": REF},
            "state": {"winner_team": winner}, "players": [{"user_id": u, "team": i % 2} for i, u in enumerate(UIDS)],
            **({"cancelled_by": UIDS[0]} if status == "cancelled" else {}), **extra}


def make(users, *games, rows=(), history=True):
    db = Database({"users": users, "games": list(games), "coin_ledger": list(rows),
                   "matches": [{"env": ENV, "game_id": "secret-game"}] if history else []})

    def no_writes(when, label, payload):
        if when != "read":
            raise AssertionError(f"the audit tried to write: {label}")
    db.hook = no_writes
    return db


def players(winners=(), losers=(), **extra):
    return [user(u, *(winners if i % 2 == 0 else losers), **extra) for i, u in enumerate(UIDS)]


PAID_ROWS = [row(UIDS[0], "stake_win"), row(UIDS[2], "stake_win")]


@pytest.mark.parametrize("name,users,rows,verdict,unlisted", [
    ("paid", players(["stake_win"]), PAID_ROWS, "paid", 0),
    ("paid, keys dropped but coin history kept", players(), PAID_ROWS, "paid", 0),
    ("paid without coin history", players(["stake_win"]), [], "paid", 2),
    ("nothing paid", players(), [], "unpaid", 0),
    ("one of two paid", players(), PAID_ROWS[:1], "partly_paid", 0),
    ("a loser was paid", players(["stake_win"], ["stake_win"]), PAID_ROWS, "conflicting", 2),
    ("paid and refunded", players(["stake_win", "stake_refund"]), PAID_ROWS, "conflicting", 2),
    ("no proof of the entries", players(entry=False), [], "unknown", 0),
    ("199 keys", players(filler=KEY_HISTORY - 3), [], "unpaid", 0),
    ("200 keys", players(filler=KEY_HISTORY - 2), [], "unknown", 0),
    ("an account is missing", players()[:3], [], "unknown", 0),
])
def test_older_finished_matches_are_only_called_unpaid_when_it_is_proven(name, users, rows, verdict, unlisted):
    db = make(users, game(), rows=rows)
    before = db.snapshot()
    report = run(settlement_audit.audit(db, ENV))
    assert report["older_finished"] == {**dict.fromkeys(settlement_audit.VERDICTS, 0), verdict: 1}, name
    assert report["older_paid_without_coin_history"] == unlisted
    assert report["older_without_history"] == 0 and db.snapshot() == before
    assert "secret" not in json.dumps(report).lower()


@pytest.mark.parametrize("refunded,verdict", [((1, 2, 3), "paid"), ((1,), "partly_paid"), ((), "unpaid"), ((0, 1, 2, 3), "conflicting")])
def test_older_exits_expect_a_refund_for_everybody_except_the_player_who_left(refunded, verdict):
    db = make([user(u) for u in UIDS], game("cancelled"), rows=[row(UIDS[i], "stake_refund") for i in refunded])
    report = run(settlement_audit.audit(db, ENV))
    assert report["older_cancelled"][verdict] == 1 and sum(report["older_cancelled"].values()) == 1


def test_draws_unusable_results_and_free_matches():
    refunds = [row(u, "stake_refund") for u in UIDS]
    assert run(settlement_audit.audit(make(players(), game(winner=None), rows=refunds), ENV))["older_finished"]["paid"] == 1
    for broken in (game("cancelled", cancelled_by="somebody-else"), game(players=[]), game(stake={"tier": "chai"})):
        report = run(settlement_audit.audit(make(players(), broken), ENV))
        assert report[f"older_{broken['status']}"]["unknown"] == 1
    report = run(settlement_audit.audit(make(players(), game(stake=None), history=False), ENV))
    assert sum(report["older_finished"].values()) == 0 and report["older_without_history"] == 1
    report = run(settlement_audit.audit(make(players(), game(players=[{"team": 0}] * 4)), ENV))
    assert report["unreadable_matches"] == 1


def test_current_settlements_and_waiting_entries_block_a_rollback():
    def settled(gid, status):
        return game(id=gid, settlement={"status": status})
    report = run(settlement_audit.audit(make(players(), settled("a", "complete")), ENV))
    assert report["settlements"] == {"pending": 0, "needs_review": 0, "complete": 1, "players_with_waiting_coin_history": 0}
    assert sum(report["older_finished"].values()) == 0 and not settlement_audit.blocks_rollback(report)
    for status in ("pending", "needs_review"):
        assert settlement_audit.blocks_rollback(run(settlement_audit.audit(make(players(), settled("a", status)), ENV)))
    waiting = [user(UIDS[0], wallet_outbox=[{"key": "x"}]), user(UIDS[1], wallet_outbox=[])]
    report = run(settlement_audit.audit(make(waiting), ENV))
    assert report["settlements"]["players_with_waiting_coin_history"] == 1 and settlement_audit.blocks_rollback(report)


def test_the_other_environment_is_never_read_into_the_report():
    live = [user(u, env="live", wallet_outbox=[{"key": "x"}]) for u in UIDS]
    db = make(live, game(env="live"), {**game(env="live", id="b"), "settlement": {"status": "pending"}})
    report = run(settlement_audit.audit(db, ENV))
    assert not any(report["settlements"].values()) and sum(report["older_finished"].values()) == 0


def test_errors_never_show_the_connection_string(monkeypatch, capsys, tmp_path):
    env_file = tmp_path / "backend.env"
    env_file.write_text("MONGO_URL=mongodb://user:hunter2@host/\nDB_NAME=x\n")

    async def fail(config):
        raise RuntimeError(config["MONGO_URL"])
    monkeypatch.setattr(settlement_audit, "_run", fail)
    assert settlement_audit.main([str(env_file)]) == 2 and settlement_audit.main([]) == 2
    printed = capsys.readouterr()
    assert "RuntimeError" in printed.err and "hunter2" not in printed.err + printed.out


@pytest.mark.parametrize("pending,code", [(0, 0), (1, 3)])
def test_the_exit_code_says_whether_a_rollback_is_blocked(monkeypatch, capsys, tmp_path, pending, code):
    report = {"settlements": {"pending": pending, "needs_review": 0, "players_with_waiting_coin_history": 0}}

    async def result(config):
        return report
    monkeypatch.setattr(settlement_audit, "_run", result)
    assert settlement_audit.main([str(tmp_path / "none.env")]) == code
    assert json.loads(capsys.readouterr().out) == report
