"""A small in-memory MongoDB for tests, strict where it matters for settlement:

* an unsupported query or update operator raises instead of being ignored (an ignored guard would let a
  broken duplicate check pass);
* projections are applied, so code that reads a field it did not ask for fails here too;
* a missing field and a field holding null are different for ``$exists``;
* unique indexes are enforced for inserts and upserts;
* every write calls ``hook(when, label, payload)`` before and after it is applied. Raising in "before" is a
  crash before the write; raising in "after" is a write that was stored but whose reply was lost.

Each operation is atomic, like one MongoDB document update, and yields to other tasks before it runs.
It cannot replace tests against a real replica set (elections, write concerns, real index builds).
"""
import asyncio
import copy

from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

MISSING = object()
_sleep = asyncio.sleep  # kept, so a test that replaces asyncio.sleep does not stop the database


class Crash(BaseException):
    """The process stops here. Not an Exception, so application error handling cannot swallow it."""


def get_path(doc, path):
    value = doc
    parts = path.split(".")
    for index, part in enumerate(parts):
        if isinstance(value, list):
            if part.isdigit():
                value = value[int(part)] if int(part) < len(value) else MISSING
                if value is MISSING:
                    return MISSING
                continue
            found = [get_path(item, ".".join(parts[index:])) for item in value if isinstance(item, dict)]
            found = [item for item in found if item is not MISSING]
            return found if found else MISSING
        if not isinstance(value, dict) or part not in value:
            return MISSING
        value = value[part]
    return value


def _equal(actual, expected):
    if expected is None:
        return actual is MISSING or actual is None
    if actual is MISSING:
        return False
    if isinstance(actual, list) and not isinstance(expected, list):
        return expected in actual
    return actual == expected


def _ordered(actual, operand, test):
    if actual is MISSING or actual is None or isinstance(actual, (list, dict)):
        return False
    return (isinstance(actual, str) == isinstance(operand, str)) and test(actual, operand)


_OPERATORS = {
    "$eq": lambda a, x: _equal(a, x),
    "$ne": lambda a, x: not _equal(a, x),
    "$in": lambda a, x: any(_equal(a, item) for item in x),
    "$nin": lambda a, x: not any(_equal(a, item) for item in x),
    "$exists": lambda a, x: (a is not MISSING) == bool(x),
    "$gt": lambda a, x: _ordered(a, x, lambda p, q: p > q),
    "$gte": lambda a, x: _ordered(a, x, lambda p, q: p >= q),
    "$lt": lambda a, x: _ordered(a, x, lambda p, q: p < q),
    "$lte": lambda a, x: _ordered(a, x, lambda p, q: p <= q),
}


def matches(doc, query):
    for field, expected in query.items():
        if field == "$or":
            if not any(matches(doc, option) for option in expected):
                return False
        elif field == "$and":
            if not all(matches(doc, option) for option in expected):
                return False
        elif field.startswith("$"):
            raise NotImplementedError(f"query operator {field}")
        else:
            actual = get_path(doc, field)
            if isinstance(expected, dict) and expected and all(k.startswith("$") for k in expected):
                for operator, operand in expected.items():
                    if operator not in _OPERATORS:
                        raise NotImplementedError(f"query operator {operator}")
                    if not _OPERATORS[operator](actual, operand):
                        return False
            elif not _equal(actual, expected):
                return False
    return True


def set_path(doc, path, value):
    parts = path.split(".")
    for part in parts[:-1]:
        doc = doc[int(part)] if isinstance(doc, list) else doc.setdefault(part, {})
    if isinstance(doc, list):
        doc[int(parts[-1])] = copy.deepcopy(value)
    else:
        doc[parts[-1]] = copy.deepcopy(value)


def apply_update(doc, update):
    """Apply a whole update or, when any part is invalid, none of it."""
    paths = [path for operator, fields in update.items() if operator != "$setOnInsert" for path in fields]
    for i, first in enumerate(paths):
        for second in paths[i + 1:]:
            if first == second or first.startswith(second + ".") or second.startswith(first + "."):
                raise ValueError(f"conflicting update paths {first} and {second}")
    result = copy.deepcopy(doc)
    for operator, fields in update.items():
        for path, value in fields.items():
            current = get_path(result, path)
            if operator == "$set":
                set_path(result, path, value)
            elif operator == "$unset":
                parent = get_path(result, path.rsplit(".", 1)[0]) if "." in path else result
                if isinstance(parent, dict):
                    parent.pop(path.rsplit(".", 1)[-1], None)
            elif operator == "$inc":
                if current is None:
                    raise TypeError(f"$inc on null field {path}")
                set_path(result, path, (0 if current is MISSING else current) + value)
            elif operator == "$max":
                if current is MISSING or current is None or value > current:
                    set_path(result, path, value)
            elif operator == "$push":
                spec = value if isinstance(value, dict) and "$each" in value else {"$each": [value]}
                if set(spec) - {"$each", "$slice"}:
                    raise NotImplementedError(f"$push {spec}")
                items = ([] if current is MISSING else list(current)) + list(spec["$each"])
                set_path(result, path, items[spec["$slice"]:] if "$slice" in spec else items)
            elif operator == "$pull":
                if current is not MISSING:
                    keep = [item for item in current
                            if not (matches(item, value) if isinstance(value, dict) else item == value)]
                    set_path(result, path, keep)
            elif operator != "$setOnInsert":
                raise NotImplementedError(f"update operator {operator}")
    doc.clear()
    doc.update(result)


