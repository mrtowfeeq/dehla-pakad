"""Inbound side of one authenticated WebSocket: a reader and two ordered, bounded processing lanes.

Before (server.py receive loop): every message was handled to completion before the next one was read, so a
voice burst or a slow broadcast delayed the same client's game actions and its ping, and while nothing was
read the protocol stopped reading pong frames (keepalive timeout, code 1011).

Now:
- reader: reads, applies the session and rate checks, answers ``ping`` itself (never waits for anything)
  and hands every other message to a lane;
- game lane: everything that is not voice signalling, strictly in arrival order (game actions, deal
  confirmation, sync, spectator join/leave, chat, ...);
- voice lane: voice messages in arrival order. ``voice_join`` / ``voice_leave`` first wait until the game
  lane has handled everything that arrived before them (a spectator joins the match before its voice).

Bounded: two worker tasks per connection for its lifetime; each lane holds at most ``limit`` messages (the
sender is told to slow down beyond that, as the existing rate limits do). Ending: the reader stops, each lane
finishes the message it is handling (a handler is never cancelled half-way) and the ones already received,
for at most DRAIN_SECONDS, then the rest are discarded.
"""
import asyncio
import json
import logging
import time
from collections import deque

from perf_metrics import METRICS

try:
    from starlette.websockets import WebSocket as _StarletteWebSocket
except Exception:  # pragma: no cover - starlette is always installed with FastAPI
    _StarletteWebSocket = ()

log = logging.getLogger("dehla.ws")

GAME_LANE_LIMIT = 64
VOICE_LANE_LIMIT = 256  # a joining desktop's full ICE burst (about 135 signals) plus presence changes
DRAIN_SECONDS = 10.0
# Far above any legitimate message (the largest, a voice offer, is limited to 16 KiB by voice.py) and far below
# what the protocol layer accepts (16 MiB): queued messages can never hold more than limit x this much.
MAX_INBOUND_MESSAGE_CHARS = 64 * 1024
MESSAGE_TOO_LARGE_CLOSE = 1009


class MessageTooLarge(Exception):
    """A received message is larger than MAX_INBOUND_MESSAGE_CHARS: the connection is ended (1009)."""


async def receive_limited(ws):
    """The next JSON message, refused before parsing when it is larger than MAX_INBOUND_MESSAGE_CHARS."""
    if _StarletteWebSocket and isinstance(ws, _StarletteWebSocket):
        text = await ws.receive_text()
        if len(text) > MAX_INBOUND_MESSAGE_CHARS:
            raise MessageTooLarge()
        return json.loads(text)
    return await ws.receive_json()  # test doubles

KNOWN_KINDS = frozenset({
    "ping", "sync_game", "game_action", "deal_complete", "private_lobby_chat", "spectator_join",
    "admin_spectator_join", "spectator_leave", "chat", "reaction", "voice_join", "voice_leave", "voice_offer",
    "voice_answer", "voice_ice_candidate", "voice_mute_changed", "voice_speaking_changed"})


def metric_kind(kind):
    return kind if kind in KNOWN_KINDS else "other"


class _Lane:
    def __init__(self, name, limit):
        self.name, self.limit = name, limit
        self.items = deque()
        self.ready = asyncio.Event()
        self.offered = 0     # messages accepted so far (their order numbers)
        self.handled = 0     # messages finished (or discarded) so far
        self.progress = asyncio.Condition()
        self.stopping = False
        self.deadline = None

    def offer(self, item):
        if self.stopping or len(self.items) >= self.limit:
            return None
        self.offered += 1
        self.items.append((self.offered, item))
        self.ready.set()
        METRICS.high_water(f"ws.lane_depth_max.{self.name}", len(self.items))
        return self.offered

    async def finished(self):
        self.handled += 1
        async with self.progress:
            self.progress.notify_all()

    async def wait_handled(self, number):
        async with self.progress:
            await self.progress.wait_for(lambda: self.handled >= number)


