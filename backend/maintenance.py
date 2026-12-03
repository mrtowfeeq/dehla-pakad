"""Persistent administrative maintenance (v1.2.0).

One document per environment in ``admin_state`` (``<env>:maintenance``) says whether new matches may start:

    operational  everything open
    scheduled    open until ``starts_at``; from then on it counts as active, whether or not a background
                 task has stored that yet (``effective``), so the start time never depends on a timer
    active       no new rooms, joins, bots, matchmaking or match starts; running matches go on

It never ends by itself: only an administrator (or the server-console recovery tool) reopens it.
``expected_end`` is shown to players and nothing else. This is separate from the deploy drain in
server.py, which lives in memory only: neither one ever changes the other.

Every change is a compare-and-set on ``rev``, so two administrators (or a double click) can never overwrite
each other: the later one gets ``StaleRevision``.
"""

from datetime import datetime, timezone

from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

STATES = ("operational", "scheduled", "active")
# What happens to matches already running while maintenance is active (v1.2.0 Phase 2B):
#   drain  they go on to their end (the original behaviour, and the default)
#   pause  every one of them is frozen with a "maintenance" pause hold (match_pause.py)
MODES = ("drain", "pause")
REASON_MAX = 300
DEFAULT_REASON = "Scheduled maintenance"


class StaleRevision(Exception):
    """The maintenance state changed since it was read."""


class InvalidChange(ValueError):
    """The requested change is not allowed from the current state."""


def state_id(env):
    return f"{env}:maintenance"


def now_iso(now=None):
    now = now or datetime.now(timezone.utc)
    return now.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def parse_time(value):
    """An ISO time (with a zone) as an aware datetime, or None."""
    if not value:
        return None
    if isinstance(value, datetime):
        stamp = value
    else:
        try:
            stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return None
    if stamp.tzinfo is None:
        return None
    return stamp.astimezone(timezone.utc)


def blank():
    return {"state": "operational", "rev": 0, "reason": None, "starts_at": None, "expected_end": None,
            "activated_at": None, "changed_at": None, "changed_by": None, "mode": "drain"}


def normalize(doc):
    """A stored document with every field present. An unreadable state is treated as active (fail closed)."""
    merged = {**blank(), **{k: v for k, v in (doc or {}).items() if k != "_id"}}
    if merged["state"] not in STATES:
        merged["state"] = "active"
    if merged.get("mode") is None:
        merged["mode"] = "drain"  # stored before Phase 2B
    elif merged["mode"] not in MODES:
        merged["mode"] = "pause"  # unreadable: fail closed (matches stay frozen)
    return merged


def desired_mode(doc, now=None):
    """What running matches must do now: "pause" only while maintenance is in force in pause mode."""
    doc = normalize(doc)
    return doc["mode"] if effective(doc, now) == "active" else "drain"


def effective(doc, now=None):
    """The state in force at ``now``: a scheduled window whose start has passed is active."""
    doc = normalize(doc)
    if doc["state"] == "scheduled":
        starts = parse_time(doc.get("starts_at"))
        if starts is None or starts <= (now or datetime.now(timezone.utc)):
            return "active"
    return doc["state"]


def clean_reason(reason):
    text = " ".join(str(reason or "").split())
    if len(text) > REASON_MAX:
        raise InvalidChange(f"The reason can have at most {REASON_MAX} characters")
    return text or DEFAULT_REASON


def _mode(mode):
    if mode is None:
        return "drain"
    if mode not in MODES:
        raise InvalidChange("Choose drain or pause for the running matches")
    return mode


