"""Settlement of finished, exited and never-started matches: coins, stats, medals, history and the room.

How a match is settled
----------------------
1. The final state and ``games.settlement`` (who gets what) are stored in ONE update of the game document.
   Only one final result can ever be stored, and the plan's outcome, players and amounts never change.
   Nothing is paid, counted or awarded before that update. A match's history row does not mean that it is
   settled: only ``settlement.status == "complete"`` does.
2. ``process`` carries out the plan. Every step can be repeated. Each change to a player is one atomic update
   of their user document that also leaves a receipt under ``settlement_receipts.<game id>`` and only
   applies while that receipt is missing:

       entry    "stake_entry"                          coin    "stake_win" | "stake_refund" | "none"
       rounds   [numbers of counted round wins]        medals  {round: the change}
       profile  True                                   at      time of the last receipt

3. When every step succeeded, all of it is read back, and only then the settlement becomes ``complete``.
   It is never opened again. Receipts are removed at least RECEIPT_DAYS after that.

A failed or interrupted attempt leaves the settlement ``pending``. It is retried after a growing delay, and
right after a restart. Anything that cannot be decided safely becomes ``needs_review`` and is never paid
automatically. The lease only avoids repeated work; what prevents double payments are the receipts, so an
expired lease or a second process is harmless.

Matches finished by older versions have no settlement. One that already has a history row is never touched
(settlement_audit.py can report on them). See docs/settlement.md.
"""

import asyncio
import logging
import uuid
from datetime import datetime, timezone

from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from durable import durable
from game_types import DEFAULT_GAME_TYPE, definition, game_type_of, implemented_types
from env_scope import scoped_query
from medals import match_is_eligible, match_medal_summary
from progression import bidding_profile_update, history_metrics, late_streaks, match_profile_update
from wallet import forfeit_amounts, tier_view

log = logging.getLogger("dehla.settlement")

VERSION = 1
ATTEMPT_SECONDS = 30
LEASE_SECONDS = 90  # longer than one attempt, so a running attempt is not repeated
RETRY_SECONDS = (5, 15, 60, 300, 900)
RECOVERY_INTERVAL = 30
RECEIPT_DAYS = 7
CAS_ATTEMPTS = 20
STEPS = ("coins", "round_stats", "medals", "history", "profiles", "cancellation", "room")


class EarlierMatchPending(Exception):
    """A player's earlier match is still being settled: win streaks depend on the order."""


class NeedsReview(Exception):
    """A step that must not be decided automatically. ``codes`` are short and hold no player data."""

    def __init__(self, *codes):
        super().__init__(", ".join(codes))
        self.codes = codes


def iso(timestamp):
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat()


def stake_terms(stake, game_type=None):
    """The stake's saved amounts. Only stakes saved without them (older versions) use the current table."""
    if not stake:
        return None
    table = tier_view(stake.get("tier"), game_type) or {}
    return {"tier": stake.get("tier"), "ref": stake.get("ref"),
            "entry": stake.get("entry", table.get("entry")), "payout": stake.get("payout", table.get("payout"))}


def competitive(game):
    """A match whose results count: every seat taken by a person and no bot anywhere. A Bidding match with any
    bot is a practice match: no coins, XP, medals, stats, streaks, achievements or rankings."""
    gdef = definition(game_type_of(game))
    players = game.get("players") or []
    return bool(gdef and not game.get("has_bots") and len(players) == gdef.seats
                and not any(p.get("is_bot") for p in players))


def forfeiting_team(game):
    """The team that forfeited a finished match (the team of seat ``state.forfeited_by``), or None."""
    state = game.get("state") or {}
    seat = state.get("forfeited_by")
    if seat is None or state.get("winner_team") not in (0, 1):
        return None
    return next((p.get("team") for p in game.get("players") or [] if p.get("seat") == seat), None)


def forfeit_shares(game, outcome):
    """True when this finished match was forfeited and its game settles a forfeit per player."""
    gdef = definition(game_type_of(game))
    return bool(outcome == "winner" and gdef and gdef.forfeit_shares_entry and forfeiting_team(game) is not None)


