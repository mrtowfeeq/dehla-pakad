"""Coin wallet: earned-only coins, stake tables, the daily reward and the free top-up.

Coins can never be bought, cashed out or sent to another player. Only the server changes a balance.

Every change is one atomic update of the player's own user document (compare-and-set on the balance).
The same update also stores

* a key ("<reason>:<ref>") in a short list, so a retry never applies a recent change again;
* for a stake, a receipt under ``settlement_receipts.<game id>``: ``entry`` when the entry is taken and one
  shared ``coin`` slot for its outcome, so a player can never receive both a win and a refund for one match
  however late a retry is (see settlement.py; receipts are kept while the match is being settled);
* the complete coin-history entry in ``wallet_outbox``. It is then copied to ``coin_ledger`` and removed from
  the outbox. If the process stops in between, the next change or the recovery worker copies that same
  entry, with its original balance.

The key list is short, so it alone cannot stop a very late retry: the permanent coin history is checked too.
"""

import logging
from datetime import datetime, timedelta, timezone

from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

try:
    from backend.durable import durable
    from backend.env_scope import scoped_query
    from backend.game_types import DEFAULT_GAME_TYPE, definition
except ModuleNotFoundError:  # pragma: no cover - run from the backend folder
    from durable import durable
    from env_scope import scoped_query
    from game_types import DEFAULT_GAME_TYPE, definition

log = logging.getLogger("dehla.wallet")

STARTING_COINS = 1000
DAILY_REWARDS = (50, 100, 150, 200, 250, 300, 350)
TOPUP_THRESHOLD = 100
TOPUP_AMOUNT = 200
TOPUP_COOLDOWN = timedelta(hours=4)
TABLE_FEE_PERCENT = 10
KEY_HISTORY = 200
CAS_ATTEMPTS = 20
# How a stake can end for one player: the action in a settlement plan and its coin-history reason.
STAKE_REASONS = {"win": "stake_win", "refund": "stake_refund"}
# The day for the daily reward changes at midnight Indian time.
IST = timezone(timedelta(hours=5, minutes=30))

STAKE_TIERS = {
    "chai": {"id": "chai", "name": "Chai Table", "entry": 100, "min_level": 1},
    "city": {"id": "city", "name": "City Table", "entry": 500, "min_level": 3},
    "royal": {"id": "royal", "name": "Royal Table", "entry": 2500, "min_level": 6},
    "maharaja": {"id": "maharaja", "name": "Maharaja Table", "entry": 10000, "min_level": 10},
}


def _table(game_type):
    """(players at the table, winners) of a game; Dehla Pakad's 4 and 2 when the game is unknown."""
    game = definition(game_type or DEFAULT_GAME_TYPE) or definition(DEFAULT_GAME_TYPE)
    return game.seats, game.winners


def winner_payout(entry, game_type=None):
    """Each winner's equal share of the pot after the table fee (Dehla Pakad: 2 of 4, Bidding: 3 of 6)."""
    seats, winners = _table(game_type)
    return seats * entry * (100 - TABLE_FEE_PERCENT) // 100 // winners


def forfeit_amounts(entry, game_type):
    """A forfeit's coins for a game that shares the exiting player's entry (docs/bidding-rules.md, section
    10): (each winner, each teammate of the player who exits, the table's remainder). No table fee."""
    seats, winners = _table(game_type)
    share = entry // winners
    return entry + share, entry, entry - winners * share


def tier_view(tier_id, game_type=None):
    tier = STAKE_TIERS.get(tier_id)
    if not tier:
        return None
    seats, winners = _table(game_type)
    pot = seats * tier["entry"]
    payout = winner_payout(tier["entry"], game_type)
    view = {**tier, "pot": pot, "payout": payout, "fee": pot - winners * payout}
    if game_type and game_type != DEFAULT_GAME_TYPE:
        win, refund, kept = forfeit_amounts(tier["entry"], game_type)
        view.update(game_type=game_type, seats=seats, winners=winners,
                    forfeit={"winner": win, "teammate": refund, "exiting": 0, "table": kept})
    return view


