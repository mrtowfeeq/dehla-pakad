"""Outbound WebSocket messages: one bounded queue and at most one writer task per connection.

Why: awaiting ``ws.send_json`` directly lets one slow or half-open client hold up whoever is sending: the
acting player, turn timers, bots, settlement and medals (some of them inside the per-match lock), and the
voice room lock. ``enqueue`` never waits for the network; the connection's writer delivers in order.

Guarantees
- Order: messages to one connection are written in the order they were enqueued, by a single writer.
- Snapshots: ``game_state``, ``spectator_state`` and ``admin_private_cards`` carry the complete current view,
  so a newer one for the same match replaces an older one still waiting in the queue (it is appended at the
  end, after everything enqueued before it). The payload is serialized when it is enqueued, so a queued
  snapshot can never change afterwards. A client therefore never receives an older snapshot after a newer one.
- Nothing is dropped silently: when a connection cannot keep up (too many or too large waiting messages, or one
  write takes longer than WRITE_TIMEOUT) the connection is declared dead and closed with 1013. The client
  reconnects and resynchronizes the authoritative state (``hello``/``sync_game``); wallet, medals, progression
  events and match results are stored and reloaded on reconnect.
- Bounded: at most one writer task per connection, alive only while messages are waiting. The registry holds
  connections weakly; ``discard`` ends one deterministically when its endpoint ends. Besides each
  connection's own limits, all queues together hold at most MAX_TOTAL_QUEUED_BYTES: beyond it the connections
  with the most waiting are closed (1013) first, so a crowd of slow clients cannot exhaust memory.
- Closing: ``aclose`` runs once per connection (concurrent callers wait for the same close); the writer is
  stopped and awaited before the close frame, so a write and a close never overlap.
"""
import asyncio
import json
import logging
import time
import types
import weakref
from collections import deque

from perf_metrics import METRICS

try:  # the real connection type: written as pre-serialized text
    from starlette.websockets import WebSocket as _StarletteWebSocket
except Exception:  # pragma: no cover - starlette is always installed with FastAPI
    _StarletteWebSocket = ()

log = logging.getLogger("dehla.ws")

MAX_QUEUED_MESSAGES = 256
MAX_QUEUED_BYTES = 2 * 1024 * 1024
MAX_TOTAL_QUEUED_BYTES = 64 * 1024 * 1024  # every connection's queue together (one worker process)
# One frame. Below the 20 s + 20 s keepalive that would otherwise be the only way to notice a dead peer.
WRITE_TIMEOUT = 15.0
CLOSE_TIMEOUT = 2.0
SLOW_CONSUMER_CLOSE = 1013  # "try again later": the client reconnects and resynchronizes
SNAPSHOT_TYPES = frozenset({"game_state", "spectator_state", "admin_private_cards"})
# Reasons for which the server itself ends the connection (the endpoint then sends the close frame).
SERVER_CLOSED_REASONS = frozenset({"slow_consumer", "send_timeout", "memory_pressure"})


class _Entry:
    __slots__ = ("text", "key", "size", "queued_at")

    def __init__(self, text, key):
        self.text, self.key, self.size = text, key, len(text)
        self.queued_at = time.perf_counter()


class _Budget:
    """Bytes waiting in all outboxes. Each outbox keeps its own share in a cell that is released when the
    outbox is collected, so the total can never drift upwards."""
    total = 0


_outboxes: "weakref.WeakSet[Outbox]" = weakref.WeakSet()


def _release(cell):
    _Budget.total -= cell[0]
    cell[0] = 0


def total_queued_bytes():
    return _Budget.total