def coin_summary(game_type, terms, players, outcome):
    """What the plan does with the coins, written out: players, entry, pot, what is paid and what the table
    keeps. Checked again before anything is paid (``Settlements._coins``)."""
    if not terms:
        return None
    seats = (definition(game_type) or definition(DEFAULT_GAME_TYPE)).seats
    entry = terms.get("entry")
    pot = seats * entry if isinstance(entry, int) and not isinstance(entry, bool) else None
    paid = sum(p["coin_amount"] for p in players if p["coin_action"])
    # A start that was given up returns exactly what was taken, so the table keeps nothing.
    return {"participants": seats, "entry": entry, "pot": pot, "paid_out": paid,
            "table_keeps": None if pot is None or outcome == "start_refund" else pot - paid}


def build_settlement(game, outcome, now, *, exited_by=None, hold_coins=False):
    """The immutable plan stored together with the final state.

    outcome: "winner" or "draw_refund" (finished), "exit_refund" (a player exited), "start_refund" (the
    match never started) or "admin_void" (an administrator cancelled it: every person's entry back, no fee,
    no forfeit, and an informational "Cancelled by Administrator" history row that counts for nothing).
    hold_coins: coins need a person's decision (older matches without proof).

    A forfeited Bidding match (outcome "winner" with ``state.forfeited_by``) is paid per player: the exiting
    player nothing, their teammates their entry, each winner their entry plus an equal share of the exiting
    player's, rounded down, with no table fee (docs/bidding-rules.md, section 10)."""
    game_type = game_type_of(game)
    terms = stake_terms(game.get("stake"), game_type)
    winner_team = (game.get("state") or {}).get("winner_team") if outcome == "winner" else None
    shared = forfeit_shares(game, outcome)
    exiting_seat = (game.get("state") or {}).get("forfeited_by") if shared else None
    players = []
    for p in game.get("players") or []:
        human = not p.get("is_bot")
        action, amount = None, 0
        if terms and human:
            if shared:
                win, refund, _ = forfeit_amounts(terms["entry"], game_type)
                if p.get("team") == winner_team:
                    action, amount = "win", win
                elif p.get("seat") != exiting_seat:
                    action, amount = "refund", refund
            else:
                if outcome == "winner":
                    action = "win" if p.get("team") == winner_team else None  # losers paid when the match started
                elif outcome == "exit_refund":
                    action = "refund" if p["user_id"] != exited_by else None
                else:
                    action = "refund"
                amount = terms["payout" if action == "win" else "entry"] if action else 0
        players.append({"user_id": p["user_id"], "team": p.get("team"), "is_human": human,
                        "coin_action": action, "coin_amount": amount})
    finished = outcome in ("winner", "draw_refund")
    return {
        "version": VERSION, "plan_id": str(uuid.uuid4()), "game_type": game_type,
        "outcome": outcome, "winner_team": winner_team, "forfeit": shared,
        "stake": terms, "coins": coin_summary(game_type, terms, players, outcome),
        "players": players, "history": finished,
        # Informational only (cancelled_matches): never the competitive history, totals or rankings.
        "cancellation_history": outcome == "admin_void",
        # Totals, XP, streaks and achievements: only matches without bots whose seats are all taken by people.
        "profiles": finished and competitive(game),
        # A Bidding match with a bot: shown in history as a practice match.
        "practice": game_type != DEFAULT_GAME_TYPE and bool(game.get("has_bots")),
        "hold_coins": bool(hold_coins), "status": "pending", "steps": {}, "review": [], "attempts": 0,
        "next_attempt_at": 0.0, "lease_owner": None, "lease_until": 0.0, "last_error": None,
        "created_at": iso(now), "completed_at": None, "completed_ts": None,
    }