def utc_iso(moment):
    return moment.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def parse_iso(value):
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None


class WalletError(Exception):
    """A wallet request the player cannot make right now (shown to them as is)."""


class InsufficientCoins(WalletError):
    def __init__(self, user_id, needed):
        super().__init__("Not enough coins for this table")
        self.user_id = user_id
        self.needed = needed


class WalletConflict(WalletError):
    """This change contradicts one that was already made (for example an entry for a refunded start)."""


class Wallet:
    def __init__(self, db, hub=None, *, env=None, clock=None):
        self.db = db
        self.hub = hub
        self.env = env
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    @property
    def _users(self):
        return durable(self.db.users)

    @property
    def _ledger(self):
        return durable(self.db.coin_ledger)

    def _user(self, uid, extra=None):
        return scoped_query({"user_id": uid, **(extra or {})}, self.env)

    async def balance(self, uid):
        doc = await self.db.users.find_one(self._user(uid), {"_id": 0, "coins": 1})
        return int((doc or {}).get("coins") or 0)

    def _entry(self, uid, reason, ref, amount, balance_after):
        return {"env": self.env, "user_id": uid, "key": f"{reason}:{ref}", "reason": reason, "ref": ref,
                "amount": amount, "balance_after": balance_after, "ts": utc_iso(self.clock())}

    async def ensure(self, uid):
        """Give a player their starting coins once (players from before coins existed included)."""
        res = await self._users.update_one(
            self._user(uid, {"coins": {"$exists": False}}),
            {"$set": {"coins": STARTING_COINS},
             "$push": {"wallet_keys": {"$each": ["starting_coins:start"], "$slice": -KEY_HISTORY},
                       "wallet_outbox": self._entry(uid, "starting_coins", "start", STARTING_COINS, STARTING_COINS)}},
        )
        if getattr(res, "modified_count", 0):
            await self._flush_quietly(uid)
        return await self.balance(uid)

    # ---------- coin history ----------
    async def ledger_entry(self, uid, key):
        return await self._ledger.find_one(self._user(uid, {"key": key}), {"_id": 0})

    async def _store_entry(self, entry):
        """Add one entry to the coin history. False when a different entry already has its key."""
        saved = await self.ledger_entry(entry["user_id"], entry["key"])
        if saved is None:
            try:
                await self._ledger.insert_one(dict(entry))
                return True
            except DuplicateKeyError:
                saved = await self.ledger_entry(entry["user_id"], entry["key"])
        return saved is not None and all(saved.get(k) == entry[k] for k in ("reason", "ref", "amount", "balance_after"))

    async def flush_ledger(self, uid):
        """Copy a player's waiting entries to the coin history. Returns the keys that contradict it (kept)."""
        doc = await self._users.find_one(self._user(uid), {"_id": 0, "wallet_outbox": 1}) or {}
        conflicts = []
        for entry in doc.get("wallet_outbox") or []:
            if await self._store_entry(entry):
                await self._users.update_one(self._user(uid), {"$pull": {"wallet_outbox": {"key": entry["key"]}}})
            else:
                conflicts.append(entry["key"])
                log.error("a waiting coin-history entry contradicts the stored one and needs review")
        return conflicts

    async def _flush_quietly(self, uid):
        # The balance change is already stored together with its entry: a failed copy is retried later.
        try:
            await self.flush_ledger(uid)
        except Exception as exc:
            log.warning("coin history not updated yet (%s)", type(exc).__name__)

    async def flush_all(self, limit=100):
        """Recovery: copy entries left waiting by a stopped process or a database error."""
        cursor = self._users.find(scoped_query({"wallet_outbox.key": {"$exists": True}}, self.env),
                                  {"_id": 0, "user_id": 1})
        for doc in await cursor.limit(limit).to_list(limit):
            await self._flush_quietly(doc["user_id"])

    # ---------- balance changes ----------
    async def _earlier_change(self, uid, doc, key, barred, delta, reason, game_id, slot):
        """None when this change is new, otherwise "duplicate" or "conflict"."""
        receipt = (doc.get("settlement_receipts") or {}).get(game_id) or {} if game_id else {}
        if slot in receipt:
            return "duplicate" if receipt[slot] == reason else "conflict"
        if slot == "entry" and "coin" in receipt:
            return "conflict"  # this start was already given up or refunded
        keys = [*(doc.get("wallet_keys") or []), *(e["key"] for e in doc.get("wallet_outbox") or [])]
        if any(other in keys for other in barred):
            return "conflict"
        if key in keys:
            return "duplicate"
        # The key list is short; the coin history is permanent.
        for other in barred:
            if await self.ledger_entry(uid, other):
                return "conflict"
        saved = await self.ledger_entry(uid, key)
        if saved:
            return "duplicate" if saved.get("amount") == delta else "conflict"
        return None

    async def apply(self, uid, delta, reason, ref, *, require_funds=False, below=None, extra_query=None,
                    extra_set=None, notify=True, game_id=None, slot=None, excludes=()):
        """Change a balance once per (reason, ref). Returns {"applied", "duplicate", "coins"}, plus
        "conflict" (it contradicts an earlier change) or "missing" (no such player) when that is why.

        below: only when the balance is under this amount. game_id and slot ("entry" or "coin"): also leave a
        receipt in that match's slot, which must still be empty. excludes: reasons that must not have been
        used with this ref."""
        key = f"{reason}:{ref}"
        barred = [f"{other}:{ref}" for other in excludes]
        await self.ensure(uid)
        await self._flush_quietly(uid)
        fields = {"_id": 0, "coins": 1, "wallet_keys": 1, "wallet_outbox": 1}
        if game_id:
            fields[f"settlement_receipts.{game_id}"] = 1
        for _ in range(CAS_ATTEMPTS):
            doc = await self._users.find_one(self._user(uid), fields)
            if doc is None:
                return {"applied": False, "duplicate": False, "coins": 0, "missing": True}
            balance = int(doc.get("coins") or 0)
            refused = {"applied": False, "duplicate": False, "coins": balance}
            earlier = await self._earlier_change(uid, doc, key, barred, delta, reason, game_id, slot)
            if earlier == "conflict":
                return {**refused, "conflict": True}
            if earlier == "duplicate":
                return {**refused, "duplicate": True}
            after = balance + delta
            if (require_funds and after < 0) or (below is not None and balance >= below):
                return refused
            query = {"wallet_keys": {"$nin": [key, *barred]}, "coins": doc.get("coins"), **(extra_query or {})}
            changes = {"coins": after, **(extra_set or {})}
            if game_id:
                receipt = f"settlement_receipts.{game_id}"
                query[f"{receipt}.{slot}"] = {"$exists": False}
                if slot == "entry":
                    query[f"{receipt}.coin"] = {"$exists": False}
                changes.update({f"{receipt}.{slot}": reason, f"{receipt}.at": self.clock().timestamp()})
            updated = await self._users.find_one_and_update(
                self._user(uid, query),
                {"$set": changes,
                 "$push": {"wallet_keys": {"$each": [key], "$slice": -KEY_HISTORY},
                           "wallet_outbox": self._entry(uid, reason, ref, delta, after)}},
                projection={"_id": 0, "coins": 1}, return_document=ReturnDocument.AFTER)
            if updated is not None:
                await self._flush_quietly(uid)
                if notify and self.hub is not None:
                    await self.hub.send(uid, {"type": "wallet", "coins": after, "delta": delta, "reason": reason})
                return {"applied": True, "duplicate": False, "coins": after}
            if extra_query and await self._users.find_one(self._user(uid, extra_query), {"_id": 0, "user_id": 1}) is None:
                return refused
            # The balance changed meanwhile: read it again.
        raise WalletConflict("The wallet is busy. Please try again.")

    # ---------- daily reward and top-up ----------
    def _today(self):
        local = self.clock().astimezone(IST).date()
        return local.isoformat(), (local - timedelta(days=1)).isoformat()

    def _daily_status(self, daily):
        today, yesterday = self._today()
        last = (daily or {}).get("last")
        streak = int((daily or {}).get("streak") or 0)
        claimed_today = last == today
        current = streak if last in (today, yesterday) else 0
        # The next claim continues the streak: today's if not claimed yet, otherwise tomorrow's.
        index = current % len(DAILY_REWARDS)
        return {
            "claimed_today": claimed_today, "streak": current,
            "next_reward": DAILY_REWARDS[index], "next_day": index + 1,
            "rewards": list(DAILY_REWARDS),
        }

    async def claim_daily(self, uid):
        today, yesterday = self._today()
        doc = await self.db.users.find_one(self._user(uid), {"_id": 0, "wallet_daily": 1}) or {}
        daily = doc.get("wallet_daily") or {}
        if daily.get("last") == today:
            raise WalletError("Today's reward is already claimed. Come back tomorrow!")
        streak = int(daily.get("streak") or 0) + 1 if daily.get("last") == yesterday else 1
        amount = DAILY_REWARDS[(streak - 1) % len(DAILY_REWARDS)]
        result = await self.apply(uid, amount, "daily", today,
                                  extra_query={"wallet_daily.last": {"$ne": today}},
                                  extra_set={"wallet_daily": {"last": today, "streak": streak}})
        if not result["applied"]:
            raise WalletError("Today's reward is already claimed. Come back tomorrow!")
        return {"amount": amount, "streak": streak, "coins": result["coins"]}

    def _topup_status(self, coins, last_iso):
        now = self.clock()
        last = parse_iso(last_iso)
        available_at = last + TOPUP_COOLDOWN if last else None
        cooling = available_at is not None and available_at > now
        return {"eligible": coins < TOPUP_THRESHOLD and not cooling, "amount": TOPUP_AMOUNT,
                "threshold": TOPUP_THRESHOLD, "available_at": utc_iso(available_at) if cooling else None}

    async def claim_topup(self, uid):
        coins = await self.ensure(uid)
        doc = await self.db.users.find_one(self._user(uid), {"_id": 0, "wallet_topup_at": 1}) or {}
        status = self._topup_status(coins, doc.get("wallet_topup_at"))
        if coins >= TOPUP_THRESHOLD:
            raise WalletError(f"Free coins are for balances under {TOPUP_THRESHOLD}")
        if not status["eligible"]:
            raise WalletError("Your next free coins aren't ready yet")
        now = self.clock()
        cutoff = utc_iso(now - TOPUP_COOLDOWN)
        result = await self.apply(
            uid, TOPUP_AMOUNT, "topup", utc_iso(now), below=TOPUP_THRESHOLD,
            extra_query={"$or": [{"wallet_topup_at": {"$exists": False}}, {"wallet_topup_at": {"$lte": cutoff}}]},
            extra_set={"wallet_topup_at": utc_iso(now)})
        if not result["applied"]:
            raise WalletError("Your next free coins aren't ready yet")
        return {"amount": TOPUP_AMOUNT, "coins": result["coins"]}

    async def state(self, uid, level=1, game_type=None):
        coins = await self.ensure(uid)
        doc = await self.db.users.find_one(self._user(uid), {"_id": 0, "wallet_daily": 1, "wallet_topup_at": 1}) or {}
        tiers = []
        for tier_id in STAKE_TIERS:
            view = tier_view(tier_id, game_type)
            tiers.append({**view, "unlocked": level >= view["min_level"], "affordable": coins >= view["entry"]})
        return {"coins": coins, "daily": self._daily_status(doc.get("wallet_daily")),
                "topup": self._topup_status(coins, doc.get("wallet_topup_at")), "tiers": tiers,
                "table_fee_percent": TABLE_FEE_PERCENT}

    async def history(self, uid, limit=30):
        cursor = self.db.coin_ledger.find(scoped_query({"user_id": uid}, self.env), {"_id": 0, "env": 0})
        return await cursor.sort("ts", -1).limit(limit).to_list(limit)

    # ---------- stake tables ----------
    async def collect_entries(self, uids, tier_id, ref, *, game_id=None, entry=None):
        """Take the entry from every player, all or nothing. Raises InsufficientCoins (after refunding)."""
        entry = STAKE_TIERS[tier_id]["entry"] if entry is None else entry
        charged = []
        for uid in uids:
            result = await self.apply(uid, -entry, "stake_entry", ref, require_funds=True, game_id=game_id,
                                      slot="entry" if game_id else None)
            if result["applied"] or result["duplicate"]:
                charged.append(uid)
                continue
            await self.refund(charged, tier_id, ref, game_id=game_id, entry=entry)
            if result.get("conflict"):
                raise WalletConflict("This table could not be started. Please try again.")
            raise InsufficientCoins(uid, entry)
        return charged

    async def settle(self, uid, action, amount, ref, game_id=None):
        """Give one player their stake outcome ("win" or "refund"), at most one of the two ever."""
        reason = STAKE_REASONS[action]
        return await self.apply(uid, amount, reason, ref, game_id=game_id, slot="coin" if game_id else None,
                                excludes=[other for other in STAKE_REASONS.values() if other != reason])

    async def close_uncharged(self, uid, ref, game_id):
        """Record that a player of a start that was given up was never charged, which also stops a delayed
        charge from still going through. False when they were charged (or the outcome is already recorded)."""
        receipt = f"settlement_receipts.{game_id}"
        result = await self._users.update_one(
            self._user(uid, {f"{receipt}.entry": {"$exists": False}, f"{receipt}.coin": {"$exists": False},
                             "wallet_keys": {"$ne": f"stake_entry:{ref}"}}),
            {"$set": {f"{receipt}.coin": "none", f"{receipt}.at": self.clock().timestamp()}})
        return bool(result.matched_count)

    async def stake_evidence(self, uid, ref, game_id=None):
        """What is proven about one player's stake. ``complete``: their key list was never shortened, so a key
        that is not in it was never used."""
        fields = {"_id": 0, "wallet_keys": 1, "wallet_outbox": 1}
        if game_id:
            fields[f"settlement_receipts.{game_id}"] = 1
        doc = await self._users.find_one(self._user(uid), fields)
        found = doc or {}
        receipt = (found.get("settlement_receipts") or {}).get(game_id) or {} if game_id else {}
        keys = found.get("wallet_keys") or []
        waiting = {e["key"] for e in found.get("wallet_outbox") or []}

        async def seen(reason):
            key = f"{reason}:{ref}"
            return key in keys or key in waiting or await self.ledger_entry(uid, key) is not None

        coin = receipt.get("coin")
        return {
            "account": doc is not None, "complete": doc is not None and len(keys) < KEY_HISTORY, "closed": coin == "none",
            "entry": "entry" in receipt or await seen("stake_entry"),
            **{action: coin == reason or await seen(reason) for action, reason in STAKE_REASONS.items()},
        }

    async def check_outcome(self, uid, action, amount, ref, game_id):
        """Verify a stored stake outcome and its history entry: "ok", "retry" or a reason it needs review."""
        key = f"{STAKE_REASONS[action]}:{ref}"
        conflicts = await self.flush_ledger(uid)
        if key in conflicts:
            return "ledger_mismatch"
        evidence = await self.stake_evidence(uid, ref, game_id)
        other = next(a for a in STAKE_REASONS if a != action)
        if evidence[other]:
            return "conflicting_outcome"
        if not evidence[action]:
            return "retry"
        saved = await self.ledger_entry(uid, key)
        if saved is None:
            return "ledger_missing"  # applied by an older version that stopped before writing its entry
        return "ok" if saved.get("amount") == amount else "ledger_mismatch"

    async def refund(self, uids, tier_id, ref, *, game_id=None, entry=None):
        entry = STAKE_TIERS[tier_id]["entry"] if entry is None else entry
        for uid in uids:
            await self.settle(uid, "refund", entry, ref, game_id)

    async def refund_if_charged(self, uids, tier_id, ref):
        """Recovery of a start saved by an older version: refund only players whose entry was taken."""
        charged = [uid for uid in uids if uid and (await self.stake_evidence(uid, ref))["entry"]]
        await self.refund(charged, tier_id, ref)
        return charged