class Outbox:
    def __init__(self, ws):
        self._ws = weakref.ref(ws)
        self._items: deque[_Entry] = deque()
        self._snapshots: dict[tuple, _Entry] = {}
        self._live = 0
        self._cell = [0]  # this outbox's queued bytes (see _Budget)
        self._task: asyncio.Task | None = None
        self._writing = False
        self._idle: asyncio.Event | None = None
        self._close_task: asyncio.Task | None = None
        self.dead = False
        self.close_reason = None
        self.close_code = None
        self._listeners = []
        _outboxes.add(self)
        weakref.finalize(self, _release, self._cell)

    @property
    def _bytes(self):
        return self._cell[0]

    def _account(self, delta):
        self._cell[0] += delta
        _Budget.total += delta

    # ---------- producers (never wait for the network) ----------
    def enqueue(self, message):
        """Queue one message. False when it was not queued: the connection is dead (or has just been declared
        dead because it cannot keep up), or the message cannot be serialized."""
        if self.dead:
            return False
        try:
            text = json.dumps(message, separators=(",", ":"), ensure_ascii=False)
        except (TypeError, ValueError) as exc:
            log.warning("outbound message not serializable (%s, %s)", message.get("type") if isinstance(message, dict)
                        else type(message).__name__, type(exc).__name__)
            return False
        key = None
        if isinstance(message, dict) and message.get("type") in SNAPSHOT_TYPES and message.get("game_id"):
            key = (message["type"], message["game_id"])
            # Snapshots are built and queued without awaiting in between, so queue order is the order of the
            # match state they show: the waiting older one is removed (its memory too), this one goes last.
            if self._remove_snapshot(key):
                METRICS.incr("ws.snapshot_coalesced")
        entry = _Entry(text, key)
        if self._live + 1 > MAX_QUEUED_MESSAGES or self._bytes + entry.size > MAX_QUEUED_BYTES:
            self.fail("slow_consumer", SLOW_CONSUMER_CLOSE)
            return False
        if _Budget.total + entry.size > MAX_TOTAL_QUEUED_BYTES:
            _shed(entry.size)
            if self.dead:
                return False
        self._items.append(entry)
        if key is not None:
            self._snapshots[key] = entry
        self._live += 1
        self._account(entry.size)
        METRICS.high_water("ws.outbox_depth_max", self._live)
        METRICS.high_water("ws.outbox_bytes_max", self._bytes)
        METRICS.high_water("ws.outbox_total_bytes_max", _Budget.total)
        self._ensure_writer()
        return True

    def _remove_snapshot(self, key):
        older = self._snapshots.pop(key, None)
        if older is None:
            return False
        self._items.remove(older)  # at most MAX_QUEUED_MESSAGES entries
        self._live -= 1
        self._account(-older.size)
        return True

    def drop_snapshots(self, game_id, types=SNAPSHOT_TYPES):
        """Withdraw waiting (not yet written) snapshots of a match, e.g. when this connection's right to see
        them has just been revoked: nothing built before the revocation is written after it."""
        dropped = sum(1 for kind in types if self._remove_snapshot((kind, game_id)))
        if dropped:
            METRICS.incr("ws.snapshot_withdrawn", dropped)
        return dropped

    @property
    def depth(self):
        return self._live

    def on_dead(self, callback):
        """callback(outbox) once, synchronously, when the connection is declared dead."""
        if self.dead:
            callback(self)
        else:
            self._listeners.append(callback)

    # ---------- the writer ----------
    def _ensure_writer(self):
        task = self._task
        if task is not None and not task.done():
            return
        if self._idle is None:
            self._idle = asyncio.Event()
        self._idle.clear()
        self._task = asyncio.get_running_loop().create_task(self._run())

    async def _run(self):
        try:
            while self._items:
                entry = self._items.popleft()
                self._live -= 1
                self._account(-entry.size)
                if entry.key is not None and self._snapshots.get(entry.key) is entry:
                    del self._snapshots[entry.key]
                ws = self._ws()
                if ws is None:
                    self.fail("gone", None)
                    return
                self._writing = True
                try:
                    await asyncio.wait_for(_write(ws, entry.text), WRITE_TIMEOUT)
                except asyncio.TimeoutError:
                    self.fail("send_timeout", SLOW_CONSUMER_CLOSE)
                    return
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001 - the connection is gone
                    self.fail("send_failed", None)
                    return
                finally:
                    self._writing = False
                METRICS.observe("ws.delivery", time.perf_counter() - entry.queued_at)
        finally:
            if self._task is asyncio.current_task():
                # A finished writer is not kept: its frame (which held the connection) must not keep this
                # outbox, or the connection, alive through the weak registry.
                self._task = None
            if self._idle is not None and (not self._items or self.dead):
                self._idle.set()

    async def flush(self, timeout):
        """Wait (at most ``timeout``) until everything queued has been written. True when it was."""
        if self.dead:
            return False
        if not self._items and not self._writing:
            return True
        try:
            await asyncio.wait_for(asyncio.shield(self._idle.wait()), timeout)
        except asyncio.TimeoutError:
            return False
        return not self.dead and not self._items

    # ---------- ending ----------
    def fail(self, reason, code):
        """Declare the connection dead: nothing more is queued or written; listeners close it."""
        if self.dead:
            return
        self.dead = True
        self.close_reason, self.close_code = reason, code
        lost = self._live
        self._items.clear()
        self._snapshots.clear()
        self._live = 0
        self._account(-self._bytes)
        METRICS.incr(f"ws.closed.{reason}")
        if lost:
            METRICS.incr("ws.messages_undelivered_on_close", lost)
        if reason in SERVER_CLOSED_REASONS:
            log.warning("closing a slow WebSocket client (%s, %d messages waiting)", reason, lost)
        task = self._task
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()
        if self._idle is not None:
            self._idle.set()
        listeners, self._listeners = self._listeners, []
        for callback in listeners:
            try:
                callback(self)
            except Exception:  # noqa: BLE001
                log.exception("outbox listener failed")

    async def aclose(self, code=1000, *, flush_timeout=0.0):
        """Write what is queued (at most ``flush_timeout``), then close the connection (bounded). Runs once:
        a concurrent or later call waits for the same close, and cancelling a caller never interrupts it."""
        if self._close_task is None:
            self._close_task = asyncio.get_running_loop().create_task(self._close(code, flush_timeout))
        await asyncio.shield(self._close_task)

    async def _close(self, code, flush_timeout):
        if flush_timeout and not self.dead:
            await self.flush(flush_timeout)
        if not self.dead:
            self.fail("closed", code)
        task = self._task
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()
            try:
                await task
            except BaseException:  # noqa: BLE001 - cancelled on purpose
                pass
        ws = self._ws()
        if ws is not None:
            try:
                await asyncio.wait_for(ws.close(code=code), CLOSE_TIMEOUT)
            except Exception:  # noqa: BLE001 - already closed, or the peer is gone
                pass


