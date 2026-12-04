import asyncio
import copy
import logging
import time
import uuid
from collections import defaultdict
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Literal

from fastapi import WebSocket
from pymongo.errors import DuplicateKeyError

from durable import durable
from admin_supervision import PrivilegedGrants, cleared_message, new_session_id, private_hands_message
import audit_chain
import match_pause
from game_types import (DEFAULT_GAME_TYPE, game_type_of, implemented_types, of_game, require_startable,
                        rules_for, runs_here)
from engine import GameError
from progression import bidding_xp
from settlement import Settlements, build_settlement
from wallet import forfeit_amounts
try:
    from backend.medals import match_is_eligible, match_medal_summary, private_view, round_breakdown
except ModuleNotFoundError:
    from medals import match_is_eligible, match_medal_summary, private_view, round_breakdown
try:
    from backend.env_scope import scoped_query
except ModuleNotFoundError:
    from env_scope import scoped_query
import ws_outbox  # noqa: E402 - one registry per process (plain import, like audit_chain)
from perf_metrics import METRICS  # noqa: E402
try:
    from backend.spectator import SpectatorAccessError, public_game_card, require_spectator_access, spectator_projection
except ModuleNotFoundError:
    from spectator import SpectatorAccessError, public_game_card, require_spectator_access, spectator_projection

log = logging.getLogger("dehla")
# Pause between rounds: ~1.5 s for the last-trick animation plus 10 s of visible round results.
NEXT_ROUND_DELAY = 11.5
TURN_DURATIONS = (15, 20, 30, 45, 60)
TurnDuration = Literal[15, 20, 30, 45, 60]
DEFAULT_TURN_DURATION = 30
PUBLIC_TURN_DURATION = 30
TURN_GRACE_SECONDS = 5
# After trump is chosen the first turn starts once every human player's client has finished showing the
# deal (turn_phase "dealing", see _begin_dealing). This is only the safety limit for a missing
# confirmation (closed tab, lost connection), so a match can never wait forever.
DEAL_CONFIRM_LIMIT = 12
# After a restart, how long a match waits for the human player its clock is waiting for (from the moment the
# backend is ready) before the resume countdown starts anyway.
RESTART_RECONNECT_WAIT_SECONDS = 30
# Timer outcomes that already changed the game, so a racing player or bot action must not also apply.
TIMEOUT_ACTIONS = ("auto_play", "auto_decision", "forfeit", "error")
EMOJIS = {"👏", "😂", "🔥", "😮", "😢", "🙏", "👍", "😎"}


def validate_turn_duration(value):
    if isinstance(value, bool) or value not in TURN_DURATIONS:
        raise ValueError("Turn duration must be 15, 20, 30, 45, or 60 seconds")
    return value