def _include(value, tree):
    if isinstance(value, list):
        return [_include(item, tree) for item in value if isinstance(item, dict)]
    out = {}
    for key, rest in tree.items():
        if isinstance(value, dict) and key in value:
            if not rest:
                out[key] = copy.deepcopy(value[key])
            elif isinstance(value[key], (dict, list)):
                out[key] = _include(value[key], rest)
    return out


def project(doc, projection):
    if doc is None:
        return None
    fields = {k: v for k, v in (projection or {}).items() if k != "_id"}
    if not fields:
        return copy.deepcopy(doc)
    if all(fields.values()):
        tree = {}
        for path in fields:
            node = tree
            for part in path.split("."):
                node = node.setdefault(part, {})
        return _include(doc, tree)
    if any(fields.values()):
        raise ValueError("a projection cannot mix included and excluded fields")
    out = copy.deepcopy(doc)
    for path in fields:
        parent = get_path(out, path.rsplit(".", 1)[0]) if "." in path else out
        if isinstance(parent, dict):
            parent.pop(path.rsplit(".", 1)[-1], None)
    return out


def _expression(doc, expr):
    """The few aggregation expressions the app uses: "$field", {"$add": [...]} and {"$ifNull": [a, b]}."""
    if isinstance(expr, str) and expr.startswith("$"):
        value = get_path(doc, expr[1:])
        return None if value is MISSING else value
    if isinstance(expr, dict):
        (operator, args), = expr.items()
        if operator == "$add":
            return sum(_expression(doc, a) or 0 for a in args)
        if operator == "$ifNull":
            value = _expression(doc, args[0])
            return _expression(doc, args[1]) if value is None else value
        raise NotImplementedError(f"expression {operator}")
    return expr


def _pipeline(docs, stages):
    docs = [copy.deepcopy(d) for d in docs]
    for stage in stages:
        (name, spec), = stage.items()
        if name == "$match":
            docs = [d for d in docs if matches(d, spec)]
        elif name == "$addFields":
            for d in docs:
                for field, expr in spec.items():
                    set_path(d, field, _expression(d, expr))
        elif name == "$sort":
            docs = Cursor(docs).sort(list(spec.items())).docs
        elif name == "$skip":
            docs = docs[spec:]
        elif name == "$limit":
            docs = docs[:spec]
        elif name == "$project":
            docs = [project(d, spec) for d in docs]
        elif name == "$count":
            docs = [{spec: len(docs)}] if docs else []
        else:
            raise NotImplementedError(f"pipeline stage {name}")
    return docs


class Result:
    def __init__(self, matched=0, upserted_id=None, deleted=0, inserted_id=None):
        self.matched_count = self.modified_count = matched
        self.upserted_id = upserted_id
        self.deleted_count = deleted
        self.inserted_id = inserted_id


class Cursor:
    def __init__(self, docs):
        self.docs = docs

    def __aiter__(self):
        self._it = iter(self.docs)
        return self

    async def __anext__(self):
        await _sleep(0)
        try:
            return copy.deepcopy(next(self._it))
        except StopIteration:
            raise StopAsyncIteration

    def sort(self, field, direction=1):
        for name, order in reversed(field if isinstance(field, list) else [(field, direction)]):
            def value(doc, name=name):
                found = get_path(doc, name)
                if found is MISSING or found is None:
                    return (-1, 0)
                return (0, found) if isinstance(found, (int, float)) else (1, str(found))
            self.docs.sort(key=value, reverse=order == -1)
        return self

    def skip(self, n):
        self.docs = self.docs[n:]
        return self

    def limit(self, n):
        self.docs = self.docs[:n]
        return self

    async def to_list(self, length=None):
        await _sleep(0)
        return copy.deepcopy(self.docs if length is None else self.docs[:length])