def _shed(needed):
    """All queues together are over budget: close the connections with the most waiting first."""
    METRICS.incr("ws.memory_pressure")
    for box in sorted(list(_outboxes), key=lambda b: b._bytes, reverse=True):
        if _Budget.total + needed <= MAX_TOTAL_QUEUED_BYTES or box._bytes == 0:
            break
        box.fail("memory_pressure", SLOW_CONSUMER_CLOSE)


async def _write(ws, text):
    if _StarletteWebSocket and isinstance(ws, _StarletteWebSocket):
        await ws.send_text(text)
    else:  # test doubles and other ASGI wrappers
        await ws.send_json(json.loads(text))


_registry: "weakref.WeakKeyDictionary[object, Outbox]" = weakref.WeakKeyDictionary()


def outbox_for(ws):
    """The connection's outbox (created on first use)."""
    box = _registry.get(ws)
    if box is None:
        box = _registry[ws] = Outbox(ws)
    return box


def existing(ws):
    return _registry.get(ws)


def discard(ws):
    """The connection's endpoint has ended: its outbox is ended for good. The (empty, dead) entry stays until
    the connection object itself is collected, so a late send from a handler still in flight is refused
    instead of creating a new outbox and writer for a closed connection."""
    box = _registry.get(ws)
    if box is None:
        box = _registry[ws] = Outbox(ws)
    if not box.dead:
        box.fail("discarded", None)


@types.coroutine
def _one_loop_turn():
    # The same bare yield asyncio.sleep(0) performs, without going through asyncio.sleep: this is a scheduling
    # yield, not a timed wait, and must not interact with code that patches or measures asyncio.sleep.
    yield


async def let_writers_run():
    """Give queued writers one turn of the event loop (they never block the caller)."""
    await _one_loop_turn()


def withdraw(ws, game_id, types=SNAPSHOT_TYPES):
    """Withdraw a connection's waiting snapshots of one match (see Outbox.drop_snapshots)."""
    box = _registry.get(ws)
    return box.drop_snapshots(game_id, types) if box is not None else 0


def send(ws, message):
    """Queue ``message`` for ``ws``; False if the connection is dead."""
    return outbox_for(ws).enqueue(message)


async def send_and_yield(ws, message):
    """Queue, let the writer run once, and report whether the connection is still alive."""
    box = outbox_for(ws)
    if not box.enqueue(message):
        return False
    await let_writers_run()
    return not box.dead