class Connection:
    """``receive()`` -> next message; ``is_replaced()``; ``on_replaced()`` closes; ``allow()`` rate check;
    ``on_ping()``; ``send(message)`` queues for this client; ``handle_game(msg)`` / ``handle_voice(msg)``;
    ``voice_overflow(msg)`` / ``game_overflow(msg)`` -> the message to queue when a lane is full."""

    def __init__(self, *, receive, is_replaced, on_replaced, allow, on_ping, send, handle_game, handle_voice,
                 voice_overflow, game_overflow, closed_errors=()):
        self.receive, self.is_replaced, self.on_replaced = receive, is_replaced, on_replaced
        self.allow, self.on_ping, self.send = allow, on_ping, send
        self.handle_game, self.handle_voice = handle_game, handle_voice
        self.voice_overflow, self.game_overflow = voice_overflow, game_overflow
        self.closed_errors = closed_errors
        self.game = _Lane("game", GAME_LANE_LIMIT)
        self.voice = _Lane("voice", VOICE_LANE_LIMIT)
        self.end_reason = None
        self.client_close_code = None

    # ---------- reader ----------
    async def _read(self):
        while True:
            try:
                msg = await self.receive()
            except MessageTooLarge:
                METRICS.incr("ws.inbound_too_large")
                self.end_reason = "message_too_large"
                return
            except self.closed_errors as exc:
                self.end_reason = "client_closed"
                self.client_close_code = getattr(exc, "code", None)
                return
            if self.is_replaced():
                # A newer login already took over; never act on messages from the older session.
                self.end_reason = "session_replaced"
                await self.on_replaced()
                return
            if not isinstance(msg, dict):
                continue
            kind = msg.get("type")
            if isinstance(kind, str) and kind.startswith("voice_"):
                # A join or leave waits for the game-lane messages received before it (see the module text).
                after = self.game.offered if kind in ("voice_join", "voice_leave") else 0
                if self.voice.offer((msg, after)) is None:
                    METRICS.incr("ws.lane_overflow.voice")
                    self.send(self.voice_overflow(msg))
                continue
            if kind == "spectator_leave":  # only releases state: never refused by the rate limit
                self._offer_game(msg)
                continue
            if not self.allow():
                self.send({"type": "error", "message": "Slow down"})
                continue
            if kind == "ping":
                started = time.perf_counter()
                self.on_ping()
                METRICS.observe("ws.handle.ping", time.perf_counter() - started)
                continue
            self._offer_game(msg)

    def _offer_game(self, msg):
        if self.game.offer((msg, 0)) is None:
            METRICS.incr("ws.lane_overflow.game")
            self.send(self.game_overflow(msg))

    # ---------- lanes ----------
    async def _work(self, lane, handler):
        loop = asyncio.get_running_loop()
        while True:
            if not lane.items:
                if lane.stopping:
                    return
                lane.ready.clear()
                await lane.ready.wait()
                continue
            _number, (msg, after) = lane.items.popleft()
            try:
                if lane.stopping and lane.deadline is not None and loop.time() > lane.deadline:
                    METRICS.incr(f"ws.lane_discarded_on_close.{lane.name}")
                    continue
                if after:
                    await self.game.wait_handled(after)
                if self.is_replaced():
                    continue  # never act for a session that has been replaced meanwhile
                kind = metric_kind(msg.get("type"))
                started = time.perf_counter()
                try:
                    await handler(msg)
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001 - one failed message must not end the connection
                    log.exception("WebSocket %s message failed", kind)
                finally:
                    METRICS.observe(f"ws.handle.{kind}", time.perf_counter() - started)
            finally:
                await lane.finished()

    async def run(self, dead: asyncio.Event):
        """Until the client disconnects, the session is replaced or the connection is declared dead."""
        reader = asyncio.create_task(self._read())
        workers = [asyncio.create_task(self._work(self.game, self.handle_game)),
                   asyncio.create_task(self._work(self.voice, self.handle_voice))]
        dead_wait = asyncio.create_task(dead.wait())
        try:
            await asyncio.wait({reader, dead_wait}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in (reader, dead_wait):
                if not task.done():
                    task.cancel()
            for task in (reader, dead_wait):
                try:
                    await task
                except BaseException:  # noqa: BLE001 - cancelled on purpose, or the reader's own error
                    pass
            if dead.is_set() and self.end_reason is None:
                self.end_reason = "outbox_dead"
            deadline = asyncio.get_running_loop().time() + DRAIN_SECONDS
            for lane in (self.game, self.voice):
                lane.stopping, lane.deadline = True, deadline
                lane.ready.set()
            # Handlers are not interrupted; they no longer wait for any client, only for the database.
            done, pending = await asyncio.wait(workers, timeout=DRAIN_SECONDS + 5)
            for task in pending:
                log.warning("a WebSocket lane did not finish in time and is cancelled")
                task.cancel()
            for task in workers:
                try:
                    await task
                except BaseException:  # noqa: BLE001
                    pass
        exc = reader.exception() if reader.done() and not reader.cancelled() else None
        if exc is not None:
            raise exc
