"""Shared server heartbeat (v1.2.0 Phase 2B): backend downtime never counts against a player's timer.

One small document per environment in ``admin_state`` (``_id: "<env>:heartbeat"``), never one per match:

    {_id, env, boot_id, started_at, alive_at, stopped_at, carry: {match id: time}, interval}

- The running backend stores ``alive_at`` every ``INTERVAL`` seconds (only while it still owns the document:
  the write is conditional on its ``boot_id``).
- A graceful shutdown first holds every match (no move, timer or bot after this point), then stores
  ``stopped_at``.
- At startup the previous document is read **before** this backend writes its own. The moment the previous
  backend stopped is ``stopped_at`` (graceful: exact) or, after a crash, its last confirmed ``alive_at`` plus
  one interval (the latest it could have stopped without storing another beat), so the credit is never larger
  than the real downtime; a player may lose up to one interval. Each held match's remaining time is measured
  from that moment instead of from now (GameService._recovery_clock), or from the match's own later stored
  activity.
- ``carry`` makes recovery idempotent: while matches are still held after a restart, the new document keeps,
  for each of them, the moment it is measured from, so a crash during recovery measures it from the same
  moment again (no credit lost, none repeated). A match whose restored clock was stored has
  ``clock_at`` (written with it) and is no longer listed; a later restart never measures it from before that.

Missing, unreadable-as-time, future or stale records give no reference: the downtime then counts as before
(never extra time). Every recovered clock is also capped at its full length (game_service).
"""
from datetime import datetime, timezone

INTERVAL = 2.0
MAX_CREDIT_SECONDS = 7 * 24 * 3600  # an older record is stale: no credit (the downtime counts)
FUTURE_TOLERANCE_SECONDS = 5.0


def key(env):
    return f"{env or 'default'}:heartbeat"


def iso(timestamp):
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def stamp(value):
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.timestamp()


def _checked(value, now):
    """(timestamp or None, problem or None) for one stored time."""
    ref = stamp(value)
    if ref is None:
        return None, "invalid"
    if ref > now + FUTURE_TOLERANCE_SECONDS:
        return None, "invalid"  # in the future: never trusted
    if now - ref > MAX_CREDIT_SECONDS:
        return None, "stale"
    return min(ref, now), None


def previous_stop(doc, now):
    """From the previous backend's document, read at startup: (reference, carried, why).

    reference: when it stopped (stopped_at, else its last alive_at), or None. carried: {match id: reference}
    for the matches it was itself still holding after a restart (they are measured from the older reference
    it carried, so a crash during recovery never loses or repeats a credit)."""
    if not doc:
        return None, {}, "missing"
    ref, why = None, "invalid"
    for field, kind in (("stopped_at", "graceful"), ("alive_at", "crash")):
        if doc.get(field) is not None:
            ref, problem = _checked(doc[field], now)
            why = problem or kind
            if ref is not None and kind == "crash":
                ref = min(ref + INTERVAL, now)  # it may have run until just before its next beat
            break
    carried = {}
    if isinstance(doc.get("carry"), dict):
        for gid, value in doc["carry"].items():
            carry, _problem = _checked(value, now)
            if carry is not None:  # an unusable entry: that match falls back to ``reference``
                carried[str(gid)] = carry
    return ref, carried, why


def carry_of(carry):
    """{match id: timestamp} -> the stored form."""
    return {gid: iso(ref) for gid, ref in sorted(carry.items())}


def fresh(env, boot_id, now, carry):
    """The new backend's document (written once the previous one has been read)."""
    return {"env": env, "boot_id": boot_id, "started_at": iso(now), "alive_at": iso(now), "stopped_at": None,
            "carry": carry_of(carry), "interval": INTERVAL}