def history_row(game, env):
    """The match-history row, built only from the stored final game."""
    s, summary, plan = game["state"], game["result_summary"], game["settlement"]
    row = {
        "id": str(uuid.uuid4()), "env": env or game.get("env"), "game_type": game_type_of(game),
        "game_id": game["id"], "room_code": game["room_code"],
        "is_public": game.get("is_public", False), "has_bots": game.get("has_bots", False),
        "players": game["players"], "player_ids": [p["user_id"] for p in game["players"]],
        "scores": summary["scores"], "target": summary["target"], "winner_team": s["winner_team"],
        "rounds": s["rounds"], "forfeited_by": s.get("forfeited_by"),
        "tricks_won": summary["tricks_won"], "total_tricks": summary["total_tricks"],
        "rounds_played": summary["rounds_played"], "final_trump": summary["final_trump"],
        "last_trick": summary["last_trick"], "result_summary": summary, "started_at": summary["started_at"],
        "finished_at": summary["finished_at"], "duration_seconds": summary["duration_seconds"],
        "medals": match_medal_summary(game),
        # Players whose totals do not include this match yet, so that a profile being opened meanwhile (which
        # may rebuild old totals from history) does not count it too.
        "profile_pending": [p["user_id"] for p in plan["players"] if p["is_human"]] if plan["profiles"] else [],
    }
    if game.get("stake"):
        row["stake"] = game["stake"]
    if row["game_type"] != DEFAULT_GAME_TYPE:
        # Another game's row says how it counts: competitive (all seats people) or a practice match (a bot),
        # and, at a coin table, what each player received.
        row["competitive"] = bool(plan["profiles"])
        row["practice"] = bool(plan.get("practice"))
        row["forfeit"] = bool(plan.get("forfeit"))
        if plan.get("coins"):
            row["coins"] = {**plan["coins"], "players": {
                p["user_id"]: p["coin_amount"] if p["coin_action"] else 0 for p in plan["players"] if p["is_human"]}}
    return row


def cancellation_row(game, env):
    """The informational history row of an administratively cancelled match (cancelled_matches). It is
    never read by statistics, rankings, streaks or achievements."""
    s, plan = game.get("state") or {}, game["settlement"]
    stake = game.get("stake") or None
    return {
        "env": env or game.get("env"), "game_id": game["id"], "game_type": game_type_of(game),
        "kind": "admin_cancelled", "room_code": game.get("room_code"),
        "is_public": game.get("is_public", False), "has_bots": game.get("has_bots", False),
        "players": game.get("players") or [],
        "player_ids": [p["user_id"] for p in game.get("players") or [] if not p.get("is_bot")],
        "cancelled_at": game.get("cancelled_at"), "reason": game.get("cancel_reason"),
        "started_at": game.get("created_at"), "scores": s.get("scores"), "target": s.get("target"),
        "rounds_completed": len(s.get("rounds") or []),
        "stake": {key: stake.get(key) for key in ("tier", "name", "entry")} if stake else None,
        "refunds": {p["user_id"]: p["coin_amount"] for p in plan["players"] if p["coin_action"] == "refund"},
        "medals": match_medal_summary(game),
        "plan_id": plan["plan_id"],
    }


