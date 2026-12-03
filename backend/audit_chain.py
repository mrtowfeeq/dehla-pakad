"""Hash-chained administrative audit records.

Each new record gets ``seq`` (1, 2, 3 ... per environment), ``prev_hash`` (the previous record's hash)
and ``hash`` (SHA-256 of the record's canonical JSON, including ``prev_hash``). A unique index on
(env, seq) stops two writers from both taking the same place. Changing, removing or inserting a record
in the middle of the chain breaks the hashes after it, which ``verify`` reports.

Limits: anyone who can write to the database can rebuild the whole chain, so this detects accidental
or partial changes and missing records, not a determined database administrator. Removing the newest
records leaves a shorter chain that is still valid, so that is not detected either. ``verify`` checks only
the newest ``limit`` records; the link from the oldest checked record to the one before it is not checked. Records written by
an older release (no ``seq``) are reported as unchained, never as a failure.
"""

import asyncio
import contextvars
import hashlib
import json
import logging

from pymongo.errors import DuplicateKeyError

log = logging.getLogger(__name__)

# The current HTTP request's ID (set by the request middleware), stored on audit records.
request_id_var = contextvars.ContextVar("admin_request_id", default=None)

CHAIN_FIELDS = ("seq", "prev_hash", "hash")
GENESIS = "0" * 64
_locks: dict[str, asyncio.Lock] = {}


def record_hash(record):
    body = {key: value for key, value in record.items() if key not in {"_id", "hash"}}
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _plain(record):
    """The record as plain JSON values (datetimes become strings), so what is stored is exactly what
    was hashed: MongoDB would otherwise return datetimes changed (no time zone, milliseconds only)."""
    return json.loads(json.dumps(record, ensure_ascii=False, default=str))


async def append(collection, record, env):
    """Insert ``record`` at the end of the environment's chain. Falls back to an unchained insert
    (flagged ``chain_error``) rather than losing the audit record if the chain cannot be read.
    Raises if the record cannot be stored at all, so the caller does not go on without it."""
    record = _plain(record)
    lock = _locks.setdefault(env, asyncio.Lock())
    async with lock:
        for _ in range(5):
            try:
                last = await collection.find(
                    {"env": env, "seq": {"$exists": True}}, {"_id": 0, "seq": 1, "hash": 1}
                ).sort("seq", -1).limit(1).to_list(1)
            except Exception as exc:  # noqa: BLE001 - never lose the record itself
                log.warning("audit chain unavailable, storing an unchained record (%s)", type(exc).__name__)
                await collection.insert_one({**record, "chain_error": True})
                return
            previous = last[0] if last else None
            chained = {**record, "seq": (previous["seq"] + 1) if previous else 1,
                       "prev_hash": previous["hash"] if previous else GENESIS}
            chained["hash"] = record_hash(chained)
            try:
                await collection.insert_one(chained)
                return
            except DuplicateKeyError:
                # Another process took this place; read the new end and try again.
                continue
        log.warning("audit chain contended, storing an unchained record")
        await collection.insert_one({**record, "chain_error": True})


async def verify(collection, env, *, limit=20000):
    """Check the newest ``limit`` chained records. Returns a summary, never the records."""
    rows = await collection.find(
        {"env": env, "seq": {"$exists": True}}, {"_id": 0}
    ).sort("seq", -1).limit(limit).to_list(limit)
    rows.reverse()
    problems = []
    for index, row in enumerate(rows):
        if record_hash(row) != row.get("hash"):
            problems.append({"seq": row.get("seq"), "problem": "record changed"})
        if index:
            before = rows[index - 1]
            if row.get("seq") == before.get("seq"):
                problems.append({"seq": row.get("seq"), "problem": "two records share this position"})
            elif row.get("seq") != before.get("seq", 0) + 1:
                problems.append({"seq": row.get("seq"), "problem": f"missing records after {before.get('seq')}"})
            elif row.get("prev_hash") != before.get("hash"):
                problems.append({"seq": row.get("seq"), "problem": "link to the previous record broken"})
        elif row.get("seq") == 1 and row.get("prev_hash") != GENESIS:
            problems.append({"seq": 1, "problem": "first record has an unexpected link"})
        if len(problems) >= 50:
            break
    unchained = await collection.count_documents({"env": env, "seq": {"$exists": False}})
    total = await collection.count_documents({"env": env, "seq": {"$exists": True}})
    return {
        "status": "ok" if not problems else "broken",
        "checked": len(rows),
        "total_chained": total,
        "limit": limit,
        # At most 50 problems are listed; checking stops there.
        "problems_truncated": len(problems) >= 50,
        "first_seq": rows[0]["seq"] if rows else None,
        "last_seq": rows[-1]["seq"] if rows else None,
        # Older records lie before the checked window and are not covered by this run.
        "window_complete": bool(rows) and rows[0].get("seq") == 1,
        "unchained_records": unchained,
        "problems": problems,
    }