class Collection:
    def __init__(self, docs=None, unique=(), name="", hook=None):
        self.docs = [copy.deepcopy(d) for d in (docs or [])]
        self.unique = [tuple(unique)] if unique and isinstance(unique[0], str) else [tuple(u) for u in unique]
        self.name = name
        self.hook = hook
        self.reads = self.writes = 0

    async def _call(self, when, operation, payload):
        if self.hook:
            result = self.hook(when, f"{self.name}.{operation}", payload)
            if asyncio.iscoroutine(result):
                await result

    async def _write(self, operation, payload, work):
        await _sleep(0)
        await self._call("before", operation, payload)
        self.writes += 1
        result = work()
        await self._call("after", operation, payload)
        return result

    def _first(self, query):
        return next((d for d in self.docs if matches(d, query)), None)

    def _check_unique(self, doc, ignore=None):
        for fields in self.unique:
            key = [get_path(doc, f) for f in fields]
            if any(d is not ignore and [get_path(d, f) for f in fields] == key for d in self.docs):
                raise DuplicateKeyError("duplicate key")

    def _change(self, doc, update):
        changed = copy.deepcopy(doc)
        apply_update(changed, update)
        self._check_unique(changed, ignore=doc)
        doc.clear()
        doc.update(changed)

    def _insert(self, doc):
        self._check_unique(doc)
        self.docs.append(copy.deepcopy(doc))
        return len(self.docs)

    def _upsert(self, query, update):
        doc = {}
        for field, value in query.items():
            if not field.startswith("$") and not (isinstance(value, dict) and any(k.startswith("$") for k in value)):
                set_path(doc, field, value)
        for path, value in update.get("$setOnInsert", {}).items():
            set_path(doc, path, value)
        apply_update(doc, update)
        return self._insert(doc)

    async def find_one(self, query, projection=None):
        await _sleep(0)
        await self._call("read", "find_one", query)
        self.reads += 1
        return project(self._first(query), projection)

    def find(self, query=None, projection=None):
        self.reads += 1
        return Cursor([project(d, projection) for d in self.docs if matches(d, query or {})])

    def aggregate(self, pipeline):
        self.reads += 1
        return Cursor(_pipeline(self.docs, pipeline))

    async def count_documents(self, query, **_):
        self.reads += 1
        return sum(1 for d in self.docs if matches(d, query))

    async def insert_one(self, doc):
        return await self._write("insert_one", doc, lambda: Result(inserted_id=self._insert(doc)))

    async def update_one(self, query, update, upsert=False):
        def work():
            doc = self._first(query)
            if doc is not None:
                self._change(doc, update)
                return Result(matched=1)
            return Result(upserted_id=self._upsert(query, update)) if upsert else Result()
        return await self._write("update_one", update, work)

    async def update_many(self, query, update):
        def work():
            found = [d for d in self.docs if matches(d, query)]
            for doc in found:
                self._change(doc, update)
            return Result(matched=len(found))
        return await self._write("update_many", update, work)

    async def find_one_and_update(self, query, update, projection=None, return_document=ReturnDocument.BEFORE,
                                  upsert=False):
        def work():
            doc = self._first(query)
            if doc is None:
                if upsert:
                    self._upsert(query, update)
                    if return_document == ReturnDocument.AFTER:
                        return project(self.docs[-1], projection)
                return None
            before = copy.deepcopy(doc)
            self._change(doc, update)
            return project(doc if return_document == ReturnDocument.AFTER else before, projection)
        return await self._write("find_one_and_update", update, work)

    async def delete_one(self, query):
        def work():
            doc = self._first(query)
            if doc is None:
                return Result()
            self.docs.remove(doc)
            return Result(deleted=1)
        return await self._write("delete_one", query, work)

    async def delete_many(self, query):
        def work():
            found = [d for d in self.docs if matches(d, query)]
            self.docs = [d for d in self.docs if d not in found]
            return Result(deleted=len(found))
        return await self._write("delete_many", query, work)


# The unique indexes settlement relies on (server.SETTLEMENT_UNIQUE_INDEXES).
UNIQUE = {
    "users": ("env", "user_id"), "games": ("env", "id"), "matches": ("env", "game_id"), "rooms": ("env", "code"),
    "coin_ledger": ("env", "user_id", "key"), "medal_awards": ("env", "user_id", "key"),
    "progression_events": ("env", "user_id", "id"), "cancelled_matches": ("env", "game_id"),
    "admin_state": ("_id",), "match_pause_requests": ("env", "id"),
}
NAMES = ("users", "games", "matches", "rooms", "game_events", "coin_ledger", "medal_awards", "progression_events",
         "spectator_sessions", "invitations", "chat_messages", "admin_audit_logs", "cancelled_matches", "admin_state",
         "match_pause_requests")


class Database:
    """Every collection of the app. ``snapshot()`` is what survives a crash: ``Database(snapshot)`` restores it."""

    def __init__(self, data=None):
        self.hook = None
        for name in NAMES:
            setattr(self, name, Collection((data or {}).get(name), UNIQUE.get(name, ()), name, self._hook))

    def _hook(self, when, label, payload):
        return self.hook(when, label, payload) if self.hook else None

    def snapshot(self):
        return {name: copy.deepcopy(getattr(self, name).docs) for name in NAMES}
