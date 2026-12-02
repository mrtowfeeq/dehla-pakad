"""READ-ONLY report on match settlements. It only reads, and prints totals only (no players, ids or secrets).

    python settlement_audit.py <path to backend.env>

Running it on production, looking at single matches and repairing anything each need their own approval.

* ``settlements``: matches settled by the current version, by status, and players whose coin history is
  still waiting to be written. Anything pending, waiting or in review blocks a rollback (exit code 3).
* ``settlements_by_game``: the same statuses for each game (a plan without a game type is Dehla Pakad), so
  a Bidding settlement that is pending or in review is visible on its own.
* ``older_finished`` / ``older_cancelled``: stake matches that ended under an older version (no settlement):
    paid         everybody who was owed coins got them, and nobody else did
    unpaid       proven: nobody got anything (see below)
    partly_paid  proven: some got them and some did not
    conflicting  somebody has an outcome they should not have
    unknown      it cannot be proven either way
* ``older_without_history``: finished matches without a history row. The next start handles them.
* ``older_paid_without_coin_history``: outcomes that were applied but have no coin-history entry.

An older payment is only PROVEN missing while the player's key list was never shortened, i.e. holds fewer than
200 keys, and the entry itself is proven. Round wins that older versions may have counted twice cannot be
recognised from the stored data and are not reported. Matches that are ending while this runs can move between
the totals: run it when no match is active.
"""

import asyncio
import json
import sys
from collections import Counter

from dotenv import dotenv_values
from motor.motor_asyncio import AsyncIOMotorClient

from durable import durable
from env_scope import scoped_query
from game_types import DEFAULT_GAME_TYPE, GAMES
from wallet import STAKE_REASONS, Wallet

STATUSES = ("pending", "needs_review", "complete")
VERDICTS = ("paid", "unpaid", "partly_paid", "conflicting", "unknown")


def expected_actions(game):
    """{user id: "win" | "refund" | None} of an older stake match, or None if its result is not usable."""
    humans = [p for p in game.get("players") or [] if not p.get("is_bot")]
    if len(humans) != 4:
        return None
    if game["status"] == "cancelled":
        if game.get("cancelled_by") not in [p["user_id"] for p in humans]:
            return None
        return {p["user_id"]: None if p["user_id"] == game["cancelled_by"] else "refund" for p in humans}
    winner = (game.get("state") or {}).get("winner_team")
    if winner in (0, 1):
        return {p["user_id"]: "win" if p.get("team") == winner else None for p in humans}
    return {p["user_id"]: "refund" for p in humans}


async def classify(wallet, game):
    """(verdict, number of applied outcomes without a coin-history entry)."""
    expected, ref = expected_actions(game), (game.get("stake") or {}).get("ref")
    if expected is None or not ref:
        return "unknown", 0
    given, absent, unlisted, conflicting, proven = 0, 0, 0, False, True
    for uid, action in expected.items():
        evidence = await wallet.stake_evidence(uid, ref)
        proven = proven and evidence["entry"] and evidence["complete"]
        for outcome, reason in STAKE_REASONS.items():
            if evidence[outcome]:
                conflicting = conflicting or outcome != action
                unlisted += await wallet.ledger_entry(uid, f"{reason}:{ref}") is None
        if action:
            given += bool(evidence[action])
            absent += not evidence[action]
    if conflicting:
        return "conflicting", unlisted
    if not absent:
        return "paid", unlisted
    if not proven:
        return "unknown", unlisted
    return ("partly_paid" if given else "unpaid"), unlisted


async def audit(db, env):
    games, matches, users = durable(db.games), durable(db.matches), durable(db.users)
    wallet = Wallet(db, env=env)
    report = {
        "environment": env,
        "settlements": {s: await games.count_documents(scoped_query({"settlement.status": s}, env)) for s in STATUSES},
        "older_without_history": 0, "older_paid_without_coin_history": 0, "unreadable_matches": 0,
    }
    report["settlements_by_game"] = {
        game: {s: await games.count_documents(scoped_query({"settlement.status": s, "settlement.game_type": (
            {"$in": [None, game]} if game == DEFAULT_GAME_TYPE else game)}, env)) for s in STATUSES}
        for game in GAMES}
    report["settlements"]["players_with_waiting_coin_history"] = await users.count_documents(
        scoped_query({"wallet_outbox.key": {"$exists": True}}, env))
    for status in ("finished", "cancelled"):
        verdicts = Counter({v: 0 for v in VERDICTS})
        cursor = games.find(scoped_query({"status": status, "settlement": {"$exists": False}}, env), {
            "_id": 0, "id": 1, "status": 1, "cancelled_by": 1, "stake": 1, "state.winner_team": 1,
            "players.user_id": 1, "players.team": 1, "players.is_bot": 1})
        async for game in cursor:
            try:
                if status == "finished" and not await matches.find_one(
                        scoped_query({"game_id": game["id"]}, env), {"_id": 0, "game_id": 1}):
                    report["older_without_history"] += 1
                if game.get("stake"):
                    verdict, unlisted = await classify(wallet, game)
                    verdicts[verdict] += 1
                    report["older_paid_without_coin_history"] += unlisted
            except (KeyError, TypeError, AttributeError):
                report["unreadable_matches"] += 1
        report[f"older_{status}"] = dict(verdicts)
    return report


def blocks_rollback(report):
    s = report["settlements"]
    return bool(s["pending"] or s["needs_review"] or s["players_with_waiting_coin_history"])


async def _run(config):
    env = "live" if str(config.get("CLERK_PUBLISHABLE_KEY", "")).startswith("pk_live_") else "preview"
    client = AsyncIOMotorClient(config["MONGO_URL"], appname="dehla-pakad-settlement-audit",
                                serverSelectionTimeoutMS=10000, socketTimeoutMS=30000)
    try:
        return await audit(client[config["DB_NAME"]], env)
    finally:
        client.close()


def main(args):
    if len(args) != 1:
        print("usage: settlement_audit.py <path to backend.env>", file=sys.stderr)
        return 2
    try:
        report = asyncio.run(_run(dotenv_values(args[0], interpolate=False)))
    except Exception as exc:  # never print the text: it can contain the connection string
        print(f"the audit could not be completed: {type(exc).__name__}", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2))
    return 3 if blocks_rollback(report) else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