def planned(doc, action, *, reason=None, starts_at=None, expected_end=None, now=None, actor=None, mode=None):
    """The fields a change sets, checked against the current document. Raises InvalidChange."""
    now = now or datetime.now(timezone.utc)
    doc = normalize(doc)
    current = effective(doc, now)
    end = parse_time(expected_end) if expected_end else None
    if expected_end and end is None:
        raise InvalidChange("The expected end must be a date and time with a time zone")
    base = {"changed_at": now_iso(now), "changed_by": actor}
    if action == "schedule":
        if current == "active":
            raise InvalidChange("Maintenance is already active")
        start = parse_time(starts_at)
        if start is None:
            raise InvalidChange("The start must be a date and time with a time zone")
        if start <= now:
            raise InvalidChange("The start must be in the future (use Start now instead)")
        if end is not None and end <= start:
            raise InvalidChange("The expected end must be after the start")
        return {**base, "state": "scheduled", "reason": clean_reason(reason), "starts_at": now_iso(start),
                "expected_end": now_iso(end) if end else None, "activated_at": None, "mode": _mode(mode)}
    if action == "activate":
        if current == "active":
            raise InvalidChange("Maintenance is already active")
        if end is not None and end <= now:
            raise InvalidChange("The expected end must be in the future")
        return {**base, "state": "active", "reason": clean_reason(reason if reason is not None else doc["reason"]),
                "starts_at": doc["starts_at"] if doc["state"] == "scheduled" else now_iso(now),
                "expected_end": now_iso(end) if end else (doc["expected_end"] if reason is None else None),
                "activated_at": now_iso(now),
                "mode": _mode(mode) if mode is not None or doc["state"] != "scheduled" else doc["mode"]}
    if action == "start_due":
        # The background task storing that a scheduled window has begun. Nothing else changes.
        if doc["state"] != "scheduled" or current != "active":
            raise InvalidChange("No scheduled maintenance is due")
        return {**base, "state": "active", "activated_at": now_iso(now)}
    if action == "update":
        if current == "operational":
            raise InvalidChange("Maintenance is not scheduled or active")
        if end is not None and doc["state"] == "scheduled":
            start = parse_time(doc["starts_at"])
            if start and end <= start:
                raise InvalidChange("The expected end must be after the start")
        return {**base, "reason": clean_reason(reason if reason is not None else doc["reason"]),
                "expected_end": now_iso(end) if end else None}
    if action == "pause_all":
        if current != "active":
            raise InvalidChange("Matches can only be paused while maintenance is active")
        if doc["mode"] == "pause":
            raise InvalidChange("Running matches are already paused for maintenance")
        return {**base, "mode": "pause"}
    if action == "resume_all":
        if doc["mode"] != "pause":
            raise InvalidChange("Running matches are not paused for maintenance")
        return {**base, "mode": "drain"}
    if action == "reopen":
        if doc["state"] == "operational":
            raise InvalidChange("Maintenance is not scheduled or active")
        # Reopening also ends the maintenance pause (an administrator's individual pause stays).
        return {**base, "state": "operational", "reason": None, "starts_at": None, "expected_end": None,
                "activated_at": None, "mode": "drain"}
    raise InvalidChange("Unknown maintenance action")


async def load(collection, env):
    """The stored document (normalized). Raises if it cannot be read: callers fail closed."""
    return normalize(await collection.find_one({"_id": state_id(env)}))


async def store(collection, env, expected_rev, fields):
    """Compare-and-set: apply ``fields`` only if the document is still at ``expected_rev``."""
    update = {"$set": {**fields, "env": env}, "$inc": {"rev": 1}}
    query = {"_id": state_id(env), "rev": expected_rev}
    try:
        doc = await collection.find_one_and_update(
            query, update, upsert=expected_rev == 0, return_document=ReturnDocument.AFTER)
    except DuplicateKeyError:
        doc = None  # the document exists with another revision
    if doc is None:
        raise StaleRevision("The maintenance state was changed meanwhile. Reload and try again.")
    return normalize(doc)


def public_view(doc, now=None):
    """What every player may see."""
    doc = normalize(doc)
    state = effective(doc, now)
    return {"state": state, "reason": doc["reason"] if state != "operational" else None,
            "starts_at": doc["starts_at"] if state != "operational" else None,
            "expected_end": doc["expected_end"] if state != "operational" else None,
            "mode": doc["mode"] if state != "operational" else "drain"}


def player_message(doc, now=None):
    """The refusal shown to a player while maintenance is active."""
    reason = normalize(doc)["reason"] or DEFAULT_REASON
    return f"New matches are paused for maintenance: {reason}. Matches already in progress are not affected."