class Settlements:
    """Carries out settlement plans. ``games`` is the GameService (its database, wallet, medals and hub)."""

    def __init__(self, games):
        self.games = games
        # False until the required unique indexes are confirmed (server.py). Plans are still stored then, and
        # are carried out once it is True.
        self.ready = True

    # ---------- shared handles ----------
    @property
    def db(self):
        return self.games.db

    @property
    def wallet(self):
        return self.games.wallet

    @property
    def medals(self):
        return self.games.medals

    def _scope(self, query):
        return scoped_query(query, self.games.env)

    def _collection(self, name):
        return durable(getattr(self.db, name))

    @staticmethod
    def _settled_here():
        """Plans this release may carry out: its own games, and older plans without a game type. A plan of
        a game this release does not implement stays pending, untouched, for the release that does."""
        return {"settlement.game_type": {"$in": [None, *implemented_types()]}}

    # ---------- running plans ----------
    async def settle(self, gid, *, force=True):
        """Try one settlement now and never raise: what is left is retried later. Returns the game, or None
        if there was nothing to do. force: ignore the retry delay (right after a match ends)."""
        if not self.ready:
            return None
        try:
            return await self.process(gid, force=force)
        except Exception as exc:
            log.warning("settlement attempt of match %s was not recorded and will be retried (%s)", gid, type(exc).__name__)
            return None

    async def process(self, gid, *, force=False):
        now = self.games.clock()
        query = {"id": gid, "settlement.status": "pending", "settlement.lease_until": {"$lte": now},
                 **self._settled_here()}
        if not force:
            query["settlement.next_attempt_at"] = {"$lte": now}
        owner = str(uuid.uuid4())
        game = await self._collection("games").find_one_and_update(
            self._scope(query),
            {"$set": {"settlement.lease_owner": owner, "settlement.lease_until": now + LEASE_SECONDS},
             "$inc": {"settlement.attempts": 1}},
            projection={"_id": 0}, return_document=ReturnDocument.AFTER)
        if game is None:
            return None
        steps, errors, review = {}, [], set()
        try:
            await asyncio.wait_for(self._attempt(game, steps, errors, review), ATTEMPT_SECONDS)
        except Exception as exc:  # including the time limit
            errors.append(type(exc).__name__)
        now = self.games.clock()
        status = "pending" if errors else "needs_review" if review else "complete"
        attempts = game["settlement"]["attempts"]
        changes = {"status": status, "steps": steps, "review": sorted(review), "last_error": errors[0] if errors else None,
                   "lease_owner": None, "lease_until": 0.0,
                   "next_attempt_at": now + RETRY_SECONDS[min(attempts, len(RETRY_SECONDS)) - 1] if errors else 0.0}
        if status == "complete":
            changes.update(completed_at=iso(now), completed_ts=now)
        saved = await self._collection("games").update_one(
            self._scope({"id": gid, "settlement.status": "pending", "settlement.lease_owner": owner}),
            {"$set": {f"settlement.{key}": value for key, value in changes.items()}})
        if saved.matched_count:
            game["settlement"].update(changes)
        if errors:
            log.warning("settlement of match %s is incomplete and will be retried (attempt %d, %s)", gid, attempts, errors[0])
        elif review:
            log.error("settlement of match %s needs review (%s)", gid, ", ".join(sorted(review)))
        elif saved.matched_count:
            await self._prune_quietly(game["settlement"])
        return game

    async def _attempt(self, game, steps, errors, review):
        for name in STEPS:
            if name == "profiles" and steps["history"] != "done":
                steps[name] = "waiting"  # totals may have to be rebuilt from history
                continue
            try:
                await getattr(self, f"_{name}")(game)
                steps[name] = "done"
            except NeedsReview as exc:
                steps[name] = "review"
                review.update(exc.codes)
            except Exception as exc:
                steps[name] = "retry"
                errors.append(f"{name}:{type(exc).__name__}")
        if not errors and not review:
            missing = await self._unverified(game["id"], review)
            if missing:
                errors.append(f"unverified:{missing[0]}")

    # ---------- coins ----------
    async def _coins(self, game):
        plan = game["settlement"]
        terms, acting = plan["stake"], [p for p in plan["players"] if p["coin_action"]]
        if not acting:
            return
        if self.wallet is None:
            raise RuntimeError("no wallet")
        if plan["hold_coins"]:
            raise NeedsReview("older_match_not_proven")
        entry, payout = terms["entry"], terms["payout"]
        valid = all(isinstance(v, int) and not isinstance(v, bool) and v > 0 for v in (entry, payout)) and terms["ref"]
        game_def = definition(game_type_of(plan))
        if game_def is None or not game_def.implemented:
            raise NeedsReview("unsupported_game")
        # The winners together never receive more than every player paid.
        if not valid or game_def.winners * payout > game_def.seats * entry:
            raise NeedsReview("invalid_stake")
        if plan["outcome"] == "start_refund":
            return await self._refund_start(game["id"], plan, acting)

        # Check the whole table before anybody is paid: every entry was taken, and nothing contradicts the plan.
        if (len([p for p in acting if p["coin_action"] == "win"]) not in (0, game_def.winners)
                or len(plan["players"]) != game_def.seats):
            raise NeedsReview("invalid_players")
        if not self._amounts_consistent(plan, game_def, entry, payout):
            raise NeedsReview("invalid_amounts")
        problems = set()
        for p in plan["players"]:
            evidence = await self.wallet.stake_evidence(p["user_id"], terms["ref"], game["id"])
            if not evidence["entry"]:
                problems.add("entry_not_proven")
            if any(evidence[action] for action in ("win", "refund") if action != p["coin_action"]) or evidence["closed"]:
                problems.add("conflicting_outcome")
        if problems:
            raise NeedsReview(*problems)
        for p in acting:
            await self._pay(game["id"], terms, p, problems)
        if problems:
            raise NeedsReview(*problems)

    @staticmethod
    def _amounts_consistent(plan, game_def, entry, payout):
        """Every planned amount is the one its outcome allows, and together they never exceed the pot."""
        acting = [p for p in plan["players"] if p["coin_action"]]
        if any(not isinstance(p["coin_amount"], int) or isinstance(p["coin_amount"], bool) or p["coin_amount"] < 0
               for p in acting):
            return False
        paid = sum(p["coin_amount"] for p in acting)
        if paid > game_def.seats * entry:
            return False  # never more than the six (or four) entries
        if plan.get("forfeit"):
            if not game_def.forfeit_shares_entry or plan["outcome"] != "winner":
                return False
            win, refund, _ = forfeit_amounts(entry, plan["game_type"])
            wins = [p for p in acting if p["coin_action"] == "win"]
            refunds = [p for p in acting if p["coin_action"] == "refund"]
            unpaid = [p for p in plan["players"] if not p["coin_action"]]
            return (len(wins) == game_def.winners and all(p["coin_amount"] == win for p in wins)
                    and len(refunds) == game_def.winners - 1 and all(p["coin_amount"] == refund for p in refunds)
                    and len(unpaid) == 1 and all(p["team"] != plan["winner_team"] for p in refunds + unpaid))
        return all(p["coin_amount"] == (payout if p["coin_action"] == "win" else entry) for p in acting)

    async def _pay(self, gid, terms, p, problems):
        result = await self.wallet.settle(p["user_id"], p["coin_action"], p["coin_amount"], terms["ref"], gid)
        if result.get("missing"):
            problems.add("account_missing")
        elif not result["applied"] and not result["duplicate"]:
            problems.add("conflicting_outcome")

    async def _refund_start(self, gid, plan, acting):
        """A start that was given up: return exactly the entries that were taken, and bar the others."""
        problems, ref = set(), plan["stake"]["ref"]
        for p in acting:
            for _ in range(3):  # a charge still on its way can land between the check and the closing
                evidence = await self.wallet.stake_evidence(p["user_id"], ref, gid)
                if evidence["win"]:
                    problems.add("conflicting_outcome")
                elif evidence["entry"]:
                    await self._pay(gid, plan["stake"], p, problems)
                elif not evidence["closed"] and evidence["account"]:
                    if not await self.wallet.close_uncharged(p["user_id"], ref, gid):
                        continue
                break
            else:
                raise RuntimeError("entry state kept changing")
        if problems:
            raise NeedsReview(*problems)

    # ---------- stats and medals ----------
    async def apply_round_effect(self, gid, effect):
        """Count one stored round win once for each winner."""
        receipt, number = f"settlement_receipts.{gid}", effect["round"]
        for uid in effect["winners"]:
            result = await self._collection("users").update_one(
                self._scope({"user_id": uid, f"{receipt}.rounds": {"$ne": number}}),
                {"$inc": {f"stats.{effect['type']}_wins": 1, "stats.rounds_won": 1},
                 "$push": {f"{receipt}.rounds": number}, "$set": {f"{receipt}.at": self.games.clock()}})
            if not result.matched_count and not await self._collection("users").find_one(
                    self._scope({"user_id": uid}), {"_id": 0, "user_id": 1}):
                raise NeedsReview("account_missing")

    async def _round_stats(self, game):
        for effect in game.get("round_effects") or []:
            await self.apply_round_effect(game["id"], effect)

    async def _medals(self, game):
        if self.medals is None:
            return
        if await self.medals.award_all(game):
            await self._collection("games").update_one(
                self._scope({"id": game["id"]}), {"$set": {"medal_rounds": game["medal_rounds"]}})
        if match_is_eligible(game) and any(p.get("change") is None for r in game.get("medal_rounds") or []
                                           for p in r["players"]):
            raise NeedsReview("medals_not_applied")

    # ---------- history, profiles and the room ----------
    async def _history(self, game):
        if not game["settlement"]["history"]:
            return
        matches, query, row = self._collection("matches"), self._scope({"game_id": game["id"]}), history_row(game, self.games.env)
        try:
            await matches.update_one(query, {"$setOnInsert": row}, upsert=True)
        except DuplicateKeyError:
            pass  # another attempt stored it first: checked below
        saved = await matches.find_one(query, {"_id": 0, "winner_team": 1, "medals": 1})
        if saved is None:
            raise RuntimeError("history not stored")
        if saved.get("winner_team") != row["winner_team"]:
            raise NeedsReview("history_mismatch")
        if saved.get("medals") != row["medals"]:  # stored before every medal change was known
            await matches.update_one(query, {"$set": {"medals": row["medals"]}})

    async def _cancellation(self, game):
        """Store the informational history row once (upsert on the unique (env, game_id) index)."""
        if not game["settlement"].get("cancellation_history"):
            return
        rows, query = self._collection("cancelled_matches"), self._scope({"game_id": game["id"]})
        row = cancellation_row(game, self.games.env)
        try:
            await rows.update_one(query, {"$setOnInsert": row}, upsert=True)
        except DuplicateKeyError:
            pass  # another attempt stored it first: checked below
        saved = await rows.find_one(query, {"_id": 0, "plan_id": 1})
        if saved is None:
            raise RuntimeError("cancellation history not stored")
        if saved.get("plan_id") != row["plan_id"]:
            raise NeedsReview("cancellation_history_mismatch")

    async def _profiles(self, game):
        plan = game["settlement"]
        if not plan["profiles"]:
            return
        # Only for the first attempts: an earlier match that cannot be settled must not hold up later ones for
        # good. (late_streaks then puts it in its place, but a best streak is never lowered.) Streaks are kept
        # per game, so only an earlier match of the same game waits.
        game_type = game_type_of(plan)
        same_game = ({"settlement.game_type": {"$in": [None, DEFAULT_GAME_TYPE]}} if game_type == DEFAULT_GAME_TYPE
                     else {"settlement.game_type": game_type})
        if plan["attempts"] <= len(RETRY_SECONDS) and await self._collection("games").find_one(self._scope({
                "settlement.status": "pending", "settlement.profiles": True, **same_game,
                "finished_at": {"$lt": game["finished_at"]},
                "players.user_id": {"$in": [p["user_id"] for p in plan["players"]]}}), {"_id": 0, "id": 1}):
            raise EarlierMatchPending
        update_profile = self._profile if game_type == DEFAULT_GAME_TYPE else self._bidding_profile
        missing = False
        for p in plan["players"]:
            if not p["is_human"]:
                continue
            missing = not await update_profile(game, p) or missing
            await self._collection("matches").update_one(
                self._scope({"game_id": game["id"]}), {"$pull": {"profile_pending": p["user_id"]}})
        if missing:
            raise NeedsReview("account_missing")

    async def _profile(self, game, p):
        """Add this match to one player's totals, XP, streaks and achievements, in one update. False when the
        player does not exist."""
        gid, uid, env, summary = game["id"], p["user_id"], self.games.env, game["result_summary"]
        receipt, users = f"settlement_receipts.{gid}", self._collection("users")
        for _ in range(CAS_ATTEMPTS):
            user = await users.find_one(self._scope({"user_id": uid}), {
                "_id": 0, "stats": 1, "progression": 1, "achievement_unlocks": 1, "profile_rev": 1, "settlement_receipts": 1})
            if user is None:
                return False
            receipts, progression = user.get("settlement_receipts") or {}, user.get("progression") or {}
            if (receipts.get(gid) or {}).get("profile"):
                return True
            guard = {"user_id": uid, f"{receipt}.profile": {"$exists": False}, "profile_rev": user.get("profile_rev")}
            done = {f"{receipt}.profile": True, f"{receipt}.at": self.games.clock()}
            if progression.get("last_completed_match_id") == gid:  # counted by an older version
                if (await users.update_one(self._scope(guard), {"$set": done, "$inc": {"profile_rev": 1}})).matched_count:
                    return True
                continue
            if not progression.get("metrics_initialized"):
                progression = {**progression, **await history_metrics(self.db, uid, exclude_game_id=gid, env=env)}
            late = None
            last = (str(progression.get("last_completed_match_at") or ""), str(progression.get("last_completed_match_id") or ""))
            if (str(summary["finished_at"] or ""), gid) < last:
                late = await late_streaks(self.db, uid, gid, receipts, env=env)
            update = match_profile_update(
                {**user, "progression": progression}, game_id=gid, team=p["team"],
                winner_team=game["state"]["winner_team"], tricks_won=summary["tricks_won"],
                duration_seconds=summary["duration_seconds"], finished_at=summary["finished_at"], late=late)
            increments = {f"stats.{key}": value for key, value in update["stats_increment"].items() if value}
            result = await users.update_one(self._scope(guard), {
                "$inc": {**increments, "profile_rev": 1},
                "$set": {**done, "progression": update["progression"], "achievement_unlocks": update["achievement_unlocks"]}})
            if result.matched_count:
                if update["level_after"] > update["level_before"]:
                    await self.games.hub.send(uid, {"type": "level_up", "level": update["level_after"]})
                return True
            # The profile changed meanwhile: read it again.
        raise RuntimeError("profile kept changing")

    async def _bidding_profile(self, game, p):
        """Add a competitive Bidding match to one player, in one update: the shared XP, and Bidding's own
        statistics, streaks and achievements. False when the player does not exist."""
        gid, uid, env = game["id"], p["user_id"], self.games.env
        receipt, users = f"settlement_receipts.{gid}", self._collection("users")
        finished_at = game["result_summary"]["finished_at"]
        for _ in range(CAS_ATTEMPTS):
            user = await users.find_one(self._scope({"user_id": uid}), {
                "_id": 0, "stats": 1, "progression.xp": 1, "game_stats.bidding": 1, "profile_rev": 1,
                "settlement_receipts": 1})
            if user is None:
                return False
            receipts = user.get("settlement_receipts") or {}
            if (receipts.get(gid) or {}).get("profile"):
                return True
            own = ((user.get("game_stats") or {}).get("bidding") or {}).get("progression") or {}
            late = None
            last = (str(own.get("last_completed_match_at") or ""), str(own.get("last_completed_match_id") or ""))
            if (str(finished_at or ""), gid) < last:
                late = await late_streaks(self.db, uid, gid, receipts, env=env, game_type=game_type_of(game))
            update = bidding_profile_update(
                user, game_id=gid, team=p["team"], winner_team=game["state"]["winner_team"],
                forfeit=bool(game["settlement"].get("forfeit") or forfeiting_team(game) is not None),
                finished_at=finished_at, late=late)
            guard = {"user_id": uid, f"{receipt}.profile": {"$exists": False}, "profile_rev": user.get("profile_rev")}
            result = await users.update_one(self._scope(guard), {
                "$inc": {"profile_rev": 1},
                "$set": {"progression.xp": update["xp"], "game_stats.bidding": update["game_stats"],
                         f"{receipt}.profile": True, f"{receipt}.xp": update["xp_gained"],
                         f"{receipt}.at": self.games.clock()}})
            if result.matched_count:
                if update["level_after"] > update["level_before"]:
                    await self.games.hub.send(uid, {"type": "level_up", "level": update["level_after"]})
                return True
            # The profile changed meanwhile: read it again.
        raise RuntimeError("profile kept changing")

    async def _room(self, game):
        status = {"finished": "finished", "cancelled": "cancelled"}.get(game["status"])
        if status is None:
            return  # a start that was given up: server.py returns its room to the lobby
        rooms, code = self._collection("rooms"), game["room_code"]
        room = await rooms.find_one(self._scope({"code": code}), {"_id": 0, "game_id": 1})
        if room is None or room.get("game_id") not in (None, game["id"]):
            return  # the room was deleted or already belongs to another match
        await rooms.update_one(
            self._scope({"code": code, "game_id": room.get("game_id"), "status": {"$in": ["playing", "starting"]}}),
            {"$set": {"status": status, "game_id": game["id"]}, "$unset": {"stake_hold": ""}})

    # ---------- verification ----------
    async def _unverified(self, gid, review):
        """Read everything back. Returns the steps that are not proven; adds to ``review`` what never will be."""
        game = await self._collection("games").find_one(self._scope({"id": gid}), {"_id": 0})
        plan, missing = game["settlement"], []
        for p in plan["players"]:
            if not p["is_human"]:
                continue
            user = await self._collection("users").find_one(
                self._scope({"user_id": p["user_id"]}), {"_id": 0, f"settlement_receipts.{gid}": 1})
            receipt = ((user or {}).get("settlement_receipts") or {}).get(gid) or {}
            if p["coin_action"] and receipt.get("coin") != "none":
                state = await self.wallet.check_outcome(
                    p["user_id"], p["coin_action"], p["coin_amount"], plan["stake"]["ref"], gid)
                if state == "retry" and not (plan["outcome"] == "start_refund" and user is None):
                    missing.append("coins")
                elif state not in ("ok", "retry"):
                    review.add(state)
            if any(p["user_id"] in e["winners"] and e["round"] not in receipt.get("rounds", [])
                   for e in game.get("round_effects") or []):
                missing.append("round_stats")
            if plan["profiles"] and not receipt.get("profile"):
                missing.append("profiles")
        if self.medals is not None and match_is_eligible(game) and any(
                p.get("change") is None for r in game.get("medal_rounds") or [] for p in r["players"]):
            missing.append("medals")
        if plan["history"]:
            row = await self._collection("matches").find_one(
                self._scope({"game_id": gid}), {"_id": 0, "winner_team": 1, "profile_pending": 1})
            if row is None or row.get("winner_team") != game["state"]["winner_team"] or row.get("profile_pending"):
                missing.append("history")
        if plan.get("cancellation_history") and await self._collection("cancelled_matches").find_one(
                self._scope({"game_id": gid}), {"_id": 0, "game_id": 1}) is None:
            missing.append("cancellation")
        room = await self._collection("rooms").find_one(
            self._scope({"code": game["room_code"]}), {"_id": 0, "game_id": 1, "status": 1})
        if game["status"] != "void" and room and room.get("game_id") == gid and room.get("status") in ("playing", "starting"):
            missing.append("room")
        return missing

    # ---------- recovery ----------
    async def recover_due(self, limit=100):
        """Retry every settlement that is due and copy waiting coin history. One bad record never stops the rest."""
        if not self.ready:
            return
        cursor = self._collection("games").find(
            self._scope({"settlement.status": "pending", "settlement.next_attempt_at": {"$lte": self.games.clock()},
                         **self._settled_here()}),
            {"_id": 0, "id": 1})
        for doc in await cursor.sort("settlement.next_attempt_at", 1).limit(limit).to_list(limit):
            await self.settle(doc["id"], force=False)
        if self.wallet is not None:
            await self.wallet.flush_all()

    async def adopt_legacy(self, game, fields):
        """Give a match finished by an older version a settlement, only if it has no history row.

        Older versions stored the row before paying anybody or counting the match, so without it neither
        happened. Coins still need proof for all four players; otherwise they wait for a review. A match that
        has its row is left alone. ``fields``: missing result fields to store with the plan."""
        if not self.ready or game.get("status") != "finished" or game.get("settlement"):
            return False
        if game_type_of(game) != DEFAULT_GAME_TYPE:
            return False  # only Dehla Pakad existed before settlement plans
        if await self._collection("matches").find_one(self._scope({"game_id": game["id"]}), {"_id": 0, "game_id": 1}):
            return False
        outcome = "winner" if game["state"].get("winner_team") in (0, 1) else "draw_refund"
        proven = not game.get("stake") or await self._unpaid_proven(game)
        plan = build_settlement(game, outcome, self.games.clock(), hold_coins=not proven)
        result = await self._collection("games").update_one(
            self._scope({"id": game["id"], "status": "finished", "settlement": {"$exists": False}}),
            {"$set": {**fields, "settlement": plan}})
        return bool(result.matched_count)

    async def _unpaid_proven(self, game):
        if self.wallet is None:
            return False
        for p in game["players"]:
            evidence = await self.wallet.stake_evidence(p["user_id"], (game["stake"] or {}).get("ref"))
            if not (evidence["entry"] and evidence["complete"]) or evidence["win"] or evidence["refund"]:
                return False
        return len(game["players"]) == definition(DEFAULT_GAME_TYPE).seats

    # ---------- old receipts ----------
    async def _prune_quietly(self, plan):
        try:
            for p in plan["players"]:
                if p["is_human"]:
                    await self.prune_receipts(p["user_id"])
        except Exception as exc:
            log.warning("old settlement receipts not removed yet (%s)", type(exc).__name__)

    async def prune_receipts(self, uid):
        """Remove a player's receipts of matches whose settlement was completed at least RECEIPT_DAYS ago."""
        cutoff = self.games.clock() - RECEIPT_DAYS * 86400
        user = await self._collection("users").find_one(self._scope({"user_id": uid}), {"_id": 0, "settlement_receipts": 1})
        for gid, receipt in ((user or {}).get("settlement_receipts") or {}).items():
            if receipt.get("at", cutoff) >= cutoff:
                continue
            settled = await self._collection("games").find_one(
                self._scope({"id": gid, "settlement.status": "complete", "settlement.completed_ts": {"$lt": cutoff}}),
                {"_id": 0, "id": 1})
            if settled:
                await self._collection("users").update_one(
                    self._scope({"user_id": uid}), {"$unset": {f"settlement_receipts.{gid}": ""}})