def utc_iso(timestamp):
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def deadline_timestamp(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    except ValueError:
        return None


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def match_result_summary(game):
    """Build result totals only from the authoritative engine snapshot."""
    state = game.get("state") or {}
    rounds = state.get("rounds") or []
    tricks_won = [0, 0]
    for result in rounds:
        totals = result.get("tricks_won") or []
        for team in (0, 1):
            if len(totals) > team and isinstance(totals[team], int):
                tricks_won[team] += totals[team]
    # A forfeit can end a round before it is appended to state.rounds.
    if (state.get("round_no") or 0) > len(rounds):
        current = state.get("tricks_won") or []
        for team in (0, 1):
            if len(current) > team and isinstance(current[team], int):
                tricks_won[team] += current[team]

    started_at = game.get("created_at")
    finished_at = game.get("finished_at") or game.get("updated_at")
    duration_seconds = None
    try:
        start = datetime.fromisoformat(str(started_at).replace("Z", "+00:00"))
        finish = datetime.fromisoformat(str(finished_at).replace("Z", "+00:00"))
        if start.tzinfo is None:
            start = start.replace(tzinfo=timezone.utc)
        if finish.tzinfo is None:
            finish = finish.replace(tzinfo=timezone.utc)
        duration_seconds = max(0, int((finish - start).total_seconds()))
    except (TypeError, ValueError):
        pass

    return {
        "scores": list(state.get("scores") or [0, 0]),
        "target": state.get("target"),
        "winner_team": state.get("winner_team"),
        "tricks_won": tricks_won,
        "total_tricks": sum(tricks_won),
        "rounds_played": state.get("round_no") or len(rounds),
        "final_trump": state.get("trump"),
        "last_trick": state.get("last_trick"),
        "final_result": state.get("result"),
        "forfeited_by": state.get("forfeited_by"),
        "started_at": started_at,
        "finished_at": finished_at,
        "duration_seconds": duration_seconds,
    }


class Hub:
    """Tracks every open WebSocket per user; a user is online while any socket is open."""

    def __init__(self):
        self.sockets: dict[str, set[WebSocket]] = defaultdict(set)
        self.msg_times: dict[str, list[float]] = defaultdict(list)

    def online(self, uid):
        return bool(self.sockets.get(uid))

    def add(self, uid, ws):
        first = not self.online(uid)
        self.sockets[uid].add(ws)
        return first

    def remove(self, uid, ws):
        self.sockets[uid].discard(ws)
        if not self.sockets[uid]:
            self.sockets.pop(uid, None)
            return True
        return False

    def allow(self, uid, limit=12, window=2.0):
        t = time.monotonic()
        recent = [x for x in self.msg_times[uid] if t - x < window]
        recent.append(t)
        self.msg_times[uid] = recent
        return len(recent) <= limit

    def enqueue(self, uid, msg):
        """Queue ``msg`` for every connection of ``uid`` without waiting for any of them (ws_outbox.py).
        A connection that is dead or cannot keep up is dropped from the hub here."""
        for ws in list(self.sockets.get(uid, ())):
            if not ws_outbox.send(ws, msg):
                self.sockets.get(uid, set()).discard(ws)

    def prune(self, uids):
        """Drop connections whose writer found them dead."""
        for uid in set(uids):
            for ws in list(self.sockets.get(uid, ())):
                box = ws_outbox.existing(ws)
                if box is not None and box.dead:
                    self.sockets.get(uid, set()).discard(ws)

    async def send(self, uid, msg):
        # Never waits for the client: a slow or half-open connection cannot hold up the caller (who may be
        # holding the per-match lock, e.g. medals and settlement).
        self.enqueue(uid, msg)
        await ws_outbox.let_writers_run()
        self.prune((uid,))

    async def send_many(self, uids, msg):
        targets = {u for u in uids if u}
        for uid in targets:
            self.enqueue(uid, msg)
        await ws_outbox.let_writers_run()
        self.prune(targets)


SEND_TIMEOUT = 5.0  # kept for compatibility; delivery is bounded by ws_outbox.WRITE_TIMEOUT per connection


async def send_within(ws, message, timeout=None):
    """Queue one message for one connection: "sent" (queued; delivered in order by its writer) or "failed"
    (the connection is gone). A slow connection never delays the caller: a newer snapshot replaces the
    queued one, and a connection that cannot keep up at all is closed and resynchronizes on reconnect."""
    return "sent" if await ws_outbox.send_and_yield(ws, message) else "failed"


class MatchNotLive(SpectatorAccessError):
    """Supervision refused: the match is not in progress (ended, cancelled or unknown)."""


class SeatedAdministrator(SpectatorAccessError):
    """Supervision refused: the administrator plays in this match."""


def require_supervisable(game, uid, seat_of):
    """An administrator may supervise only a match in progress that they do not play in."""
    if not game or game.get("status") != "active":
        raise MatchNotLive("This match is not in progress")
    if seat_of(game, uid) is not None:
        raise SeatedAdministrator("You play in this match")
    return game


class SpectatorHub:
    """Ephemeral spectator sockets, separate from player seats and presence.

    Administrators watching (v1.2.0) have their own limit per match and never use or block an ordinary
    spectator place; ``count`` is the ordinary spectators only. Every admin join on a new socket gets a
    new session id, which binds privileged grants (private cards, admin voice) to that one view."""

    def __init__(self, max_per_game=100, max_admins_per_game=5):
        self.members: dict[str, dict[str, WebSocket]] = defaultdict(dict)
        self.admin_members: set[tuple[str, str]] = set()
        self.admin_sessions: dict[tuple[str, str], str] = {}
        self.max_per_game = max(1, int(max_per_game))
        self.max_admins_per_game = max(1, int(max_admins_per_game))

    def count(self, game_id):
        """Ordinary spectators (administrators are counted separately)."""
        members = self.members.get(game_id, {})
        return sum(1 for uid in members if (game_id, uid) not in self.admin_members)

    def admin_count(self, game_id):
        return sum(1 for gid, _uid in self.admin_members if gid == game_id)

    def admin_session(self, game_id, uid):
        return self.admin_sessions.get((game_id, uid))

    def add(self, game_id, uid, ws, *, admin=False):
        members = self.members[game_id]
        key = (game_id, uid)
        if admin:
            if key not in self.admin_members and self.admin_count(game_id) >= self.max_admins_per_game:
                return False
        elif (uid not in members or key in self.admin_members) and self.count(game_id) >= self.max_per_game:
            return False
        previous = members.get(uid)
        members[uid] = ws
        if admin:
            self.admin_members.add(key)
            if previous is not ws or key not in self.admin_sessions:
                self.admin_sessions[key] = new_session_id()
        else:
            self.admin_members.discard(key)
            self.admin_sessions.pop(key, None)
        return True

    def is_admin(self, game_id, uid):
        return (game_id, uid) in self.admin_members

    def admin_users(self, game_id):
        return [uid for gid, uid in self.admin_members if gid == game_id]

    def remove(self, game_id, uid, ws):
        members = self.members.get(game_id)
        if not members or members.get(uid) is not ws:
            return False
        members.pop(uid, None)
        self.admin_members.discard((game_id, uid))
        self.admin_sessions.pop((game_id, uid), None)
        if not members:
            self.members.pop(game_id, None)
        return True

    def remove_socket(self, ws):
        changed = []
        for game_id, members in list(self.members.items()):
            for uid, current in list(members.items()):
                if current is ws and self.remove(game_id, uid, ws):
                    changed.append(game_id)
        return changed

    def clear(self, game_id):
        self.members.pop(game_id, None)
        self.admin_members = {key for key in self.admin_members if key[0] != game_id}
        self.admin_sessions = {key: v for key, v in self.admin_sessions.items() if key[0] != game_id}

    async def broadcast(self, game_id, message):
        """Every watcher at once, queued (ws_outbox.py): a stalled watcher never delays the others; a newer
        view replaces its waiting older one, and a connection that is dead or cannot keep up is removed."""
        members = list(self.members.get(game_id, {}).items())
        queued = [ws_outbox.send(ws, message) for _uid, ws in members]
        await ws_outbox.let_writers_run()
        changed = False
        for (uid, ws), ok in zip(members, queued):
            box = ws_outbox.existing(ws)
            if not ok or (box is not None and box.dead):
                changed = self.remove(game_id, uid, ws) or changed
        return changed

    async def revoke(self, game_id):
        members = self.members.pop(game_id, {})
        self.admin_members = {key for key in self.admin_members if key[0] != game_id}
        self.admin_sessions = {key: v for key, v in self.admin_sessions.items() if key[0] != game_id}
        for ws in set(members.values()):
            ws_outbox.withdraw(ws, game_id)  # no view built before the revocation is written after it
            ws_outbox.send(ws, {"type": "spectator_access_revoked", "game_id": game_id})
        await ws_outbox.let_writers_run()
        return len(members)

    async def revoke_invited(self, game_id):
        removed = []
        admin_users = set(self.admin_users(game_id))
        for uid, ws in list(self.members.get(game_id, {}).items()):
            if uid in admin_users:
                continue
            if self.remove(game_id, uid, ws):
                removed.append(ws)
        for ws in set(removed):
            ws_outbox.withdraw(ws, game_id)
            ws_outbox.send(ws, {"type": "spectator_access_revoked", "game_id": game_id})
        await ws_outbox.let_writers_run()
        return len(removed)

    async def revoke_admin_user(self, uid):
        removed = []
        for game_id, member_uid in list(self.admin_members):
            if member_uid != uid:
                continue
            members = self.members.get(game_id, {})
            ws = members.get(uid)
            self.admin_members.discard((game_id, uid))
            self.admin_sessions.pop((game_id, uid), None)
            if ws is None:
                continue
            members.pop(uid, None)
            if not members:
                self.members.pop(game_id, None)
            ws_outbox.withdraw(ws, game_id)
            ws_outbox.send(ws, {"type": "spectator_access_revoked", "game_id": game_id})
            removed.append(game_id)
        if removed:
            await ws_outbox.let_writers_run()
        return removed


class MatchPaused(GameError):
    """The match is paused (or counting down to resume): nothing may change it but an administrator."""


class _Waiting(Exception):
    """end_recovery: leave the lock and broadcast, without resuming play."""


class SaveConflict(Exception):
    """The stored match is not the one this change was based on (for example it has already ended). The
    stored match is the truth: the copy in memory is reloaded from it before anything else happens."""


class GameService:
    """Owns live matches in memory; every change is persisted so games survive restarts."""

    def __init__(self, db, hub: Hub, *, spectator_hub=None, clock=time.time, schedule_turn_timers=True, sleep=asyncio.sleep, env=None):
        self.db, self.hub = db, hub
        self.env = env
        self.spectators = spectator_hub or SpectatorHub()
        # Private-card and admin-voice grants (admin_supervision.py). on_privileged_end(kind, uid, grant) is
        # called when one ends (server.py: an admin voice grant ending removes that administrator from voice).
        self.privileged = PrivilegedGrants()
        self.on_privileged_end = None
        self._inspected: dict[tuple[str, str], float] = {}
        self.clock = clock
        self.schedule_turn_timers = schedule_turn_timers
        self.sleep = sleep
        self.games: dict[str, dict] = {}
        self.locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        # The move number (state.seq) last known to be stored, and matches whose copy in memory may be ahead
        # of the stored one because a result could not be saved (see _locked).
        self.saved_seq: dict[str, int] = {}
        self.unsynced: set[str] = set()
        self._resync_tasks: dict[str, asyncio.Task] = {}
        self.timers: dict[str, asyncio.Task] = {}
        self.turn_timers: dict[str, asyncio.Task] = {}
        self.turn_timer_tokens: dict[str, tuple] = {}
        # game_id -> (turn_id, seats that finished showing the deal). Memory only: after a restart every
        # client reconnects and confirms again, while the saved deal_deadline keeps its original time.
        self.deal_confirmations: dict[str, tuple[str, set[int]]] = {}
        self.bot_tasks: dict[str, asyncio.Task] = {}
        # Phase 2B pause: the resume countdown task of each match, and matches whose pause is in force in
        # memory but could not be confirmed as stored yet (retried by retry_pause_writes; fail closed).
        self.resume_tasks: dict[str, asyncio.Task] = {}
        self.pause_unsaved: set[str] = set()
        # Restart recovery (server_heartbeat.py): when the previous backend stopped. A held match's remaining
        # time is measured from then, so downtime never counts. restart_ref_known is False only while the
        # server has not read the previous heartbeat yet: matches then stay held. None: no reference (the
        # downtime counts, as before).
        self.restart_ref: float | None = None
        self.restart_carried: dict[str, float] = {}  # held by the previous backend's own recovery
        # Restart reconnection hold: after a restart a match whose clock waits for a human player stays held
        # until that player has reconnected and received the match state (player_synced), or until
        # RESTART_RECONNECT_WAIT_SECONDS after the backend became ready (ready_at), then the 3-second resume
        # countdown runs. restart_release_allowed (server.py) says whether a player's readiness may end the hold
        # now (not while maintenance pauses matches). halting: the graceful shutdown has begun; nothing may
        # release a hold or resume a match any more.
        self.ready_at: float | None = None
        self.restart_wait_tasks: dict[str, asyncio.Task] = {}
        self.restart_release_allowed = lambda: True
        self.halting = False
        self.restart_ref_known = True
        # server.py: returns the maintenance hold while maintenance pauses every match, else None. A match that
        # was already starting when that began is paused as soon as it exists.
        self.new_match_hold = None
        # Called as on_game_end(game_id, room_code) once a match has finished (server.py: close its voice
        # channel). Always run outside the per-match lock, see _run_game_end_hook.
        self.on_game_end = None
        self._background_tasks: set[asyncio.Task] = set()  # strong references until each task is done
        # Coin wallet (wallet.Wallet) for stake tables; None leaves stakes untouched (tests, tools).
        self.wallet = None
        # Individual medals (medals.Medals); None skips awarding (tests, tools). The per-round breakdown is
        # still stored with the game either way.
        self.medals = None
        # Pays, counts and records ended matches from their stored plan (see settlement.py).
        self.settlements = Settlements(self)

    def _scope(self, query):
        return scoped_query(query, self.env)

    @staticmethod
    def _rules(game):
        """The rules of the match's game (game_types). Only games this release runs are ever loaded."""
        return rules_for(game_type_of(game))

    @staticmethod
    def _public_duration(rules):
        # Dehla Pakad's is this module's PUBLIC_TURN_DURATION (read at call time); other games set their own.
        return PUBLIC_TURN_DURATION if rules.game_type == DEFAULT_GAME_TYPE else rules.public_turn_duration()

    @property
    def _games(self):
        return durable(self.db.games)

    # ---------- the per-match lock ----------
    @staticmethod
    def _result_of(game):
        """What must never differ between memory and the database once anything is based on it."""
        s = (game or {}).get("state") or {}
        ended = s.get("phase") in ("match_over", "cancelled") or (game or {}).get("status") != "active"
        return len(s.get("rounds") or []), ended

    @asynccontextmanager
    async def _locked(self, gid):
        """The per-match lock. If a round or match result was reached but could not be saved, the stored
        match is the truth: it is loaded again before anybody can continue from the unsaved result."""
        waiting = time.perf_counter()
        async with self.locks[gid]:
            acquired = time.perf_counter()
            METRICS.observe("match_lock.wait", acquired - waiting)
            try:
                game = self.games.get(gid)
                if game is not None and gid in self.unsynced:
                    await self._resync(game)
                before = self._result_of(game)
                try:
                    yield
                except BaseException as exc:
                    # Includes a cancelled task (shutdown): its save may or may not have been stored.
                    if game is not None and (isinstance(exc, SaveConflict) or self._result_of(game) != before):
                        self.unsynced.add(gid)
                        self._schedule_resync(gid)
                    raise
            finally:
                METRICS.observe("match_lock.hold", time.perf_counter() - acquired)

    async def _resync(self, game):
        gid = game["id"]
        saved = await self._games.find_one(self._scope({"id": gid}), {"_id": 0})
        if saved is not None:
            game.clear()
            game.update(saved)
            self.saved_seq[gid] = saved["state"]["seq"]
        self.unsynced.discard(gid)
        if game.get("status") != "active":
            self._retire(game)
            self._run_game_end_hook(gid, game["room_code"])
            return
        if match_pause.frozen(game):
            self._cancel_match_tasks(gid)
            if match_pause.resuming(game):
                self._schedule_resume(game)
            return
        self._ensure_turn_deadline(game)
        self._schedule_turn_timeout(game)
        if game["state"]["phase"] == "round_over":
            self._schedule_next(gid)

    def _schedule_resync(self, gid):
        """Reload in the background too, so a match nobody touches does not wait with an unsaved result."""
        running = self._resync_tasks.get(gid)
        if running and not running.done():
            return

        async def retry():
            delay = 1
            while gid in self.unsynced:
                await asyncio.sleep(delay)
                game = self.games.get(gid)
                if game is None:
                    self.unsynced.discard(gid)
                    return
                try:
                    async with self._locked(gid):
                        pass
                    await self.broadcast(game)
                    if game.get("status") == "active":
                        self.kick_bots(gid)
                    else:
                        await self.settlements.settle(gid)
                except Exception as exc:
                    log.warning("match %s could not be reloaded yet (%s)", gid, type(exc).__name__)
                delay = min(delay * 2, 30)

        try:
            self._resync_tasks[gid] = asyncio.create_task(retry())
        except RuntimeError:
            return  # the event loop is closing: the next start loads the stored match

    def _retire(self, game):
        """Take an ended match out of play: its players are free, however long its settlement takes."""
        gid = game["id"]
        self.games.pop(gid, None)
        self.saved_seq.pop(gid, None)
        self.unsynced.discard(gid)
        self.deal_confirmations.pop(gid, None)
        self.pause_unsaved.discard(gid)
        self._cancel_turn_timeout(gid)
        resume = self.resume_tasks.pop(gid, None)
        if resume and not resume.done() and resume is not asyncio.current_task():
            resume.cancel()
        # A finished match's bot task ends by itself (a bot may be the one that just played the last card).
        for tasks in (self.timers, self.bot_tasks) if game.get("status") == "cancelled" else (self.timers,):
            task = tasks.pop(gid, None)
            if task and not task.done() and task is not asyncio.current_task():
                task.cancel()

    # ---------- loading ----------
    async def load_active(self, hold=False):
        """Load every match in progress. ``hold`` (server startup): each one is held in memory (startup
        recovery, match_pause.py) until end_recovery, so nothing plays before the server has read and applied
        the stored maintenance state."""
        async for doc in self._games.find(self._scope({"status": "active"}), {"_id": 0}):
            if not runs_here(doc):
                # A game this release cannot play (for example after a rollback): left untouched for the
                # release that knows it, and never driven by Dehla Pakad's rules.
                log.error("match %s is of a game this release cannot run (%s) and was not loaded",
                          doc.get("id"), str(game_type_of(doc))[:40])
                continue
            try:
                await self._load(doc, hold=hold)
            except Exception as exc:
                # Kept in the database for review; every other match still loads.
                gid = doc.get("id")
                self.games.pop(gid, None)
                self._cancel_turn_timeout(gid)
                log.error("match %s could not be restored and was skipped (%s)", gid, type(exc).__name__)

        try:
            await self.settle_older_matches()
            await self.settlements.recover_due()
        except Exception as exc:
            log.error("settlement recovery could not run and will be retried (%s)", type(exc).__name__)
        log.info("restored %d active games", len(self.games))

    async def settle_older_matches(self):
        """Matches finished by an older version that stopped before storing their history row."""
        query = {"status": "finished", "settlement": {"$exists": False}, **of_game(DEFAULT_GAME_TYPE)}
        async for doc in self._games.find(self._scope(query), {"_id": 0}):
            try:
                await self._settle_legacy(doc)
            except Exception as exc:
                log.error("finished match %s could not be checked (%s)", doc.get("id"), type(exc).__name__)

    async def _load(self, doc, hold=False):
        if doc["state"]["phase"] == "match_over":
            async with self._locked(doc["id"]):
                await self._persist_completed_game(doc)
            return
        # A recovered stake start may already have loaded it: never replace a live match.
        doc = self.games.setdefault(doc["id"], doc)
        self.saved_seq.setdefault(doc["id"], doc["state"]["seq"])
        if hold and not match_pause.recovering(doc):
            self._hold_for_recovery(doc)
        if match_pause.frozen(doc):
            # Still paused after a restart: no deadline repair, no timer, no bot, no next round. The remaining
            # time is in pause.frozen, so the downtime is never counted.
            await self._apply_results(doc)
            if match_pause.resuming(doc):
                await self._restart_countdown(doc)
            return
        changed = self._ensure_turn_deadline(doc)
        if changed:
            await self.db.games.update_one(self._scope({"id": doc["id"]}), {"$set": {
                "turn_duration": doc["turn_duration"], "turn_id": doc.get("turn_id"),
                "turn_deadline": doc.get("turn_deadline"), "turn_phase": doc.get("turn_phase"),
                "turn_grace_deadline": doc.get("turn_grace_deadline"), "deal_deadline": doc.get("deal_deadline"),
            }})
        self._schedule_turn_timeout(doc)
        # Recovery: finish round stats and medals that were stored but not applied before a restart (no repeats).
        await self._apply_results(doc)
        if doc["state"]["phase"] == "round_over":
            if deadline_timestamp(doc.get("next_round_at")) is None:
                # Games saved before the deadline existed get a fresh pause once.
                doc["next_round_at"] = utc_iso(self.clock() + NEXT_ROUND_DELAY)
                await self.db.games.update_one(self._scope({"id": doc["id"]}),
                                               {"$set": {"next_round_at": doc["next_round_at"]}})
            self._schedule_next(doc["id"])  # resumes only the remaining time
        self.kick_bots(doc["id"])

    async def create(self, room, stake=None, game_id=None):
        """stake: {"tier", "name", "entry", "payout", "ref"} when every player's entry was already taken for
        ``game_id``. Raising means the game may or may not have been stored (see void_start)."""
        game_type = game_type_of(room)
        # Never starts a game this release cannot run, that is switched off, or (a game opened only for local
        # development) at a public or stake table.
        require_startable(room, self.env or room.get("env"))
        rules = rules_for(game_type)
        players = []
        room_bots = room.get("bots") or {}
        if room_bots and game_type != DEFAULT_GAME_TYPE and (stake or room.get("stake_tier") or room.get("is_public")):
            # Bots play only free private rooms (practice matches): never a coin table or public matchmaking.
            raise GameError("Bots can only join free private rooms")
        for seat, uid in enumerate(room["seats"]):
            u = room_bots.get(uid) or await self.db.users.find_one(self._scope({"user_id": uid}), {"_id": 0, "username": 1, "display_name": 1, "avatar_color": 1, "avatar_icon": 1})
            players.append({"user_id": uid, "seat": seat, "team": rules.team_of(seat), "username": u["username"], "display_name": u.get("display_name") or u["username"],
                            "avatar_color": u.get("avatar_color"), "avatar_icon": u.get("avatar_icon"), "is_bot": uid in room_bots})
        state = rules.new_state(room)
        turn_duration = (self._public_duration(rules) if room.get("is_public")
                         else room.get("turn_duration", DEFAULT_TURN_DURATION))
        if turn_duration not in TURN_DURATIONS:
            turn_duration = DEFAULT_TURN_DURATION
        is_public = room.get("is_public", False)
        game = {"id": game_id or str(uuid.uuid4()), "env": self.env or room.get("env"), "game_type": game_type,
                "room_code": room["code"], "is_public": is_public,
                "host_id": room.get("host_id"),
                "spectators_enabled": bool(is_public or room.get("spectators_enabled")),
                "players": players, "has_bots": bool(room_bots), "state": state, "status": "active",
                "turn_duration": turn_duration, "turn_phase": "normal", "turn_grace_deadline": None,
                "created_at": now_iso(), "updated_at": now_iso()}
        if stake:
            game["stake"] = dict(stake)
        self._assign_turn_deadline(game)
        if rules.waits_for_deal_at_round_start:
            self._begin_dealing(game)
        await self._games.insert_one(dict(game))
        game.pop("_id", None)
        self.games[game["id"]] = game
        self.saved_seq[game["id"]] = game["state"]["seq"]
        self._schedule_turn_timeout(game)
        # The game exists from here on, so nothing below may make its start look failed.
        await self._log_quietly(game["id"], "game_started", None,
                                {"dealer": state["dealer"], "target": state["target"]})
        hold = self.new_match_hold() if self.new_match_hold else None
        if hold:
            try:
                await self.pause_hold(game["id"], "maintenance", hold)
            except Exception as exc:  # noqa: BLE001 - the maintenance pass pauses it on its next round
                log.warning("new match %s not paused for maintenance yet (%s)", game["id"], type(exc).__name__)
        return game

    async def void_start(self, game_id, room_code, stake, uids, game_type=DEFAULT_GAME_TYPE):
        """Decide a stake start that may have failed: the game itself, or a "void" record with the same id
        whose plan returns the entries. The unique id lets only one of them exist, so entries are never
        refunded for a match that is played. Returns the game if it was stored after all, otherwise None.
        Raises when it cannot be decided yet (the caller keeps the room's hold and it is tried again)."""
        record = {"id": game_id, "env": self.env, "game_type": game_type, "room_code": room_code, "status": "void",
                  "is_public": False,
                  "has_bots": False, "players": [], "stake": dict(stake), "state": {"phase": "void", "seq": 0},
                  "created_at": now_iso(), "updated_at": now_iso()}
        parties = {**record, "players": [{"user_id": uid} for uid in uids if uid]}
        record["settlement"] = build_settlement(parties, "start_refund", self.clock())
        if self.env is None:
            record.pop("env")
        error = None
        try:
            await self._games.insert_one(dict(record))
        except DuplicateKeyError:
            pass  # the game, or an earlier void record
        except Exception as exc:
            error = exc  # unknown: it may have been stored
        saved = await self._games.find_one(self._scope({"id": game_id}), {"_id": 0, "status": 1})
        if saved is None:
            raise error or RuntimeError("start not decided")
        if saved["status"] != "void":
            return await self.get(game_id)
        await self.settlements.settle(game_id)
        return None

    def seat_of(self, game, uid):
        for p in game["players"]:
            if p["user_id"] == uid:
                return p["seat"]
        return None

    async def lookup(self, gid):
        """The game as it stands, without repairs and without ever waiting for the per-match lock.

        For read-only checks made while another lock is held (voice seat checks run under the voice room
        lock). get() can wait for the per-match lock, and a match being finished holds it while it closes
        voice, so calling get() there deadlocks. Never cached: get() stays the only path that loads a game."""
        game = self.games.get(gid)
        if game is None:
            game = await self.db.games.find_one(self._scope({"id": gid}), {"_id": 0})
        return game

    async def get(self, gid):
        if gid in self.unsynced:
            async with self._locked(gid):  # reloads the stored match, so an unsaved result is never shown
                pass
        game = self.games.get(gid)
        if game is None:
            game = await self._games.find_one(self._scope({"id": gid}), {"_id": 0})
            if game and not runs_here(game):
                return None  # a game this release cannot show or play
            if game and game.get("status") == "active":
                # Read again under the lock: the match may be ending right now, and must not be revived.
                async with self._locked(gid):
                    game = self.games.get(gid)
                    if game is None:
                        game = await self._games.find_one(self._scope({"id": gid}), {"_id": 0})
                        if game and game.get("status") == "active":
                            self.games[gid] = game
                            self.saved_seq[gid] = game["state"]["seq"]
        # While a change is being saved, its owner also sets the timers. Touching them here could cancel the
        # timer task that is saving a result.
        if game and game.get("status") == "active" and not self.locks[gid].locked():
            changed = self._ensure_turn_deadline(game)
            self._schedule_turn_timeout(game)
            if changed:
                await self._persist_turn_timing(game)
        phase = ((game or {}).get("state") or {}).get("phase")
        if phase == "match_over" and not game.get("settlement"):
            async with self._locked(gid):
                game = self.games.get(gid) or await self._games.find_one(self._scope({"id": gid}), {"_id": 0}) or game
                if game["state"].get("phase") == "match_over" and not game.get("settlement"):
                    if game.get("status") == "active":
                        await self._persist_completed_game(game)
                    else:
                        game = await self._settle_legacy(game)
        elif game and (game.get("settlement") or {}).get("status") == "pending" and gid not in self.games:
            await self.settlements.settle(gid, force=False)
        return game

    async def _settle_legacy(self, game):
        """A finished match without a settlement (older version): see Settlements.adopt_legacy."""
        if (game.get("state") or {}).get("phase") != "match_over":
            return game
        finished_at = game.get("finished_at") or game.get("updated_at") or now_iso()
        fields = {"finished_at": finished_at}
        fields["result_summary"] = game.get("result_summary") or match_result_summary({**game, **fields})
        if await self.settlements.adopt_legacy(game, fields):
            await self.settlements.settle(game["id"])
            game = await self._games.find_one(self._scope({"id": game["id"]}), {"_id": 0}) or game
        return game

    def view_for(self, game, uid):
        seat = self.seat_of(game, uid)
        players = [{**p, "online": p.get("is_bot") or self.hub.online(p["user_id"])} for p in game["players"]]
        result_summary = game.get("result_summary")
        if game.get("status") == "finished" and not result_summary:
            result_summary = match_result_summary(game)
        extra = {} if game_type_of(game) == DEFAULT_GAME_TYPE else {
            "practice": bool(game.get("has_bots")), "my_rewards": self._my_rewards(game, uid),
            "forfeit_terms": self._forfeit_terms(game)}
        return {**extra, "type": "game_state", "game_id": game["id"], "game_type": game_type_of(game),
                "room_code": game["room_code"], "status": game["status"],
                "is_public": game.get("is_public", False), "has_bots": game.get("has_bots", False),
                "spectators_enabled": bool(game.get("is_public") or game.get("spectators_enabled")),
                "can_manage_spectators": bool(not game.get("is_public") and game.get("host_id") == uid),
                "created_at": game.get("created_at"), "finished_at": game.get("finished_at"),
                "result_summary": result_summary, "turn_duration": game.get("turn_duration", DEFAULT_TURN_DURATION),
                "turn_deadline": game.get("turn_deadline"), "turn_phase": game.get("turn_phase", "normal"),
                "turn_grace_deadline": game.get("turn_grace_deadline"), "server_time": utc_iso(self.clock()),
                "turn_seat": self._turn_seat(game) if game.get("status") == "active" else None,
                "next_round_at": self._next_round_at(game),
                "paused": match_pause.public_view(game) if game.get("status") == "active" else None,
                "stake": game.get("stake"),
                "medals_eligible": match_is_eligible(game), "round_medals": private_view(self._round_medals(game), uid),
                "match_medals": private_view(self._match_medals(game), uid),
                "players": players, "state": self._rules(game).view(game["state"], seat)}

    @staticmethod
    def _forfeit_terms(game):
        """What an exit would pay at this coin table (shown before a player leaves), or None at a free table."""
        entry = (game.get("stake") or {}).get("entry")
        if not isinstance(entry, int) or entry <= 0:
            return None
        winner, teammate, table = forfeit_amounts(entry, game_type_of(game))
        return {"entry": entry, "winner": winner, "teammate": teammate, "exiting": 0, "table": table}

    @staticmethod
    def _my_rewards(game, uid):
        """Another game's match result for one player, from its stored settlement plan: their coins and XP
        (the medals are in match_medals). None until the match has a final result."""
        plan = game.get("settlement")
        if not plan or plan.get("outcome") not in ("winner", "draw_refund"):
            return None
        mine = next((p for p in plan.get("players") or [] if p.get("user_id") == uid), None)
        if mine is None:
            return None
        won = plan.get("winner_team") in (0, 1) and mine.get("team") == plan["winner_team"]
        stake = plan.get("stake") or {}
        return {"won": won, "forfeit": bool(plan.get("forfeit")), "practice": bool(plan.get("practice")),
                "competitive": bool(plan.get("profiles")), "settled": plan.get("status") == "complete",
                "coins": mine.get("coin_amount") if mine.get("coin_action") else 0,
                "entry": stake.get("entry"), "table": stake.get("name"),
                "xp": bidding_xp(won, bool(plan.get("forfeit"))) if plan.get("profiles") else 0}

    @staticmethod
    def _match_medals(game):
        """Every round's medal changes once the match is over (match-over screen), or None."""
        if (game.get("state") or {}).get("phase") != "match_over" or not match_is_eligible(game):
            return None
        return match_medal_summary(game)

    @staticmethod
    def _round_medals(game):
        """The server-computed medal breakdown of the round on show (round results), or None. Only public
        facts are in it: which seat won how many tricks and how many tens those tricks held."""
        s = game.get("state") or {}
        if s.get("phase") not in ("round_over", "match_over") or not s.get("result"):
            return None
        return next((r for r in game.get("medal_rounds") or [] if r.get("round") == s.get("round_no")), None)

    async def broadcast(self, game):
        # Every player's own view is built and queued at once, in the order the match changed (ws_outbox.py):
        # nobody waits for any client, and a queued older snapshot is replaced by this one.
        started = time.perf_counter()
        uids = [p["user_id"] for p in game["players"] if not p.get("is_bot")]
        for uid in uids:
            if self.hub.sockets.get(uid):
                self.hub.enqueue(uid, self.view_for(game, uid))
        await self.broadcast_spectators(game)
        self.hub.prune(uids)
        METRICS.observe("game.broadcast", time.perf_counter() - started)

    def spectator_view(self, game):
        online = {p["user_id"]: bool(p.get("is_bot") or self.hub.online(p["user_id"])) for p in game.get("players", ())}
        view = spectator_projection(game, self.spectators.count(game["id"]), utc_iso(self.clock()), online)
        view["turn_seat"] = self._turn_seat(game) if game.get("status") == "active" else None
        view["next_round_at"] = self._next_round_at(game)
        view["paused"] = match_pause.public_view(game) if game.get("status") == "active" else None
        return view

    @staticmethod
    def _next_round_at(game):
        state = game.get("state") or {}
        if game.get("status") != "active" or state.get("phase") != "round_over":
            return None
        return game.get("next_round_at")

    async def audit_admin(self, admin_id, action, *, target_type=None, target_id=None, success=True,
                          reason=None, previous_value=None, new_value=None):
        """Persist a minimal, secret-free record of an administrative operation."""
        record = {
            "env": self.env,
            "admin_id": admin_id,
            "action": action,
            "target_type": target_type,
            "target_id": target_id,
            "timestamp": utc_iso(self.clock()),
            "success": bool(success),
        }
        if reason:
            record["reason"] = str(reason)[:300]
        if previous_value is not None:
            record["previous_value"] = previous_value
        if new_value is not None:
            record["new_value"] = new_value
        request_id = audit_chain.request_id_var.get()
        if request_id:
            record["request_id"] = request_id
        await audit_chain.append(self.db.admin_audit_logs, record, self.env)

    async def broadcast_spectators(self, game):
        # Private hands go first and on their own: they never wait for other watchers' connections.
        if game.get("status") == "active":
            await self._push_private_cards(game)
        for _ in range(2):
            removed = await self.spectators.broadcast(game["id"], self.spectator_view(game))
            if not removed:
                break
        if game.get("status") != "active":
            await self._end_privileged(self.privileged.matching(game_id=game["id"]), "match ended")
        if game.get("status") != "active":
            # Deliver the terminal snapshot, then stop counting/retaining live watchers.
            # Persistent recovery grants remain until their TTL so a refresh can still
            # retrieve the final public result.
            for uid in self.spectators.admin_users(game["id"]):
                try:
                    await self.audit_admin(uid, "spectator_session_ended", target_type="game",
                                           target_id=game["id"], reason="match ended")
                except Exception:
                    log.exception("failed to write terminal spectator audit event")
            self.spectators.clear(game["id"])

    async def spectator_snapshot(self, uid, game_id, invite_token=None):
        game = await self.get(game_id)
        await require_spectator_access(self.db, game, uid, invite_token, env=self.env,
                                       now=datetime.fromtimestamp(self.clock(), timezone.utc),
                                       allow_previous_session=True)
        return self.spectator_view(game)

    async def admin_spectator_snapshot(self, uid, game_id):
        game = await self.get(game_id)
        if not game or game.get("status") != "active" or self.seat_of(game, uid) is not None:
            raise SpectatorAccessError("Match unavailable or spectator access denied")
        if not game.get("is_public"):
            await self.audit_admin(uid, "private_room_spectator_view", target_type="game", target_id=game_id)
        return self.spectator_view(game)

    async def join_spectator(self, uid, game_id, ws, invite_token=None):
        game = await self.get(game_id)
        access_hash = await require_spectator_access(
            self.db, game, uid, invite_token, env=self.env, now=datetime.fromtimestamp(self.clock(), timezone.utc),
            allow_previous_session=True,
        )
        if not self.spectators.add(game_id, uid, ws):
            raise SpectatorAccessError("This match has reached its spectator limit")
        if game.get("status") == "active":
            expires_at = datetime.fromtimestamp(self.clock() + 60 * 60, timezone.utc)
            try:
                await self.db.spectator_sessions.update_one(
                    self._scope({"game_id": game_id, "user_id": uid}),
                    {"$set": {"env": self.env, "game_id": game_id, "user_id": uid, "invite_hash": access_hash,
                               "expires_at": expires_at}},
                    upsert=True,
                )
            except Exception:
                self.spectators.remove(game_id, uid, ws)
                raise
        await self.broadcast_spectators(game)
        return True

    async def join_admin_spectator(self, uid, game_id, ws):
        game = await self.get(game_id)
        if not game or game.get("status") != "active" or self.seat_of(game, uid) is not None:
            raise SpectatorAccessError("Match unavailable or spectator access denied")
        was_admin = self.spectators.is_admin(game_id, uid)
        previous_ws = self.spectators.members.get(game_id, {}).get(uid)
        if not self.spectators.add(game_id, uid, ws, admin=True):
            raise SpectatorAccessError("This match has reached its administrator limit")
        if not was_admin:
            try:
                await self.audit_admin(uid, "spectator_session_started", target_type="game", target_id=game_id)
            except Exception:
                self.spectators.remove(game_id, uid, ws)
                raise
        # A grant never follows the administrator to another match or another connection.
        stale = [(k, u, g) for k, u, g in self.privileged.matching(uid=uid)
                 if g["game_id"] != game_id or g["ws"] is not ws]
        await self._end_privileged(stale, "switched match" if previous_ws is ws or previous_ws is None
                                   else "new connection")
        # Silent: nobody else is told. Only this view receives the current public state.
        await send_within(ws, self.spectator_view(game))
        return True

    def admin_session_id(self, game_id, uid, ws):
        """The session id of this administrator's view on this socket, or None."""
        if self.spectators.members.get(game_id, {}).get(uid) is not ws or not self.spectators.is_admin(game_id, uid):
            return None
        return self.spectators.admin_session(game_id, uid)

    async def leave_spectator(self, uid, game_id, ws):
        was_admin = self.spectators.is_admin(game_id, uid)
        changed = self.spectators.remove(game_id, uid, ws)
        if changed and was_admin:
            await self._end_privileged(self.privileged.matching(uid=uid, game_id=game_id), "left the match")
        game = self.games.get(game_id)
        if changed and game:
            if not was_admin:
                await self.db.spectator_sessions.delete_one(self._scope({"game_id": game_id, "user_id": uid}))
                await self.broadcast_spectators(game)
            else:
                # Silent: the audit record only; players and spectators are not told.
                await self.audit_admin(uid, "spectator_session_ended", target_type="game", target_id=game_id)
        return changed

    async def disconnect_spectator(self, ws, uid=None):
        ended_admin = [
            (game_id, member_uid) for game_id, members in list(self.spectators.members.items())
            for member_uid, current in list(members.items())
            if current is ws and (uid is None or member_uid == uid) and self.spectators.is_admin(game_id, member_uid)
        ]
        changed_games = self.spectators.remove_socket(ws)
        await self._end_privileged(self.privileged.matching(ws=ws), "disconnected")
        for game_id, member_uid in ended_admin:
            try:
                await self.audit_admin(member_uid, "spectator_session_ended", target_type="game", target_id=game_id)
            except Exception:
                log.exception("failed to write disconnected spectator audit event")
        admin_games = {game_id for game_id, _uid in ended_admin}
        for game_id in changed_games:
            game = self.games.get(game_id)
            if game and game_id not in admin_games:  # an administrator leaving is silent
                await self.broadcast_spectators(game)
        return changed_games

    async def revoke_spectators(self, game_id):
        await self._end_privileged(self.privileged.matching(game_id=game_id), "spectator access revoked")
        for uid in self.spectators.admin_users(game_id):
            try:
                await self.audit_admin(uid, "spectator_session_ended", target_type="game",
                                       target_id=game_id, reason="spectator access revoked")
            except Exception:
                log.exception("failed to write revoked spectator audit event")
        count = await self.spectators.revoke(game_id)
        await self.db.spectator_sessions.delete_many(self._scope({"game_id": game_id}))
        return count

    async def revoke_invited_spectators(self, game_id):
        """Revoke guest invite grants while leaving separately-authorized ops views intact."""
        count = await self.spectators.revoke_invited(game_id)
        await self.db.spectator_sessions.delete_many(self._scope({"game_id": game_id}))
        game = self.games.get(game_id)
        if game:
            await self.broadcast_spectators(game)
        return count

    async def revoke_admin_spectators(self, uid):
        """Stop privileged live views as soon as a staff role loses spectate access."""
        await self._end_privileged(self.privileged.matching(uid=uid), "permission revoked")
        game_ids = await self.spectators.revoke_admin_user(uid)
        for game_id in game_ids:
            try:
                await self.audit_admin(uid, "spectator_session_ended", target_type="game",
                                       target_id=game_id, reason="spectator permission revoked")
            except Exception:
                log.warning("failed to record revoked admin spectator session")
        return len(game_ids)

    # ---------- privileged supervision (v1.2.0 Phase 2) ----------
    GRANT_AUDIT = {"cards": ("private_cards_view_started", "private_cards_view_ended"),
                   "voice": ("admin_voice_access_granted", "admin_voice_access_ended")}

    async def grant_privileged(self, kind, uid, game_id, session_id):
        """Start a private-card or admin-voice grant for this administrator's current view of this match.
        The caller has checked the permission and the recent sign-in. Raises SpectatorAccessError when the
        view is not this administrator's own live admin view (bound by its session id), or when the
        administrator plays in this match. The audit record is written first: if it fails, nothing is
        granted and the error is raised."""
        game = require_supervisable(await self.get(game_id), uid, self.seat_of)
        ws = self.spectators.members.get(game_id, {}).get(uid)
        if (ws is None or not self.spectators.is_admin(game_id, uid) or not isinstance(session_id, str)
                or self.spectators.admin_session(game_id, uid) != session_id):
            raise SpectatorAccessError("Match unavailable or access denied")
        current = self.privileged.get(kind, uid)
        if current and current["game_id"] == game_id and current["ws"] is ws and current["session_id"] == session_id:
            if kind == "cards":
                await self._send_private_cards(game, uid, current)
            return False  # already granted for this view
        await self._end_privileged(self.privileged.matching(kind=kind, uid=uid), "switched match")
        await self.audit_admin(uid, self.GRANT_AUDIT[kind][0], target_type="game", target_id=game_id)
        self.privileged.set(kind, uid, game_id, ws, session_id)
        if kind == "cards":
            await self._send_private_cards(game, uid, self.privileged.get(kind, uid))
        return True

    async def end_privileged(self, kind, uid, game_id, reason):
        """The administrator hides the cards (or gives up admin voice) for this match."""
        found = [(k, u, g) for k, u, g in self.privileged.matching(kind=kind, uid=uid) if g["game_id"] == game_id]
        await self._end_privileged(found, reason)
        return bool(found)

    def privileged_active(self, kind, uid, game_id, ws):
        """Whether a grant of this kind is live for exactly this administrator, match and socket."""
        grant = self.privileged.get(kind, uid)
        return bool(grant and grant["game_id"] == game_id and grant["ws"] is ws
                    and self.spectators.members.get(game_id, {}).get(uid) is ws
                    and self.spectators.is_admin(game_id, uid)
                    and self.spectators.admin_session(game_id, uid) == grant["session_id"])

    async def _end_privileged(self, found, reason):
        for kind, uid, grant in found:
            if self.privileged.get(kind, uid) is not grant:
                continue  # already ended
            self.privileged.pop(kind, uid)
            if kind == "cards":
                # Private hands still waiting for that view are withdrawn (nothing built before the end of the
                # grant is written after it), then the view is told to clear what it shows. A dead connection
                # has nothing left to clear.
                ws_outbox.withdraw(grant["ws"], grant["game_id"], ("admin_private_cards",))
                ws_outbox.send(grant["ws"], cleared_message(grant["game_id"], reason))
            if self.on_privileged_end:
                try:
                    await self.on_privileged_end(kind, uid, grant)
                except Exception:
                    log.exception("ending an administrator's privileged access failed")
            try:
                await self.audit_admin(uid, self.GRANT_AUDIT[kind][1], target_type="game",
                                       target_id=grant["game_id"], reason=reason)
            except Exception:
                log.warning("the end of a privileged grant could not be audited")

    async def _send_private_cards(self, game, uid, grant):
        hands, active = self._rules(game).admin_hands(game.get("state") or {})
        # Always the full current hands, so a skipped (slow) update is made good by the next one.
        if await send_within(grant["ws"], private_hands_message(game, hands, active)) == "failed":
            await self._end_privileged([("cards", uid, grant)], "disconnected")

    async def _push_private_cards(self, game):
        live, ended = [], []
        for kind, uid, grant in self.privileged.matching(kind="cards", game_id=game["id"]):
            if self.privileged_active("cards", uid, game["id"], grant["ws"]) and self.seat_of(game, uid) is None:
                live.append((uid, grant))
            else:
                ended.append((kind, uid, grant))
        await self._end_privileged(ended, "session ended")
        # Each administrator's view separately, so one slow connection never delays another.
        await asyncio.gather(*(self._send_private_cards(game, uid, grant) for uid, grant in live))

    async def admin_inspection(self, uid, game_id):
        """Read-only supervision data of a live match (public facts only). Refused to a player of it."""
        game = require_supervisable(await self.get(game_id), uid, self.seat_of)
        key = (uid, game_id)
        if self.clock() - self._inspected.get(key, 0) >= 600:
            await self.audit_admin(uid, "match_inspected", target_type="game", target_id=game_id)
            self._inspected[key] = self.clock()
        events = await self.db.game_events.find(self._scope({"game_id": game_id}), {"_id": 0}).sort(
            "ts", -1).limit(40).to_list(40)
        hands = (game.get("state") or {}).get("hands")
        counts = [len(h) if isinstance(h, list) else 0 for h in hands] if isinstance(hands, list) else []
        return {"game": game, "spectator": self.spectator_view(game), "hand_counts": counts,
                "ordinary_spectators": self.spectators.count(game_id),
                "admin_ids": self.spectators.admin_users(game_id), "events": list(reversed(events)),
                "last_action_at": game.get("updated_at")}

    async def handle(self, uid, msg):
        started = time.perf_counter()
        try:
            return await self._handle(uid, msg)
        except SaveConflict:
            # The stored match is being reloaded and sent to everybody.
            return {"type": "error", "message": "The match has changed. Please try again."}
        finally:
            METRICS.observe("game.action", time.perf_counter() - started)

    async def _handle(self, uid, msg):
        gid = msg.get("game_id")
        game = self.games.get(gid)
        if not game or self.seat_of(game, uid) is None:
            return {"type": "error", "message": "Game not found"}
        seat = self.seat_of(game, uid)
        action = msg.get("action")
        timeout_outcome = None
        action_error = None
        exit_requested = False
        async with self._locked(gid):
            if game["status"] != "active":
                return {"type": "error", "message": "Match has already ended"}
            if match_pause.frozen(game):
                view = match_pause.public_view(game)
                return {"type": "error", "code": "match_paused", "game_id": gid, "message": view["message"]}
            if self._ensure_turn_deadline(game):
                await self._persist_turn_timing(game)
                self._schedule_turn_timeout(game)
            timeout_outcome = await self._advance_turn_timer_locked(game)
            if timeout_outcome in TIMEOUT_ACTIONS:
                pass
            elif action == "exit":
                exit_requested = True
            else:
                rounds_before = len(game["state"]["rounds"])
                try:
                    public, deal_wait = self._rules(game).apply(game, seat, action, msg)
                    if deal_wait:
                        self._begin_dealing(game)
                except GameError as e:
                    action_error = str(e)
                else:
                    await self._log(gid, action, seat, public)
                    await self._after_change(game, rounds_before)
        if timeout_outcome in TIMEOUT_ACTIONS:
            await self.broadcast(game)
            if game.get("status") == "active":
                self.kick_bots(gid)
            if timeout_outcome == "auto_play":
                return {"type": "error", "message": "Turn expired. An automatic legal card was played."}
            if timeout_outcome == "auto_decision":
                return {"type": "error", "message": "Turn expired. The default choice was made automatically."}
            if timeout_outcome == "forfeit":
                return {"type": "error", "message": "Turn expired during a decision. The match was forfeited."}
            return {"type": "error", "message": "Turn expired, but the game engine could not recover the turn."}
        if action_error:
            if timeout_outcome in ("grace", "turn_started"):
                await self.broadcast(game)
            if timeout_outcome == "turn_started":
                self.kick_bots(gid)
            return {"type": "error", "message": action_error}
        if exit_requested:
            return await self.cancel(gid, uid)
        await self.broadcast(game)
        self.kick_bots(gid)
        return None

    def _turn_seat(self, game):
        return self._rules(game).turn_seat(game)

    def _turn_key(self, game):
        seat = self._turn_seat(game)
        if seat is None:
            return None
        state = game["state"]
        return f"{state.get('seq', 0)}:{state.get('phase')}:{seat}"

    def _assign_turn_deadline(self, game):
        key = self._turn_key(game) if game.get("status") == "active" else None
        if key is None:
            game["turn_id"] = None
            game["turn_deadline"] = None
            game["turn_phase"] = None
            game["turn_grace_deadline"] = None
            game["deal_deadline"] = None
            return
        if self._waiting_for_deal(game, key):
            return  # only _start_first_turn may end this wait
        self._start_turn_clock(game, key)

    def _start_turn_clock(self, game, key):
        duration = game.get("turn_duration", DEFAULT_TURN_DURATION)
        if duration not in TURN_DURATIONS:
            duration = DEFAULT_TURN_DURATION
        game["turn_duration"] = duration
        game["turn_id"] = key
        game["turn_deadline"] = utc_iso(self.clock() + self._rules(game).turn_seconds(game, duration))
        game["turn_phase"] = "normal"
        game["turn_grace_deadline"] = None
        game["deal_deadline"] = None

    @staticmethod
    def _waiting_for_deal(game, key):
        """True while turn `key` waits for the clients to finish showing the deal."""
        return (game.get("turn_phase") == "dealing" and game.get("turn_id") == key
                and deadline_timestamp(game.get("deal_deadline")) is not None)

    def _human_seats(self, game):
        valid = range(self._rules(game).seat_count())
        return {p.get("seat") for p in game.get("players", ())
                if not p.get("is_bot") and isinstance(p.get("seat"), int) and not isinstance(p.get("seat"), bool)
                and p.get("seat") in valid}

    def _begin_dealing(self, game):
        """Trump was just confirmed: hold the first turn until the deal has been shown.

        Must follow Match.select_trump with no await in between. get() repairs a missing turn deadline
        without the match lock, so a reconnect in that gap would start the first turn's timer early."""
        key = self._turn_key(game)
        if key is None or not self._human_seats(game):
            return  # nobody to wait for: _after_change starts the turn normally
        game["turn_id"] = key
        game["turn_phase"] = "dealing"
        game["turn_deadline"] = None
        game["turn_grace_deadline"] = None
        game["deal_deadline"] = utc_iso(self.clock() + DEAL_CONFIRM_LIMIT)
        self.deal_confirmations[game["id"]] = (key, set())
        self._schedule_turn_timeout(game)

    async def confirm_deal(self, uid, msg):
        """A player's client finished showing the deal. Anything that does not match is ignored: the sender
        must hold a human seat in this match, for the round that is being dealt, while it is waiting."""
        gid, round_no = msg.get("game_id"), msg.get("round")
        game = self.games.get(gid) if isinstance(gid, str) else None
        seat = self.seat_of(game, uid) if game else None
        if seat is None or not isinstance(round_no, int) or isinstance(round_no, bool):
            return
        started = False
        async with self._locked(gid):
            if (match_pause.frozen(game) and game.get("status") == "active" and seat in self._human_seats(game)
                    and game.get("turn_phase") == "dealing" and game.get("turn_id") == self._turn_key(game)
                    and round_no == game["state"].get("round_no")):
                # Paused during the deal: remember it; the first turn starts only after the resume.
                turn_id, seats = self.deal_confirmations.get(gid) or (None, set())
                self.deal_confirmations[gid] = (game["turn_id"], (seats if turn_id == game["turn_id"] else set()) | {seat})
                return
            if (game.get("status") != "active" or seat not in self._human_seats(game)
                    or not self._waiting_for_deal(game, self._turn_key(game))
                    or round_no != game["state"].get("round_no")):
                return
            # At or past the safety limit the fallback wins, even if this message got the lock first.
            started = await self._advance_turn_timer_locked(game) == "turn_started"
            if not started:
                turn_id, seats = self.deal_confirmations.get(gid) or (None, set())
                if turn_id != game["turn_id"]:
                    seats = set()  # first confirmation since a restart
                seats.add(seat)
                self.deal_confirmations[gid] = (game["turn_id"], seats)
                if self._human_seats(game) <= seats:
                    started = await self._start_first_turn(game, "confirmed")
        if started:
            await self.broadcast(game)
            self.kick_bots(gid)

    async def _start_first_turn(self, game, reason):
        """End the dealing wait and start the first turn with its full duration. Call with the match lock
        held. The phase changes before the first await, so it can only happen once per deal."""
        if not self._waiting_for_deal(game, self._turn_key(game)):
            return False
        _, seats = self.deal_confirmations.pop(game["id"], (None, set()))
        self._start_turn_clock(game, game["turn_id"])
        self._schedule_turn_timeout(game)  # replaces the safety-limit timer
        await self._persist_turn_timing(game)
        await self._log(game["id"], "first_turn_started", self._turn_seat(game),
                        {"reason": reason, "confirmed_seats": sorted(seats), "turn_id": game["turn_id"]})
        return True

    def _ensure_turn_deadline(self, game):
        if match_pause.frozen(game):
            return False  # paused: the missing deadlines are on purpose and must never be repaired
        previous_duration = game.get("turn_duration")
        previous_turn_id = game.get("turn_id")
        previous_timing = (game.get("turn_deadline"), game.get("turn_phase"), game.get("turn_grace_deadline"))
        fallback_duration = (self._public_duration(self._rules(game)) if game.get("is_public")
                             else DEFAULT_TURN_DURATION)
        duration = game.get("turn_duration", fallback_duration)
        if duration not in TURN_DURATIONS:
            duration = fallback_duration
        game["turn_duration"] = duration
        key = self._turn_key(game) if game.get("status") == "active" else None
        if key is None:
            game["turn_id"] = None
            game["turn_deadline"] = None
            game["turn_phase"] = None
            game["turn_grace_deadline"] = None
            game["deal_deadline"] = None
            return (previous_duration != duration or previous_turn_id is not None
                    or any(value is not None for value in previous_timing))
        if self._waiting_for_deal(game, key):
            return previous_duration != duration  # no deadline on purpose: nothing to repair
        deadline = deadline_timestamp(game.get("turn_deadline"))
        if game.get("turn_id") != key or deadline is None:
            self._assign_turn_deadline(game)
            return True
        if game.get("turn_phase") not in ("normal", "grace"):
            game["turn_phase"] = "normal"
            game["turn_grace_deadline"] = None
        if game.get("turn_phase") == "grace":
            if deadline_timestamp(game.get("turn_grace_deadline")) is None:
                # Recover the original five-second window from the durable normal deadline.
                game["turn_grace_deadline"] = utc_iso(deadline + TURN_GRACE_SECONDS)
        else:
            game["turn_grace_deadline"] = None
        return (previous_duration != duration or previous_turn_id != game.get("turn_id")
                or previous_timing != (game.get("turn_deadline"), game.get("turn_phase"), game.get("turn_grace_deadline")))

    def _timer_deadline_value(self, game):
        if game.get("turn_phase") == "dealing":
            return game.get("deal_deadline")
        if game.get("turn_phase") == "grace":
            return game.get("turn_grace_deadline")
        return game.get("turn_deadline")

    def _timer_token(self, game):
        return (game.get("turn_id"), game.get("turn_phase"), self._timer_deadline_value(game))

    def _deadline_expired(self, game):
        deadline = deadline_timestamp(self._timer_deadline_value(game))
        return deadline is not None and self.clock() >= deadline

    async def _persist_turn_timing(self, game):
        await self.db.games.update_one(self._scope({"id": game["id"]}), {"$set": {
            "turn_duration": game.get("turn_duration", DEFAULT_TURN_DURATION),
            "turn_id": game.get("turn_id"), "turn_deadline": game.get("turn_deadline"),
            "turn_phase": game.get("turn_phase"), "turn_grace_deadline": game.get("turn_grace_deadline"),
            "deal_deadline": game.get("deal_deadline"),
        }})

    def _schedule_turn_timeout(self, game):
        gid = game["id"]
        if match_pause.frozen(game):
            self._cancel_turn_timeout(gid)
            return
        deadline = deadline_timestamp(self._timer_deadline_value(game))
        token = self._timer_token(game)
        previous = self.turn_timers.get(gid)
        if (previous and not previous.done() and self.turn_timer_tokens.get(gid) == token
                and self.schedule_turn_timers and token[0] and deadline is not None):
            return
        previous = self.turn_timers.pop(gid, None)
        self.turn_timer_tokens.pop(gid, None)
        if previous and not previous.done() and previous is not asyncio.current_task():
            previous.cancel()
        if not self.schedule_turn_timers or not game.get("turn_id"):
            return
        if deadline is None:
            return
        self.turn_timer_tokens[gid] = token
        self.turn_timers[gid] = asyncio.create_task(self._wait_for_turn_deadline(gid, token, deadline))

    def _cancel_turn_timeout(self, gid):
        task = self.turn_timers.pop(gid, None)
        self.turn_timer_tokens.pop(gid, None)
        if task and not task.done() and task is not asyncio.current_task():
            task.cancel()

    async def _wait_for_turn_deadline(self, gid, token, deadline):
        try:
            while True:
                remaining = deadline - self.clock()
                if remaining <= 0:
                    break
                await self.sleep(remaining)
            await self._timeout_turn(gid, token)
        except asyncio.CancelledError:
            return

    async def _timeout_turn(self, gid, token):
        async with self._locked(gid):
            game = self.games.get(gid)
            if not game:
                return None
            timed_out = await self._timeout_turn_locked(game, token)
        if timed_out:
            await self.broadcast(game)
            if game.get("status") == "active":
                self.kick_bots(gid)
        return timed_out

    async def _advance_turn_timer_locked(self, game):
        """Process every elapsed phase while holding the per-game lock."""
        while game.get("status") == "active" and not match_pause.frozen(game) and self._deadline_expired(game):
            outcome = await self._timeout_turn_locked(game, self._timer_token(game))
            if outcome != "grace" or not self._deadline_expired(game):
                return outcome
        return None

    async def _timeout_turn_locked(self, game, expected_token):
        if (game.get("status") != "active" or not expected_token or match_pause.frozen(game)
                or self._timer_token(game) != expected_token or not self._deadline_expired(game)):
            return None
        if game.get("turn_phase") == "dealing":
            return "turn_started" if await self._start_first_turn(game, "time_limit") else None
        rules = self._rules(game)
        if game.get("turn_phase") == "normal" and rules.has_grace(game):
            normal_deadline = deadline_timestamp(game.get("turn_deadline"))
            if normal_deadline is None:
                return None
            game["turn_phase"] = "grace"
            game["turn_grace_deadline"] = utc_iso(normal_deadline + TURN_GRACE_SECONDS)
            await self._persist_turn_timing(game)
            seat = self._turn_seat(game)
            await self._log(game["id"], "turn_grace_started", seat,
                            {"turn_id": game.get("turn_id"), "grace_deadline": game["turn_grace_deadline"]})
            self._schedule_turn_timeout(game)
            return "grace"

        seat = self._turn_seat(game)
        if seat is None:
            return None
        rounds_before = len(game["state"]["rounds"])
        expired_phase = game["state"].get("phase")
        card_turn = expired_phase == "playing"
        # The game's default for the expired turn (see its timeout_action), applied like any other action.
        try:
            action, data = rules.timeout_action(game, seat)
            _, deal_wait = rules.apply(game, seat, action, data)
            if deal_wait:
                self._begin_dealing(game)
        except (GameError, IndexError, KeyError, TypeError, ValueError) as error:
            # Never invent an action or bypass the rules: the engine's own recovery is a forfeit.
            await self._log(game["id"], "timeout_auto_play_failed" if card_turn else "timeout_default_failed", seat,
                            {"phase": expired_phase, "reason": str(error)[:160]})
            rounds_before = len(game["state"]["rounds"])
            try:
                rules.forfeit(game["state"], seat)
            except GameError:
                return "error"
            await self._log(game["id"], "timeout_forfeit", seat,
                            {"phase": expired_phase, "reason": "automatic_card_unavailable"} if card_turn
                            else {"phase": expired_phase})
            await self._after_change(game, rounds_before)
            return "forfeit"
        if action == "play":
            await self._log(game["id"], "turn_auto_play", seat, {"card": data["card"], "turn_id": game.get("turn_id")})
            await self._after_change(game, rounds_before)
            return "auto_play"
        await self._log(game["id"], "turn_auto_decision", seat,
                        {"phase": expired_phase, **data, "turn_id": game.get("turn_id")})
        await self._after_change(game, rounds_before)
        return "auto_decision"

    async def cancel(self, gid, uid):
        """Authoritative, idempotent match-wide cancellation (Exit Match).

        Stake table: the player who exited loses their entry; everyone else gets theirs back. The refunds
        are part of the plan stored with the cancellation, so they cannot be lost."""
        forfeited = False
        try:
            async with self._locked(gid):
                game = self.games.get(gid)
                if not game or game["status"] != "active":
                    return None  # already cancelled/finished: the single broadcast was already sent
                if match_pause.frozen(game):
                    raise MatchPaused("You cannot exit while the match is paused.")
                seat = self.seat_of(game, uid)
                rules = self._rules(game)
                if rules.exit_forfeits:
                    # The exiting player's team forfeits and the other team wins: stored as a finished match
                    # (its result and settlement plan in one update), like any other match end.
                    rules.forfeit(game["state"], seat)
                    await self._persist_completed_game(game)
                    await self._log_quietly(gid, "exit_match", seat, {"forfeit": True})
                    forfeited = True
                else:
                    rules.cancel(game["state"], seat)
                    await self._commit_end(game, "exit_refund", {
                        "state": game["state"], "status": "cancelled", "cancelled_by": uid, "updated_at": now_iso(),
                    }, exited_by=uid)
                    # Only now: until it is stored, the match must not be loaded again as an active one.
                    self._retire(game)
                    await self._log_quietly(gid, "exit_match", seat, {})
                    await self.settlements.settle(gid)
        except SaveConflict:
            return None  # it ended another way first; the stored result is being sent to everybody
        if forfeited:
            await self.broadcast(game)  # the final result, to players and spectators
            return None
        if self.on_game_end:
            await self.on_game_end(gid, game["room_code"])
        name = next(p["username"] for p in game["players"] if p["user_id"] == uid)
        await self.broadcast_spectators(game)
        self.spectators.clear(gid)
        await self.hub.send_many([p["user_id"] for p in game["players"]], {
            "type": "match_cancelled", "game_id": gid, "room_code": game["room_code"], "by": name,
            "message": "The match has ended because a player exited."})
        return None

    ADMIN_CANCEL_MESSAGE = "An administrator ended this match. No points were awarded."

    async def admin_cancel(self, gid, admin, reason):
        """An administrator ends an active match of any game for everybody (outcome "admin_void").

        Under the match's lock (after any move, timeout, bot turn, exit or deal confirmation in progress), the
        final state and the settlement plan are stored in one update, and only while the stored match is
        still active and unchanged since this process last saved it. Nothing is changed in memory until that
        update succeeded. Returns {"result": "cancelled" | "not_active" | "conflict", "game": ...}.

        The plan gives every person their entry back (once their entry is proven), keeps the rewards of
        completed rounds, and adds an informational history row; it counts for nothing else."""
        async with self._locked(gid):
            game = self.games.get(gid)
            if not game or game["status"] != "active":
                return {"result": "not_active", "game": None}
            rules = self._rules(game)
            state = copy.deepcopy(game["state"])
            rules.admin_void(state)  # GameError: the match ended meanwhile
            now = now_iso()
            fields = {"state": state, "status": "cancelled", "cancel_kind": "admin", "pause": None,
                      "cancelled_by_admin": {"user_id": admin["user_id"], "username": admin.get("username")},
                      "cancel_reason": reason, "cancelled_at": now, "updated_at": now}
            try:
                await self._commit_end(game, "admin_void", fields)
            except SaveConflict:
                return {"result": "conflict", "game": None}  # it ended another way first
            # Only now: until it is stored, the match must not be loaded again as an active one.
            self._retire(game)
            await self._log_quietly(gid, "admin_cancelled", None, {})
            await self.settlements.settle(gid)
        if self.on_game_end:
            try:
                await self.on_game_end(gid, game["room_code"])  # voice
            except Exception:
                log.exception("match-end hook failed after an administrative cancellation")
        await self.broadcast_spectators(game)
        self.spectators.clear(gid)
        await self.hub.send_many([p["user_id"] for p in game["players"] if not p.get("is_bot")], {
            "type": "match_cancelled", "game_id": gid, "room_code": game["room_code"], "by": "An administrator",
            "by_admin": True, "reason": reason, "message": self.ADMIN_CANCEL_MESSAGE})
        return {"result": "cancelled", "game": game}

    # ---------- pause and resume (Phase 2B, match_pause.py) ----------
    def _cancel_match_tasks(self, gid):
        """Stop every task that could move a paused match. Each one re-checks under the lock anyway."""
        self._cancel_turn_timeout(gid)
        for tasks in (self.timers, self.bot_tasks):
            task = tasks.pop(gid, None)
            if task and not task.done() and task is not asyncio.current_task():
                task.cancel()

    async def _store_pause(self, game, new_pause, extra=None):
        """Store ``new_pause`` (None ends it) only while the stored match is the one this process knows:
        still active, unsettled, at the same move and at the same pause revision. Returns True when stored,
        False when the stored match differs (SaveConflict path). Raises when it is unknown (database error)."""
        old_rev = (game.get("pause") or {}).get("rev")
        query = self._unended(game, check_seq=True)
        query = {**query, "pause.rev": old_rev} if old_rev is not None else {**query, "pause": None}
        changes = {**(extra or {}), "pause": new_pause}
        result = await self._games.update_one(query, {"$set": changes})
        if result.matched_count:
            return True
        # Maybe an earlier attempt was stored after all (its reply was lost).
        stored = await self._games.find_one(self._scope({"id": game["id"]}), {"_id": 0, "pause": 1, "status": 1})
        mine = (new_pause or {}).get("rev")
        theirs = ((stored or {}).get("pause") or {}).get("rev")
        return bool(stored and stored.get("status") == "active" and new_pause is not None and theirs == mine)

    def _hold_for_recovery(self, game, *, halting=False):
        """Startup recovery and graceful shutdown (memory only, never stored): freeze the match. The deadlines
        are repaired in memory first (as a normal load would) and kept in the hold, so end_recovery restores
        and stores a complete clock. A match already stored as paused keeps its own frozen clock.
        ``halting`` (graceful shutdown): the clock is the one running right now, measured at this freeze, never
        from an earlier restart's reference."""
        now = self.clock()
        stored = None
        if not game.get("pause"):
            self._ensure_turn_deadline(game)
            if game["state"]["phase"] == "round_over" and deadline_timestamp(game.get("next_round_at")) is None:
                game["next_round_at"] = utc_iso(now + NEXT_ROUND_DELAY)
            stored = {field: game.get(field) for field in match_pause.TIMING_FIELDS}
            stored["turn_phase"] = game.get("turn_phase")
            game.update({field: None for field in match_pause.TIMING_FIELDS})
        game["recovery"] = {"since": utc_iso(now), "stored": stored, "frozen": None, "ready": []}
        if stored is not None and halting:
            game["recovery"]["frozen"] = self._clip_clock(game, match_pause.capture(stored, now))
        elif stored is not None and self.restart_ref_known:
            game["recovery"]["frozen"] = self._recovery_clock(game)
        self._cancel_match_tasks(game["id"])

    def _clock_limits(self, game):
        """The full length of every clock: a recovered remaining time is never longer."""
        try:
            turn = self._rules(game).turn_seconds(game, game.get("turn_duration", DEFAULT_TURN_DURATION))
        except Exception:  # noqa: BLE001 - the longest configurable turn
            turn = max(TURN_DURATIONS)
        return {"turn_ms": int(turn * 1000), "grace_ms": TURN_GRACE_SECONDS * 1000,
                "deal_ms": DEAL_CONFIRM_LIMIT * 1000, "next_round_ms": int(NEXT_ROUND_DELAY * 1000)}

    def _recovery_clock(self, game, *, conservative=False):
        """The remaining time of every clock of a held match, measured when the previous backend stopped
        (restart_ref), or at the match's own later stored activity (``updated_at``, or ``clock_at`` when a
        restart or resume last rebuilt its clock), whichever is latest, so nothing is ever credited twice.
        Without a reference (or ``conservative``) it is measured now: the downtime counts, never extra time.
        Never negative, never longer than the clock's full length."""
        rec = game.get("recovery") or {}
        stored = rec.get("stored")
        if stored is None:
            return None
        now = self.clock()
        at = now
        activity = [deadline_timestamp(game.get("updated_at")), deadline_timestamp(game.get("clock_at"))]
        activity = [value for value in activity if value is not None]
        ref = self.restart_ref
        carried = self.restart_carried.get(game["id"])
        # A carried (older) reference applies only to a match the previous backend never got to move: one stored
        # after that moment was recovered by it, so it ran until the previous backend stopped (restart_ref).
        if carried is not None and not any(value > carried for value in activity):
            ref = carried
        if ref is not None and not conservative:
            evidence = [ref, *activity]
            at = min(now, max(value for value in evidence if value is not None))
        return self._clip_clock(game, match_pause.capture(stored, at))

    def _clip_clock(self, game, clock):
        """Never negative, never longer than the clock's full length."""
        for field, limit in self._clock_limits(game).items():
            if clock.get(field) is not None:
                clock[field] = max(0, min(clock[field], limit))
        return clock

    def resolve_restart(self, ref, carried=None):
        """The previous backend's stop time is known (server.py, after reading its heartbeat)."""
        self.restart_ref = ref
        self.restart_carried = dict(carried or {})
        self.restart_ref_known = True
        for game in self.games.values():
            rec = game.get("recovery")
            if rec and rec.get("stored") is not None and rec.get("frozen") is None:
                rec["frozen"] = self._recovery_clock(game)

    def held_references(self):
        """{match id: the moment it is measured from} for every match still held by startup recovery whose
        reference is known (server_heartbeat carry)."""
        held = {}
        for gid, game in self.games.items():
            rec = game.get("recovery")
            if rec and rec.get("stored") is not None and game.get("status") == "active" and not rec.get("halted"):
                ref = self.restart_carried.get(gid, self.restart_ref)
                if ref is not None:
                    held[gid] = ref
        return held

    async def halt_all(self):
        """Graceful shutdown: hold every match (memory only) under its lock, so nothing moves after the
        shutdown time is stored. Their stored deadlines stay as they are; the next start credits the downtime.
        From here on nothing releases a hold or resumes a match (halting): a startup recovery pass or a
        player's readiness can never end a shutdown hold."""
        self.halting = True
        for gid in list(self.games):
            async with self._locked(gid):
                game = self.games.get(gid)
                if game and game.get("status") == "active" and not match_pause.recovering(game):
                    self._hold_for_recovery(game, halting=True)
                    game["recovery"]["halted"] = True  # shutting down: not a restart hold to carry
                for tasks in (self.resume_tasks, self.restart_wait_tasks):
                    task = tasks.pop(gid, None)
                    if task and not task.done() and task is not asyncio.current_task():
                        task.cancel()

    # ---------- restart reconnection hold ----------
    def _restart_wait_seats(self, game, turn_phase):
        """The human seats whose readiness a restarted match waits for, and whether one ("any") or every
        ("all") of them must be ready. None when nobody needs to be waited for (a bot's turn, between rounds)."""
        humans = self._human_seats(game)
        if not humans or game.get("status") != "active":
            return None
        if turn_phase == "dealing":
            return sorted(humans), "all"  # every human confirms the deal
        seat = self._turn_seat(game)
        if seat is None:
            return None
        seats = {seat}
        if (game.get("state") or {}).get("phase") in ("koth_decision", "gs_decision"):
            seats.add((seat + 2) % 4)  # either teammate may answer a team decision
        seats &= humans
        return (sorted(seats), "any") if seats else None

    def _restart_wait_over(self, game, turn_phase):
        """(over, created). Creates the wait the first time (its end never moves afterwards)."""
        rec = game["recovery"]
        if rec.get("wait") is None:
            wanted = self._restart_wait_seats(game, turn_phase)
            if wanted is None:
                return True, False
            seats, mode = wanted
            base = self.ready_at if self.ready_at is not None else self.clock()
            until = base + RESTART_RECONNECT_WAIT_SECONDS
            names = [p.get("username") for p in game["players"] if p.get("seat") in seats]
            rec["wait"] = {"seats": seats, "mode": mode, "until": until, "until_iso": utc_iso(until), "names": names}
            self._schedule_restart_wait(game["id"], until)
            created = True
        else:
            created = False
        wait = rec["wait"]
        ready = set(rec.get("ready") or ())
        satisfied = set(wait["seats"]) <= ready if wait["mode"] == "all" else bool(ready & set(wait["seats"]))
        return satisfied or self.clock() >= wait["until"], created

    def _schedule_restart_wait(self, gid, until):
        old = self.restart_wait_tasks.pop(gid, None)
        if old and not old.done() and old is not asyncio.current_task():
            old.cancel()

        async def expire():
            try:
                while (remaining := until - self.clock()) > 0:
                    await self.sleep(remaining)
                if not self.halting and self.restart_release_allowed():
                    await self.end_recovery(gid)
            except asyncio.CancelledError:
                return

        try:
            self.restart_wait_tasks[gid] = asyncio.create_task(expire())
        except RuntimeError:
            return

    async def player_synced(self, gid, uid):
        """A seated player's connection received the match state (server.py, after sending a sync reply). During
        a restart's reconnection hold this makes the seat ready; once the seats waited for are ready the resume
        countdown starts. Repeated or late acknowledgements change nothing; nobody else can make a seat ready."""
        game = self.games.get(gid)
        if self.halting or not game or not match_pause.recovering(game) or game["recovery"].get("halted"):
            return None
        seat = self.seat_of(game, uid)
        if seat is None or seat not in self._human_seats(game):
            return None
        rec = game["recovery"]
        if seat not in rec.setdefault("ready", []):
            rec["ready"].append(seat)
        if rec.get("wait") is not None and self.restart_release_allowed():
            return await self.end_recovery(gid)
        return None

    async def end_recovery(self, gid):
        """The maintenance state is known and applied (server.run_pause_pass): let a match held at startup
        continue with exactly the time it had when it was loaded. A stored pause (an administrator's, or
        maintenance's when the pass has just placed it) keeps it paused; a stored countdown starts again.
        Fail closed: if the restored clock cannot be stored, the match stays held and the next pass retries.

        Reconnection hold: when the clock waits for a human player, the match stays held until that player is
        ready (player_synced) or the wait ends (RESTART_RECONNECT_WAIT_SECONDS after ready_at); then the
        preserved clock is stored inside a resume countdown (3 s, synchronised), and _finish_resume continues it.
        Returns "resumed", "countdown", "awaiting_players", "still_paused", "not_recovering", "waiting",
        "halted", "unsaved" or "conflict"."""
        resumed, changed = False, True
        try:
            async with self._locked(gid):
                game = self.games.get(gid)
                if not game or not match_pause.recovering(game):
                    return "not_recovering"
                if self.halting or game["recovery"].get("halted"):
                    return "halted"  # a shutdown hold is never released
                if not self.restart_ref_known:
                    return "waiting"  # the previous backend's stop time is not read yet: still held
                if game.get("status") != "active" or game.get("pause"):
                    if (game.get("status") == "active" and not match_pause.holds(game)
                            and (game.get("pause") or {}).get("resume_at")):
                        # Stored mid-countdown: the players it waits for get the same reconnection hold.
                        over, created = self._restart_wait_over(game, (game["pause"].get("frozen") or {}).get("turn_phase"))
                        if not over:
                            if not created:
                                return "awaiting_players"
                            outcome, changed = "awaiting_players", True
                            raise _Waiting
                    game.pop("recovery", None)
                    self._cancel_restart_wait(gid)
                    if match_pause.resuming(game):
                        await self._restart_countdown(game)
                    outcome = "still_paused"
                else:
                    now = self.clock()
                    rec = game["recovery"]
                    clock = rec.get("frozen") or self._recovery_clock(game)
                    stored_phase = (rec.get("stored") or {}).get("turn_phase", game.get("turn_phase"))
                    over, created = self._restart_wait_over(game, stored_phase)
                    if not over:
                        if not created:
                            return "awaiting_players"
                        outcome = "awaiting_players"
                        raise _Waiting
                    if rec.get("wait") is not None:
                        # Waited for a player: the preserved clock is stored inside the resume countdown.
                        new = {"holds": {}, "paused_at": utc_iso(now), "frozen": {**clock, "turn_phase": stored_phase},
                               "resume_at": utc_iso(now + match_pause.RESUME_COUNTDOWN_SECONDS), "rev": 1}
                        extra = {**{field: None for field in match_pause.TIMING_FIELDS}, "turn_id": game.get("turn_id"),
                                 "turn_phase": stored_phase,
                                 "turn_duration": game.get("turn_duration", DEFAULT_TURN_DURATION)}
                        try:
                            stored = await self._store_pause(game, new, extra)
                        except Exception as exc:  # noqa: BLE001 - still held: the next pass tries again
                            log.warning("match %s stays held after the restart (%s)", gid, type(exc).__name__)
                            return "unsaved"
                        if not stored:
                            raise SaveConflict("the stored match has changed")
                        game.update(extra)
                        game["pause"] = new
                        game.pop("recovery", None)
                        self._cancel_restart_wait(gid)
                        self._schedule_resume(game)
                        outcome = "countdown"
                        raise _Waiting  # broadcast, nothing else starts before the countdown ends
                    timing = match_pause.restored_timing(clock, now, TURN_GRACE_SECONDS)
                    # clock_at: when this clock was rebuilt. A later restart measures from here at the earliest,
                    # so repeated restarts never extend it.
                    timing["clock_at"] = utc_iso(now)
                    changes = {**timing, "turn_id": game.get("turn_id"),
                               "turn_phase": (rec.get("stored") or {}).get("turn_phase", game.get("turn_phase")),
                               "turn_duration": game.get("turn_duration", DEFAULT_TURN_DURATION)}
                    try:
                        result = await self._games.update_one({**self._unended(game, check_seq=True), "pause": None},
                                                              {"$set": changes})
                    except Exception as exc:  # noqa: BLE001 - still held: the next pass tries again
                        log.warning("match %s stays held after the restart (%s)", gid, type(exc).__name__)
                        return "unsaved"
                    if not result.matched_count:
                        raise SaveConflict("the stored match has changed")
                    game.update(timing)
                    game["turn_phase"] = changes["turn_phase"]
                    game.pop("recovery", None)
                    self._cancel_restart_wait(gid)
                    if game.get("turn_phase") == "dealing":
                        turn_id, seats = self.deal_confirmations.get(gid) or (None, set())
                        if turn_id == game.get("turn_id") and self._human_seats(game) <= seats:
                            await self._start_first_turn(game, "confirmed")
                    self._schedule_turn_timeout(game)
                    if game["state"]["phase"] == "round_over":
                        self._schedule_next(gid)
                    resumed = True
                    outcome = "resumed"
        except _Waiting:
            pass
        except SaveConflict:
            return "conflict"  # reloaded (see _locked); still held, the next pass tries again
        if changed:
            await self.broadcast(game)
        if resumed:
            self.kick_bots(gid)
        return outcome

    def _cancel_restart_wait(self, gid):
        task = self.restart_wait_tasks.pop(gid, None)
        if task and not task.done() and task is not asyncio.current_task():
            task.cancel()

    async def pause_hold(self, gid, kind, hold, *, still_wanted=None):
        """Place hold ``kind`` ("admin" or "maintenance") on an active match and stop its clock.

        Idempotent: a second hold of the same kind changes nothing. The remaining time is captured only when
        the clock stops (no earlier hold), so repeating a pause never changes it. ``still_wanted()`` is
        checked under the match lock just before anything is written (a stale maintenance pass does nothing).

        Fail closed: if the write fails for an unknown reason the match stays frozen in memory, is reported
        "unsaved" and the write is retried by retry_pause_writes. Returns one of "paused", "already_held",
        "not_active", "stale", "conflict", "unsaved"."""
        outcome, changed = None, False
        try:
            async with self._locked(gid):
                game = self.games.get(gid)
                if not game or game.get("status") != "active":
                    return "not_active"
                if kind in match_pause.holds(game):
                    return "already_held"
                if still_wanted is not None and not still_wanted():
                    return "stale"
                if not match_pause.frozen(game):
                    # Anything already due happens first (a timeout auto-play or default decision), so the
                    # remaining time is never negative and nothing due is lost.
                    if self._ensure_turn_deadline(game):
                        await self._persist_turn_timing(game)
                    if await self._advance_turn_timer_locked(game) is not None:
                        changed = True
                    if game.get("status") != "active":
                        outcome = "not_active"
                if outcome is None:
                    first = not game.get("pause")  # the stored deadlines are still set: clear them with it
                    base = game
                    if first and match_pause.recovering(game):
                        # Held since the restart: the clock kept by the hold (measured when the previous backend
                        # stopped; measured now while that is not known yet), not the cleared fields.
                        rec = game["recovery"]
                        clock = rec.get("frozen") or self._recovery_clock(game, conservative=True)
                        base = {**game, **match_pause.restored_timing(clock, self.clock(), TURN_GRACE_SECONDS),
                                "turn_phase": (rec.get("stored") or {}).get("turn_phase", game.get("turn_phase"))}
                    new = match_pause.with_hold(game.get("pause"), kind, hold, game=base, now=self.clock())
                    extra = {field: None for field in match_pause.TIMING_FIELDS} if first else None
                    try:
                        stored = await self._store_pause(game, new, extra)
                    except Exception as exc:  # noqa: BLE001 - unknown: freeze anyway, retry the write
                        log.warning("pause of match %s not confirmed yet (%s)", gid, type(exc).__name__)
                        stored = None
                    if stored is False:
                        raise SaveConflict("the stored match has changed")
                    game.update(extra or {})
                    game["pause"] = new
                    self._cancel_match_tasks(gid)
                    old = self.resume_tasks.pop(gid, None)
                    if old and not old.done():
                        old.cancel()
                    if stored is None:
                        self.pause_unsaved.add(gid)
                        outcome = "unsaved"
                    else:
                        self.pause_unsaved.discard(gid)
                        outcome = "paused"
                    changed = True
        except SaveConflict:
            return "conflict"  # the stored match is reloaded and sent to everybody (see _locked)
        if changed:
            await self.broadcast(self.games.get(gid) or game)
        return outcome

    async def release_hold(self, gid, kind, *, still_wanted=None):
        """Remove hold ``kind``. Another hold keeps the match paused; removing the last one starts the
        resume countdown. Idempotent: without that hold nothing changes, so a repeated resume never resets or
        extends a timer. Fail closed: if the change cannot be stored the match stays paused.
        Returns "resuming", "still_paused", "not_held", "not_active", "stale", "conflict", "unsaved"."""
        try:
            async with self._locked(gid):
                game = self.games.get(gid)
                if not game or game.get("status") != "active":
                    return "not_active"
                if kind not in match_pause.holds(game):
                    return "not_held"
                if still_wanted is not None and not still_wanted():
                    return "stale"
                if gid in self.pause_unsaved:
                    return "unsaved"  # the pause itself is not confirmed stored yet: nothing to build on
                new = match_pause.without_hold(game["pause"], kind, now=self.clock())
                try:
                    stored = await self._store_pause(game, new)
                except Exception as exc:  # noqa: BLE001
                    log.warning("resume of match %s not stored (%s): it stays paused", gid, type(exc).__name__)
                    return "unsaved"
                if not stored:
                    raise SaveConflict("the stored match has changed")
                game["pause"] = new
                outcome = "still_paused" if new["holds"] else "resuming"
                if outcome == "resuming":
                    self._schedule_resume(game)
        except SaveConflict:
            return "conflict"
        await self.broadcast(game)
        return outcome

    def _schedule_resume(self, game):
        gid = game["id"]
        pause = game.get("pause") or {}
        token = (pause.get("rev"), pause.get("resume_at"))
        old = self.resume_tasks.pop(gid, None)
        if old and not old.done() and old is not asyncio.current_task():
            old.cancel()
        try:
            self.resume_tasks[gid] = asyncio.create_task(self._resume_later(gid, token))
        except RuntimeError:
            return  # the event loop is closing: the next start restarts the countdown

    async def _restart_countdown(self, game):
        """Loaded during a resume countdown (after a restart): everybody gets the whole countdown again."""
        new = match_pause.restarted_countdown(game["pause"], self.clock())
        try:
            if await self._store_pause(game, new):
                game["pause"] = new
        except Exception as exc:  # noqa: BLE001 - the stored countdown is used as it is
            log.warning("resume countdown of match %s not restarted (%s)", game["id"], type(exc).__name__)
        self._schedule_resume(game)

    async def _resume_later(self, gid, token):
        try:
            deadline = deadline_timestamp(token[1])
            while deadline is not None and (remaining := deadline - self.clock()) > 0:
                await self.sleep(remaining)
            await self._finish_resume(gid, token)
        except asyncio.CancelledError:
            return

    async def _finish_resume(self, gid, token):
        """The countdown ended: rebuild the deadlines from the remaining time and let play continue."""
        started = False
        async with self._locked(gid):
            game = self.games.get(gid)
            if not game or game.get("status") != "active":
                return False
            pause = game.get("pause") or {}
            if self.halting or match_pause.recovering(game):
                return False  # end_recovery starts the countdown again once the maintenance state is known
            # Only the countdown that was scheduled: a new hold or another countdown makes this one stale.
            if not pause or pause.get("holds") or (pause.get("rev"), pause.get("resume_at")) != token:
                return False
            timing = match_pause.restored_timing(pause.get("frozen"), self.clock(), TURN_GRACE_SECONDS)
            timing["clock_at"] = utc_iso(self.clock())  # see end_recovery: a later restart never extends it
            try:
                stored = await self._store_pause(game, None, timing)
            except Exception as exc:  # noqa: BLE001 - fail closed: still paused, try again shortly
                log.warning("match %s could not be resumed yet (%s)", gid, type(exc).__name__)
                stored = None
            if not stored:
                if stored is False:
                    self.unsynced.add(gid)
                    self._schedule_resync(gid)
                else:
                    self._retry_resume_later(gid)
                return False
            game.update(timing)
            game["pause"] = None
            self.resume_tasks.pop(gid, None)
            if game.get("turn_phase") == "dealing":
                turn_id, seats = self.deal_confirmations.get(gid) or (None, set())
                if turn_id == game.get("turn_id") and self._human_seats(game) <= seats:
                    await self._start_first_turn(game, "confirmed")  # everybody finished watching meanwhile
            self._schedule_turn_timeout(game)
            if game["state"]["phase"] == "round_over":
                self._schedule_next(gid)
            started = True
            await self._log_quietly(gid, "match_resumed", None, {})
        if started:
            await self.broadcast(game)
            self.kick_bots(gid)
        return started

    def _retry_resume_later(self, gid):
        async def again():
            await asyncio.sleep(2)
            game = self.games.get(gid)
            if game and match_pause.resuming(game):
                pause = game["pause"]
                await self._finish_resume(gid, (pause.get("rev"), pause.get("resume_at")))

        try:
            self.resume_tasks[gid] = asyncio.create_task(again())
        except RuntimeError:
            return

    async def retry_pause_writes(self):
        """Background repair (called every few seconds): store pauses that are only in memory, and make sure
        every match counting down to resume has its countdown task. Never resumes anything by itself."""
        for gid in list(self.pause_unsaved):
            async with self._locked(gid):
                game = self.games.get(gid)
                if not game or game.get("status") != "active" or not game.get("pause"):
                    self.pause_unsaved.discard(gid)
                    continue
                stored_pause = await self._games.find_one(self._scope({"id": gid}), {"_id": 0, "pause": 1, "status": 1,
                                                                                      "state.seq": 1})
                if not stored_pause or stored_pause.get("status") != "active":
                    continue  # ended elsewhere: the resync path takes it from here
                if (stored_pause.get("pause") or {}).get("rev") == game["pause"].get("rev"):
                    self.pause_unsaved.discard(gid)
                    continue
                result = await self._games.update_one(self._unended(game, check_seq=True), {"$set": {
                    "pause": game["pause"], **{field: None for field in match_pause.TIMING_FIELDS}}})
                if result.matched_count:
                    self.pause_unsaved.discard(gid)
        for gid, game in list(self.games.items()):
            task = self.resume_tasks.get(gid)
            if match_pause.resuming(game) and (task is None or task.done()):
                self._schedule_resume(game)

    async def reconcile_maintenance(self, hold, still_wanted):
        """Make every loaded active match hold (``hold`` is a dict) or release (``hold`` is None) the
        maintenance pause. Each match is changed under its own lock; ``still_wanted()`` is checked again there,
        so a pass started before maintenance switched back never applies. Returns the progress."""
        progress = {"paused": [], "pending": [], "failed": [], "resumed": [], "changed": []}
        for gid in sorted(self.games):
            game = self.games.get(gid)
            if not game or game.get("status") != "active":
                continue
            try:
                if hold is not None:
                    outcome = await self.pause_hold(gid, "maintenance", hold, still_wanted=still_wanted)
                    if outcome == "paused":
                        progress["changed"].append(gid)
                    if outcome in ("paused", "already_held") and gid not in self.pause_unsaved:
                        progress["paused"].append(gid)
                    elif outcome == "not_active":
                        continue
                    elif outcome in ("conflict",):
                        progress["failed"].append(gid)
                    else:
                        progress["pending"].append(gid)
                else:
                    outcome = await self.release_hold(gid, "maintenance", still_wanted=still_wanted)
                    if outcome in ("resuming", "still_paused"):
                        progress["changed"].append(gid)
                        progress["resumed"].append(gid)
                    elif outcome in ("conflict", "unsaved"):
                        progress["failed"].append(gid)
                    elif outcome == "stale":
                        progress["pending"].append(gid)
            except Exception as exc:  # noqa: BLE001 - reported and retried on the next pass
                log.warning("maintenance pause of match %s failed (%s)", gid, type(exc).__name__)
                progress["failed"].append(gid)
        return progress

    # ---------- bots ----------
    def _bot_turn(self, game):
        return self._rules(game).bot_turn(game)

    def kick_bots(self, gid):
        if match_pause.frozen(self.games.get(gid)):
            return  # the resume kicks them again
        t = self.bot_tasks.get(gid)
        if t and not t.done():
            return
        self.bot_tasks[gid] = asyncio.create_task(self._run_bots(gid))

    async def _run_bots(self, gid):
        while True:
            game = self.games.get(gid)
            if not game or match_pause.frozen(game) or not self._bot_turn(game):
                return
            await self.sleep(self._rules(game).bot_delay(game["state"]))
            timeout_outcome = None
            async with self._locked(gid):
                game = self.games.get(gid)
                turn = (game and game["status"] == "active" and not match_pause.frozen(game)
                        and self._bot_turn(game))
                if not turn:
                    return  # also a bot that was waiting when the match was paused
                if self._ensure_turn_deadline(game):
                    await self._persist_turn_timing(game)
                    self._schedule_turn_timeout(game)
                timeout_outcome = await self._advance_turn_timer_locked(game)
                if timeout_outcome not in TIMEOUT_ACTIONS:
                    # A bot may still act during grace; the same lock decides the race with auto-play.
                    turn = self._bot_turn(game)
                    if not turn:
                        return
                    action, seat = turn
                    rules = self._rules(game)
                    rounds_before = len(game["state"]["rounds"])
                    data = rules.bot_action(game, action, seat)
                    try:
                        action, (_, deal_wait) = rules.bot_apply(game, seat, action, data)
                        if deal_wait:
                            self._begin_dealing(game)
                    except GameError as e:
                        log.error("bot action failed in %s: %s", gid, e)
                        return
                    await self._log(gid, action, seat, {**data, "bot": True})
                    await self._after_change(game, rounds_before)
            await self.broadcast(game)
            if timeout_outcome == "error":
                return

    async def _after_change(self, game, rounds_before):
        """Store a change made to ``game``. A round or match result is stored, together with the stats and
        medals it earns, before any of them is applied: if it cannot be stored, it never happened."""
        s = game["state"]
        new_rounds = s["rounds"][rounds_before:]
        counted = {e["round"] for e in game.get("round_effects") or []}
        for r in ([] if game.get("has_bots") or not self._rules(game).counts_round_wins else new_rounds):
            if r["round"] not in counted:
                winners = [p["user_id"] for p in game["players"] if p["team"] == r["winner_team"]]
                game.setdefault("round_effects", []).append(
                    {"round": r["round"], "type": r["type"], "winners": winners, "done": False})
        # Medals: the breakdown of a just-completed round comes from that round's own tricks (still in the
        # state until the next round is dealt) and is saved together with the state before it is awarded.
        recorded = {r.get("round") for r in game.get("medal_rounds") or []}
        for r in new_rounds:
            breakdown = round_breakdown(game, r, s.get("tricks"))
            if breakdown and breakdown["round"] not in recorded:
                game.setdefault("medal_rounds", []).append(breakdown)
        game["updated_at"] = now_iso()
        if s["phase"] == "match_over":
            await self._persist_completed_game(game)
            return
        self._assign_turn_deadline(game)
        new_round_result = s["phase"] == "round_over" and bool(new_rounds)
        if new_round_result:
            # One authoritative deadline shared by every client, reconnects and restarts.
            game["next_round_at"] = utc_iso(self.clock() + NEXT_ROUND_DELAY)
        elif s["phase"] != "round_over":
            game["next_round_at"] = None
        # Never onto a match stored as paused (a stale copy elsewhere): SaveConflict reloads the stored one.
        saved = await self._games.update_one({**self._unended(game, check_seq=bool(new_rounds)), "pause": None}, {"$set": {
            "state": s, "status": game["status"], "updated_at": game["updated_at"],
            "turn_duration": game["turn_duration"], "turn_id": game.get("turn_id"),
            "turn_deadline": game.get("turn_deadline"), "turn_phase": game.get("turn_phase"),
            "turn_grace_deadline": game.get("turn_grace_deadline"), "deal_deadline": game.get("deal_deadline"),
            "next_round_at": game.get("next_round_at"), "medal_rounds": game.get("medal_rounds") or [],
            "round_effects": game.get("round_effects") or [],
        }})
        if not saved.matched_count:
            raise SaveConflict("the stored match has changed")
        self.saved_seq[game["id"]] = s["seq"]
        if new_round_result:
            self._schedule_next(game["id"])
        await self._apply_results(game)
        self._schedule_turn_timeout(game)

    def _unended(self, game, *, check_seq):
        """Matches the stored game only while nothing has ended it. check_seq: and only if no other change
        was stored since this process last saved or loaded it."""
        query = {"id": game["id"], "status": "active", "settlement": {"$exists": False}}
        if check_seq and game["id"] in self.saved_seq:
            query["state.seq"] = self.saved_seq[game["id"]]
        return self._scope(query)

    async def _apply_results(self, game):
        """Apply stored round wins and medals. Never raises: both are repeated safely later (after the next
        change, after a restart, or at the latest when the match is settled)."""
        try:
            for effect in game.get("round_effects") or []:
                if not effect.get("done"):
                    await self.settlements.apply_round_effect(game["id"], effect)
                    effect["done"] = True  # stored with the next change; the players' receipts are the proof
        except Exception as exc:
            log.warning("round stats of match %s will be retried (%s)", game["id"], type(exc).__name__)
        try:
            if self.medals is not None and await self.medals.award_all(game):
                await self._save_medal_rounds(game)
        except Exception as exc:
            log.warning("medals of match %s will be retried (%s)", game["id"], type(exc).__name__)

    async def _persist_completed_game(self, game):
        """Store the final result with its settlement plan, take the match out of play, then settle it."""
        if not game.get("settlement"):
            finished_at = game.get("finished_at") or now_iso()
            game.update(status="finished", finished_at=finished_at, updated_at=finished_at)
            summary = game["result_summary"] = match_result_summary(game)
            outcome = "winner" if game["state"].get("winner_team") in (0, 1) else "draw_refund"
            await self._commit_end(game, outcome, {
                "state": game["state"], "status": "finished", "updated_at": finished_at, "finished_at": finished_at,
                "result_summary": summary, "medal_rounds": game.get("medal_rounds") or [],
                "round_effects": game.get("round_effects") or [],
            })
            # Every caller holds the per-match lock here; the hook (voice) takes its own locks, so it must
            # not be awaited here: see _run_game_end_hook.
            self._run_game_end_hook(game["id"], game["room_code"])
        self._retire(game)
        settled = await self.settlements.settle(game["id"])
        if settled is not None:  # the final view shows the actual medal changes
            game["medal_rounds"] = settled.get("medal_rounds") or []
            game["settlement"] = settled["settlement"]

    async def _commit_end(self, game, outcome, fields, *, exited_by=None):
        """Store the one final result of a match together with its settlement plan, in one update."""
        plan = build_settlement(game, outcome, self.clock(), exited_by=exited_by)
        timing = {"turn_id": None, "turn_deadline": None, "turn_phase": None, "turn_grace_deadline": None,
                  "deal_deadline": None}
        changes = {**fields, **timing, "settlement": plan}
        error, stored = None, False
        try:
            query = self._unended(game, check_seq=True)
            if outcome != "admin_void":
                query["pause"] = None  # only an administrator ends a paused match (a stale copy never does)
            result = await self._games.update_one(query, {"$set": changes})
            stored = bool(result.matched_count)
        except Exception as exc:
            error = exc  # unknown: it may have been stored
        if not stored:
            saved = await self._games.find_one(self._scope({"id": game["id"]}), {"_id": 0, "settlement.plan_id": 1})
            if ((saved or {}).get("settlement") or {}).get("plan_id") != plan["plan_id"]:
                raise error or SaveConflict("the match already has another result")
        game.update(changes)

    def _run_game_end_hook(self, gid, room_code):
        """Run on_game_end in the background, once the per-match lock is free.

        Awaiting it under the per-match lock deadlocked production (2026-11-28): closing voice waits for
        the voice room lock, while a voice update holding that lock was waiting for this match's lock."""
        if not self.on_game_end:
            return
        hook = self.on_game_end

        async def run():
            async with self.locks[gid]:
                pass  # the finishing caller releases the lock first; the hook never runs inside it
            await hook(gid, room_code)

        task = asyncio.create_task(run())
        self._background_tasks.add(task)
        task.add_done_callback(self._background_task_done)

    def _background_task_done(self, task):
        self._background_tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            log.error("match-end hook failed", exc_info=task.exception())

    async def drain_background_tasks(self):
        """Wait for pending match-end hooks (used by tests)."""
        while self._background_tasks:
            await asyncio.gather(*list(self._background_tasks), return_exceptions=True)
            await asyncio.sleep(0)  # gather() does not yield for finished tasks: let them be removed

    async def _save_medal_rounds(self, game):
        await self.db.games.update_one(self._scope({"id": game["id"]}), {"$set": {"medal_rounds": game.get("medal_rounds") or []}})

    def _schedule_next(self, gid):
        if match_pause.frozen(self.games.get(gid)):
            return
        old = self.timers.get(gid)
        if old and not old.done():
            return
        self.timers[gid] = asyncio.create_task(self._next_round_later(gid))

    async def _next_round_later(self, gid):
        game = self.games.get(gid)
        if not game:
            return
        token = game.get("next_round_at")
        deadline = deadline_timestamp(token)
        delay = NEXT_ROUND_DELAY if deadline is None else max(0.0, deadline - self.clock())
        await asyncio.sleep(delay)
        game = self.games.get(gid)
        if not game:
            return
        async with self._locked(gid):
            if game.get("status") != "active":
                return
            state = game["state"]
            # Only the timer for this exact result may start the next round (no duplicate rounds), and never
            # while the match is paused (its next_round_at is then cleared, so the token differs as well).
            if state["phase"] != "round_over" or game.get("next_round_at") != token or match_pause.frozen(game):
                return
            if self._rules(game).next_round(state):
                self._begin_dealing(game)
            await self._after_change(game, len(state["rounds"]))
        await self.broadcast(game)
        self.kick_bots(gid)

    async def _log_quietly(self, gid, kind, seat, data):
        """For events after something was stored: a failed log entry must not make it look failed."""
        try:
            await self._log(gid, kind, seat, data)
        except Exception as exc:
            log.warning("event %s of match %s was not logged (%s)", kind, gid, type(exc).__name__)

    async def _log(self, gid, kind, seat, data):
        await self.db.game_events.insert_one({"env": self.env, "game_id": gid, "type": kind, "seat": seat, "data": data, "ts": now_iso()})

    def active_game_for(self, uid):
        for g in self.games.values():
            if any(p["user_id"] == uid for p in g["players"]):
                return g
        return None

    async def unsupported_game_for(self, uid):
        """The id of an unfinished match of a game this release cannot run that ``uid`` plays in, or None.
        Such a match is never loaded (see load_active), so active_game_for cannot see it, yet its players
        are still busy: they must not join another match or queue until it is finished elsewhere."""
        doc = await self._games.find_one(self._scope({
            "status": "active", "players.user_id": uid, "game_type": {"$nin": [None, *implemented_types()]},
        }), {"_id": 0, "id": 1})
        return doc["id"] if doc else None

    async def is_busy(self, uid):
        """In an unfinished match of any game, loaded here or not."""
        return bool(self.active_game_for(uid) or await self.unsupported_game_for(uid))
