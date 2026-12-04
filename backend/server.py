import asyncio
import logging
import math
import os
import random
import re
import secrets
import time
import uuid
from collections import defaultdict
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import List, Literal, Optional

import requests
from dotenv import load_dotenv
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse
from motor.motor_asyncio import AsyncIOMotorClient
from pydantic import BaseModel, Field
from pymongo import ASCENDING, DESCENDING, IndexModel, ReturnDocument
from pymongo.errors import DuplicateKeyError, PyMongoError
from starlette.concurrency import run_in_threadpool
from starlette.middleware.cors import CORSMiddleware

ROOT_DIR = Path(__file__).parent
load_dotenv(ROOT_DIR / '.env')

try:
    from backend.clerk_auth import (clerk_router, fetch_clerk_session, require_user, revoke_clerk_session,
                                    verify_session_token)
    from backend.session_guard import (SESSION_REPLACED_CODE, SESSION_REPLACED_MESSAGE, SessionGuard,
                                       SessionInvalid, SessionReplaced, SessionUnavailable)
    from backend.game_service import (Hub, GameService, EMOJIS, now_iso, DEFAULT_TURN_DURATION,
                                      PUBLIC_TURN_DURATION, TurnDuration, SpectatorHub, MatchNotLive,
                              SeatedAdministrator, require_supervisable, MatchPaused)
    from backend.spectator import spectator_invite_hash, public_game_card, SpectatorAccessError
    from backend.progression import achievement_cards, bidding_view, ensure_streak_history, public_progression
    from backend.lobby_chat import (
        LobbyChatAccessError,
        LobbyChatRateLimiter,
        existing_room_chat_filter,
        load_private_lobby_history,
        send_private_lobby_message,
    )
    from backend.bots import BOT_NAMES
    from backend.admin_ops import (ROLES, ROLE_RANK, ASSIGNABLE_STAFF_ROLES, LEGACY_ROLE_FOR_STAFF, STAFF_ROLE_LABELS,
                                   has_admin_permission, admin_lobby_projection, is_bootstrap_admin,
                                   resolve_staff_role, role_change_denial, staff_permissions,
                                   staff_role_change_denial)
    from backend import staff_roles
    from backend.durable import durable
    from backend.env_scope import scoped_query
    from backend.settlement import RECOVERY_INTERVAL
    from backend.request_ip import client_ip, trusted_proxy_header
    from backend.voice import VoiceService
    from backend.wallet import STAKE_TIERS, InsufficientCoins, Wallet, WalletError, tier_view
    from backend.medals import MEDALS_PER_TEN, MEDALS_PER_TRICK, VICTORY_MEDALS, Medals, private_view
    from backend import leagues
    from backend.game_types import (BIDDING, DEFAULT_GAME_TYPE, GAMES, can_start, definition, dev_competitive,
                                    dev_private_rooms, game_type_of, is_playable, matchmaking_open, of_game,
                                    of_implemented_games)
except ModuleNotFoundError:
    from bots import BOT_NAMES
    from game_types import (BIDDING, DEFAULT_GAME_TYPE, GAMES, can_start, definition, dev_competitive, dev_private_rooms,
                            game_type_of, is_playable, matchmaking_open, of_game, of_implemented_games)
    from clerk_auth import (clerk_router, fetch_clerk_session, require_user, revoke_clerk_session,
                            verify_session_token)
    from session_guard import (SESSION_REPLACED_CODE, SESSION_REPLACED_MESSAGE, SessionGuard,
                               SessionInvalid, SessionReplaced, SessionUnavailable)
    from game_service import (Hub, GameService, EMOJIS, now_iso, DEFAULT_TURN_DURATION,
                              PUBLIC_TURN_DURATION, TurnDuration, SpectatorHub, MatchNotLive,
                              SeatedAdministrator, require_supervisable, MatchPaused)
    from spectator import spectator_invite_hash, public_game_card, SpectatorAccessError
    from progression import achievement_cards, bidding_view, ensure_streak_history, public_progression
    from admin_ops import (ROLES, ROLE_RANK, ASSIGNABLE_STAFF_ROLES, LEGACY_ROLE_FOR_STAFF, STAFF_ROLE_LABELS,
                           has_admin_permission, admin_lobby_projection, is_bootstrap_admin,
                           resolve_staff_role, role_change_denial, staff_permissions,
                           staff_role_change_denial)
    import staff_roles
    from durable import durable
    from env_scope import scoped_query
    from settlement import RECOVERY_INTERVAL
    from request_ip import client_ip, trusted_proxy_header
    from voice import VoiceService
    from wallet import STAKE_TIERS, InsufficientCoins, Wallet, WalletError, tier_view
    from medals import MEDALS_PER_TEN, MEDALS_PER_TRICK, VICTORY_MEDALS, Medals, private_view
    import leagues
    from lobby_chat import (
        LobbyChatAccessError,
        LobbyChatRateLimiter,
        existing_room_chat_filter,
        load_private_lobby_history,
        send_private_lobby_message,
    )

import audit_chain  # noqa: E402 - the same module instance game_service.py uses
import maintenance  # noqa: E402
import match_pause  # noqa: E402
import server_heartbeat  # noqa: E402
import admin_supervision  # noqa: E402
from engine import GameError  # noqa: E402 - the same module instance game_service.py uses
import perf_metrics  # noqa: E402
import ws_outbox  # noqa: E402 - the same registry game_service.py and voice.py use
from perf_metrics import METRICS  # noqa: E402
from ws_connection import MESSAGE_TOO_LARGE_CLOSE, Connection, receive_limited  # noqa: E402

# Database command durations by command name (perf_metrics.py); no filter or document is recorded.
client = AsyncIOMotorClient(os.environ['MONGO_URL'], event_listeners=[perf_metrics.DatabaseTimings()])
db = client[os.environ['DB_NAME']]
ENV = "live" if os.environ.get("CLERK_PUBLISHABLE_KEY", "").startswith("pk_live_") else "preview"
IN_ENV = {"env": ENV}
PROCESS_STARTED_AT = time.monotonic()
INDEX_INITIALIZATION_STATE = {
    "status": "pending",
    "started_at": None,
    "completed_at": None,
    "attempted": 0,
    "failures": [],
}
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(name)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

INDEXES: dict[str, list[IndexModel]] = {
    # Keep uniqueness inside each Clerk environment. Existing installations keep
    # their old global indexes until an operator explicitly migrates them.
    "users": [IndexModel([("env", ASCENDING), ("user_id", ASCENDING)], name="env_user_id_unique", unique=True),
              IndexModel([("env", ASCENDING), ("username_lower", ASCENDING)], name="env_username_lower_unique", unique=True,
                         partialFilterExpression={"username_lower": {"$type": "string"}}),
              IndexModel([("env", ASCENDING), ("created_at", DESCENDING)], name="env_created_at_desc"),
              IndexModel([("env", ASCENDING), ("stats.wins", DESCENDING), ("stats.games_played", ASCENDING)],
                         name="env_leaderboard"),
              IndexModel([("env", ASCENDING), ("account_status", ASCENDING), ("created_at", DESCENDING)],
                         name="env_account_status_created"),
              IndexModel([("env", ASCENDING), ("last_seen", DESCENDING)], name="env_last_seen_desc"),
              IndexModel([("env", ASCENDING), ("stats.games_played", DESCENDING)], name="env_games_played_desc"),
              IndexModel([("env", ASCENDING), ("stats.wins", DESCENDING)], name="env_wins_desc"),
              # Medal leaderboard (lifetime medals, see medals.py).
              IndexModel([("env", ASCENDING), ("medals", DESCENDING), ("stats.wins", DESCENDING)], name="env_medals_desc"),
              # Coin-history entries not copied yet (see wallet.py).
              IndexModel([("env", ASCENDING), ("wallet_outbox.key", ASCENDING)], name="env_wallet_outbox",
                         partialFilterExpression={"wallet_outbox.key": {"$exists": True}})],
    "friends": [IndexModel([("env", ASCENDING), ("user_id", ASCENDING), ("friend_id", ASCENDING)], name="env_pair_unique", unique=True)],
    "friend_requests": [IndexModel([("env", ASCENDING), ("to_id", ASCENDING), ("status", ASCENDING)], name="env_to_status"),
                        IndexModel([("env", ASCENDING), ("from_id", ASCENDING), ("status", ASCENDING)], name="env_from_status"),
                        IndexModel([("env", ASCENDING), ("id", ASCENDING)], name="env_id_unique", unique=True)],
    "rooms": [IndexModel([("env", ASCENDING), ("code", ASCENDING)], name="env_code_unique", unique=True),
              IndexModel([("env", ASCENDING), ("seats", ASCENDING)], name="env_seats"),
              IndexModel([("env", ASCENDING), ("created_at", DESCENDING)], name="env_created_at_desc"),
              IndexModel([("env", ASCENDING), ("status", ASCENDING), ("is_public", ASCENDING), ("created_at", DESCENDING)], name="env_status_visibility_created"),
              IndexModel([("env", ASCENDING), ("status", ASCENDING), ("created_at", DESCENDING)], name="env_status_created")],
    "games": [IndexModel([("env", ASCENDING), ("id", ASCENDING)], name="env_id_unique", unique=True),
              IndexModel([("env", ASCENDING), ("status", ASCENDING)], name="env_status"),
              IndexModel([("env", ASCENDING), ("created_at", DESCENDING)], name="env_created_at_desc"),
              IndexModel([("env", ASCENDING), ("room_code", ASCENDING)], name="env_room_code"),
              IndexModel([("env", ASCENDING), ("is_public", ASCENDING), ("status", ASCENDING), ("updated_at", DESCENDING)], name="env_public_active_updated"),
              IndexModel([("env", ASCENDING), ("status", ASCENDING), ("updated_at", DESCENDING)], name="env_status_updated"),
              # Settlements to retry (see settlement.py).
              IndexModel([("env", ASCENDING), ("settlement.status", ASCENDING), ("settlement.next_attempt_at", ASCENDING)],
                         name="env_settlement_due"),
              # Administrative cancellations, newest first (Admin > Live matches > Cancellations).
              IndexModel([("env", ASCENDING), ("cancel_kind", ASCENDING), ("cancelled_at", DESCENDING)],
                         name="env_cancel_kind_cancelled", partialFilterExpression={"cancel_kind": {"$exists": True}})],
    "admin_audit_logs": [IndexModel([("env", ASCENDING), ("timestamp", DESCENDING)], name="env_timestamp_desc"),
                         # One record per chain position (audit_chain.py); v1.1.0 records have no seq.
                         IndexModel([("env", ASCENDING), ("seq", DESCENDING)], name="env_seq_unique", unique=True,
                                    partialFilterExpression={"seq": {"$exists": True}}),
                         IndexModel([("env", ASCENDING), ("admin_id", ASCENDING), ("timestamp", DESCENDING)], name="env_admin_timestamp")],
    "spectator_sessions": [IndexModel([("env", ASCENDING), ("game_id", ASCENDING), ("user_id", ASCENDING)], name="env_game_user_unique", unique=True),
                           # MongoDB TTL indexes must be single-field. Expiry applies to each session independently.
                           IndexModel([("expires_at", ASCENDING)], name="expires_ttl", expireAfterSeconds=0)],
    "game_events": [IndexModel([("env", ASCENDING), ("game_id", ASCENDING), ("ts", ASCENDING)], name="env_game_ts")],
    "matches": [IndexModel([("env", ASCENDING), ("player_ids", ASCENDING), ("finished_at", DESCENDING)], name="env_player_finished"),
                IndexModel([("env", ASCENDING), ("finished_at", DESCENDING)], name="env_finished_at_desc"),
                IndexModel([("env", ASCENDING), ("game_id", ASCENDING)], name="env_game_id_unique", unique=True)],
    # Informational history rows of administratively cancelled matches (settlement.py, "cancellation" step).
    # Phase 2B: an administrator's pause request, stored before the match is paused (see apply_pause_requests).
    "match_pause_requests": [IndexModel([("env", ASCENDING), ("id", ASCENDING)], name="env_id_unique", unique=True),
                             IndexModel([("env", ASCENDING), ("status", ASCENDING), ("game_id", ASCENDING)],
                                        name="env_status_game")],
    "cancelled_matches": [IndexModel([("env", ASCENDING), ("game_id", ASCENDING)], name="env_game_id_unique", unique=True),
                          IndexModel([("env", ASCENDING), ("player_ids", ASCENDING), ("cancelled_at", DESCENDING)],
                                     name="env_player_cancelled")],
    "chat_messages": [
        IndexModel([("env", ASCENDING), ("room_code", ASCENDING), ("ts", DESCENDING)], name="env_room_ts"),
        IndexModel(
            [("env", ASCENDING), ("room_code", ASCENDING), ("channel", ASCENDING), ("ts", DESCENDING)],
            name="env_room_channel_ts",
        ),
    ],
    "invitations": [IndexModel([("env", ASCENDING), ("to_id", ASCENDING), ("status", ASCENDING), ("created_at", DESCENDING)], name="env_to_status_created"),
                    IndexModel([("env", ASCENDING), ("to_id", ASCENDING), ("room_code", ASCENDING)], name="env_to_room"),
                    IndexModel([("env", ASCENDING), ("id", ASCENDING)], name="env_id_unique", unique=True)],
    "admin_player_notes": [IndexModel([("env", ASCENDING), ("id", ASCENDING)], name="env_id_unique", unique=True),
                           IndexModel([("env", ASCENDING), ("target_user_id", ASCENDING), ("created_at", DESCENDING)],
                                      name="env_player_notes_created")],
    # One active Clerk session per account (see session_guard.py).
    "user_sessions": [IndexModel([("env", ASCENDING), ("user_id", ASCENDING)], name="env_user_id_unique", unique=True)],
    # Coin history (see wallet.py): one entry per applied change, newest first per player.
    "coin_ledger": [IndexModel([("env", ASCENDING), ("user_id", ASCENDING), ("key", ASCENDING)], name="env_user_key_unique", unique=True),
                    IndexModel([("env", ASCENDING), ("user_id", ASCENDING), ("ts", DESCENDING)], name="env_user_ts_desc")],
    # Medal history (see medals.py): one entry per player per awarded round, newest first per player.
    "medal_awards": [IndexModel([("env", ASCENDING), ("user_id", ASCENDING), ("key", ASCENDING)], name="env_user_key_unique", unique=True),
                     IndexModel([("env", ASCENDING), ("user_id", ASCENDING), ("ts", DESCENDING)], name="env_user_ts_desc")],
    # League / level transitions and medal changes to present (see medals.py), one per id per player.
    "progression_events": [IndexModel([("env", ASCENDING), ("user_id", ASCENDING), ("id", ASCENDING)], name="env_user_event_unique", unique=True),
                           IndexModel([("env", ASCENDING), ("user_id", ASCENDING), ("acknowledged_at", ASCENDING), ("created_at", ASCENDING)],
                                      name="env_user_pending"),
                           IndexModel([("env", ASCENDING), ("user_id", ASCENDING), ("kind", ASCENDING), ("created_at", DESCENDING)],
                                      name="env_user_kind_recent")],
}


# Settlement relies on these being unique: without one, a result, coin-history entry or medal could be
# stored twice. Nothing is settled, and no stake match starts, until they are confirmed to exist.
SETTLEMENT_UNIQUE_INDEXES = {
    "users": ("env", "user_id"), "games": ("env", "id"), "matches": ("env", "game_id"),
    "coin_ledger": ("env", "user_id", "key"), "medal_awards": ("env", "user_id", "key"),
    "progression_events": ("env", "user_id", "id"),
    "cancelled_matches": ("env", "game_id"),
}


async def confirm_settlement_indexes() -> bool:
    missing = []
    for collection, fields in SETTLEMENT_UNIQUE_INDEXES.items():
        try:
            indexes = await _load_index_metadata(collection)
        except Exception as exc:
            logger.warning("settlement index check failed for %s (%s)", collection, type(exc).__name__)
            missing.append(collection)
            continue
        if not any(index.get("unique") and not index.get("partialFilterExpression") and not index.get("sparse")
                   and tuple(index.get("key", {})) == fields for index in indexes):
            missing.append(collection)
    if missing:
        logger.error("settlement is paused: required unique indexes are not confirmed (%s)", ", ".join(missing))
    games.settlements.ready = not missing
    return games.settlements.ready


async def ensure_indexes() -> None:
    INDEX_INITIALIZATION_STATE.update({
        "status": "running",
        "started_at": now_iso(),
        "completed_at": None,
        "attempted": 0,
        "failures": [],
    })
    for collection, models in INDEXES.items():
        for model in models:
            INDEX_INITIALIZATION_STATE["attempted"] += 1
            try:
                await db[collection].create_indexes([model])
            except Exception as exc:
                logger.error("ensure_indexes(%s.%s) failed (%s)", collection, model.document["name"], type(exc).__name__)
                INDEX_INITIALIZATION_STATE["failures"].append({
                    "collection": collection,
                    "index": model.document["name"],
                    "error_type": type(exc).__name__,
                })
    INDEX_INITIALIZATION_STATE["status"] = "critical" if INDEX_INITIALIZATION_STATE["failures"] else "healthy"
    INDEX_INITIALIZATION_STATE["completed_at"] = now_iso()


def _index_document(model):
    document = model.document
    return {
        "name": document.get("name"),
        "key_pattern": [[key, direction] for key, direction in document["key"].items()],
        "unique": bool(document.get("unique", False)),
        "partial_filter_expression": document.get("partialFilterExpression"),
        "expire_after_seconds": document.get("expireAfterSeconds"),
    }


def _safe_database_name(value):
    # Only return a conventional database identifier. Never echo arbitrary DB_NAME
    # configuration, which could contain a URI or another accidentally secret value.
    if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,63}", value):
        return value
    return None


def _safe_index_name(value):
    return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,120}", value) else None


def _canonical_filter(value):
    if isinstance(value, dict):
        return tuple((key, _canonical_filter(item)) for key, item in sorted(value.items()))
    if isinstance(value, (list, tuple)):
        return tuple(_canonical_filter(item) for item in value)
    return value


def _actual_index_document(document):
    key = document.get("key", {})
    return {
        "name": _safe_index_name(document.get("name")),
        "key_pattern": [[field, direction] for field, direction in key.items()],
        "unique": bool(document.get("unique", False)),
        "partial_filter_expression": document.get("partialFilterExpression"),
        "expire_after_seconds": document.get("expireAfterSeconds"),
    }


def _index_comparison(declared, actual_indexes, metadata_available=True):
    if not metadata_available:
        return {"status": "unknown", "verified": False, "actual": None, "issues": ["metadata_unavailable"]}

    expected_name = declared["name"]
    named = next((item for item in actual_indexes if item.get("name") == expected_name), None)
    expected_key = declared["key_pattern"]
    candidates = [item for item in actual_indexes if item["key_pattern"] == expected_key]
    actual = named or (candidates[0] if candidates else None)
    if actual is None:
        return {"status": "critical", "verified": False, "actual": None, "issues": ["missing"]}

    mismatches = []
    if actual["key_pattern"] != expected_key:
        mismatches.append("key_pattern_mismatch")
    if actual["unique"] != declared["unique"]:
        mismatches.append("unique_mismatch")
    if _canonical_filter(actual["partial_filter_expression"]) != _canonical_filter(declared["partial_filter_expression"]):
        mismatches.append("partial_filter_mismatch")
    if actual["expire_after_seconds"] != declared["expire_after_seconds"]:
        mismatches.append("ttl_mismatch")
    if mismatches:
        return {"status": "critical", "verified": False, "actual": actual, "issues": mismatches}

    if actual["name"] != expected_name:
        return {"status": "warning", "verified": True, "actual": actual, "issues": ["equivalent_definition_different_name"]}
    return {"status": "healthy", "verified": True, "actual": actual, "issues": []}


async def _load_index_metadata(collection):
    cursor = db[collection].list_indexes()
    return await asyncio.wait_for(cursor.to_list(length=None), timeout=3)


async def _verify_declared_indexes(database_available):
    if not database_available:
        unavailable = {collection: None for collection in INDEXES}
    else:
        collections = list(INDEXES)
        results = await asyncio.gather(*(_load_index_metadata(name) for name in collections), return_exceptions=True)
        unavailable = {}
        for collection, result in zip(collections, results):
            if isinstance(result, BaseException):
                logger.warning("System health index metadata unavailable for %s (%s)", collection, type(result).__name__)
                unavailable[collection] = None
            else:
                unavailable[collection] = [_actual_index_document(index) for index in result]

    items = []
    for collection, models in INDEXES.items():
        actual_indexes = unavailable[collection]
        for model in models:
            declared = _index_document(model)
            comparison = _index_comparison(declared, actual_indexes or [], actual_indexes is not None)
            items.append({"collection": collection, "declared": declared, "verification": comparison})

    counts = {
        "declared_count": len(items),
        "verified_count": sum(item["verification"]["verified"] for item in items),
        "missing_count": sum("missing" in item["verification"]["issues"] for item in items),
        "incompatible_count": sum(item["verification"]["status"] == "critical" and "missing" not in item["verification"]["issues"] for item in items),
        "unknown_count": sum(item["verification"]["status"] == "unknown" for item in items),
    }
    if counts["missing_count"] or counts["incompatible_count"]:
        status = "critical"
    elif counts["unknown_count"]:
        status = "unknown"
    elif any(item["verification"]["status"] == "warning" for item in items):
        status = "warning"
    else:
        status = "healthy"
    return {"status": status, **counts, "items": items}


def api_docs_enabled(env=None, flag=None) -> bool:
    """Interactive API docs (/docs, /redoc, /openapi.json): on for preview, off for live unless API_DOCS=true."""
    env = ENV if env is None else env
    flag = os.environ.get("API_DOCS", "") if flag is None else flag
    if str(flag).strip().lower() in ("1", "true", "yes"):
        return True
    if str(flag).strip().lower() in ("0", "false", "no"):
        return False
    return env != "live"


def cors_settings(raw=None):
    """Allowed browser origins from CORS_ORIGINS (comma-separated). Unset means no cross-origin access,
    which is right when the site and /api share one domain; "*" never comes with credentials."""
    raw = os.environ.get("CORS_ORIGINS", "") if raw is None else raw
    origins = [o.strip().rstrip("/") for o in str(raw).split(",") if o.strip()]
    return {"allow_origins": origins, "allow_credentials": "*" not in origins}


_DOCS = api_docs_enabled()
app = FastAPI(title="Dehla Pakad", docs_url="/docs" if _DOCS else None, redoc_url="/redoc" if _DOCS else None,
              openapi_url="/openapi.json" if _DOCS else None)
api_router = APIRouter(prefix="/api")
hub = Hub()
try:
    SPECTATOR_LIMIT = max(1, int(os.environ.get("SPECTATOR_LIMIT", "100")))
except ValueError:
    SPECTATOR_LIMIT = 100
try:
    ADMIN_SPECTATOR_LIMIT = max(1, int(os.environ.get("ADMIN_SPECTATOR_LIMIT", "5")))
except ValueError:
    ADMIN_SPECTATOR_LIMIT = 5
# Administrators watching have their own limit and never use or block an ordinary spectator place.
spectator_hub = SpectatorHub(max_per_game=SPECTATOR_LIMIT, max_admins_per_game=ADMIN_SPECTATOR_LIMIT)
games = GameService(db, hub, spectator_hub=spectator_hub, env=ENV)
wallet = Wallet(db, hub, env=ENV)
games.wallet = wallet
medals = Medals(db, hub, env=ENV)
games.medals = medals
lobby_chat_limiter = LobbyChatRateLimiter()


async def _voice_load_user(user_id):
    """Return only the profile fields needed for presence after rechecking account access."""
    user = await db.users.find_one({"user_id": user_id, **IN_ENV}, {
        "_id": 0, "user_id": 1, "username": 1, "display_name": 1, "avatar_color": 1, "avatar_icon": 1,
        "role": 1, "staff_role": 1, "account_status": 1, "account_restriction": 1,
    })
    if not user or not user.get("username"):
        return None
    if await _active_account_restriction(user_id, _stored_account_restriction(user)):
        return None
    return user


voice_service = VoiceService(
    db, games, env=ENV, load_user=_voice_load_user,
    has_spectate_permission=lambda user: member_can(user or {}, "admin:spectate"),
    has_voice_permission=lambda user: member_can(user or {}, "admin:voice"),
)
games.on_game_end = voice_service.close_game
games.new_match_hold = lambda: _maintenance_hold_for_new_match()  # Phase 2B: see run_pause_pass


async def _privileged_grant_ended(kind, uid, grant):
    """An admin voice grant ended (hidden, left, revoked, match over): that administrator leaves voice."""
    if kind == "voice":
        await voice_service.revoke_admin_member(uid, grant["game_id"])


games.on_privileged_end = _privileged_grant_ended

# ---------------- one active session per account ----------------
WS_SESSION_REPLACED_CLOSE = 4409
# Authenticated sockets -> (user id, Clerk session id); lets a newer login close the older session's sockets.
socket_sessions: dict[WebSocket, tuple[str, str]] = {}


def session_replaced_message():
    return {"type": SESSION_REPLACED_CODE, "message": SESSION_REPLACED_MESSAGE}


CLOSE_FLUSH_SECONDS = 2.0  # how long a closing connection may take to receive what is already queued


async def _close_replaced_socket(ws):
    """Tell the old session it was replaced (after anything already queued for it), then close it. Bounded:
    a stalled old connection never delays the new login."""
    box = ws_outbox.outbox_for(ws)
    box.enqueue(session_replaced_message())
    METRICS.incr("ws.closed.session_replaced")
    with suppress(Exception):
        await box.aclose(WS_SESSION_REPLACED_CLOSE, flush_timeout=CLOSE_FLUSH_SECONDS)


async def close_replaced_sessions(uid, old_sid, new_sid):
    """Close only this account's sockets that belong to a session other than the new one."""
    stale = [ws for ws, (owner, sid) in list(socket_sessions.items()) if owner == uid and sid != new_sid]
    # All at once, each bounded: one stalled old connection never delays closing the others.
    await asyncio.gather(*(_close_replaced_socket(ws) for ws in stale), return_exceptions=True)


session_guard = SessionGuard(
    db, ENV,
    fetch_session=lambda sid: run_in_threadpool(fetch_clerk_session, sid),
    revoke_session=lambda sid: run_in_threadpool(revoke_clerk_session, sid),
    on_replaced=close_replaced_sessions,
)


def session_replaced_http_error():
    return HTTPException(status_code=401, detail={"code": SESSION_REPLACED_CODE, "message": SESSION_REPLACED_MESSAGE})


async def enforce_active_session(uid, sid):
    try:
        await session_guard.check(uid, sid)
    except SessionReplaced:
        raise session_replaced_http_error() from None
    except SessionInvalid:
        raise HTTPException(status_code=401, detail="Invalid or expired session") from None
    except SessionUnavailable:
        raise HTTPException(status_code=503, detail="Could not verify your session. Try again shortly.") from None


async def require_active_session(user: dict = Depends(require_user)) -> dict:
    """require_user plus the one-active-session-per-account policy."""
    await enforce_active_session(user["user_id"], user.get("session_id"))
    return user

# ---------------- rate limiting ----------------
_hits: dict[str, list[float]] = defaultdict(list)
_profile_update_hits: dict[str, list[float]] = defaultdict(list)
_admin_lobby_audit_at: dict[str, float] = {}
_admin_request_hits: dict[tuple[str, str], list[float]] = defaultdict(list)
# Allows the health route to remain readable briefly during a Mongo outage, based
# only on an admin role verified from Mongo during a recent authenticated request.
_health_admin_role_cache: dict[str, float] = {}
HEALTH_ADMIN_ROLE_CACHE_TTL = 15


@app.middleware("http")
async def rate_limit(request: Request, call_next):
    if request.url.path.startswith("/api/") and not request.url.path.startswith("/api/__clerk"):
        ip = client_ip(request)
        t = time.monotonic()
        recent = [x for x in _hits[ip] if t - x < 60]
        recent.append(t)
        _hits[ip] = recent
        if len(recent) > 300:
            return JSONResponse({"detail": "Too many requests, slow down"}, status_code=429)
    return await call_next(request)


def _is_admin_api_path(path: str) -> bool:
    return (path == "/api/admin" or path.startswith("/api/admin/") or path == "/api/users"
            or re.fullmatch(r"/api/users/[^/]+/role", path) is not None)


async def audit_admin_denial(request: Request, actor_id=None, *, target_type="admin_api", target_id=None,
                            reason="Access denied", action="authorization_denied"):
    # Keep this record path-only: never capture headers, query strings, request
    # bodies, Clerk tokens, or submitted game/card data.
    request.state.admin_access_audited = True
    try:
        await games.audit_admin(actor_id, action, target_type=target_type,
                                target_id=target_id or request.url.path, success=False, reason=reason)
    except Exception:
        logger.warning("failed to record denied admin request")


def allow_admin_request(actor_id: str, bucket="read", *, limit=120, window=60.0, now=None):
    current = time.monotonic() if now is None else now
    key = (actor_id, bucket)
    recent = [hit for hit in _admin_request_hits[key] if current - hit < window]
    if len(recent) >= limit:
        _admin_request_hits[key] = recent
        return False
    recent.append(current)
    _admin_request_hits[key] = recent
    return True


@asynccontextmanager
async def admin_role_update_lock(lock_name="staff-role-mutations", busy_message="Role management is busy; retry shortly"):
    """Serialize administrative mutations with a recoverable environment-scoped Mongo lease."""
    owner = str(uuid.uuid4())
    collection = db.admin_role_locks
    lease_seconds = 120
    acquired = False
    for _ in range(100):
        now = datetime.now(timezone.utc)
        try:
            lock = await collection.find_one_and_update(
                {"_id": f"{ENV}:{lock_name}", "lease_until": {"$lte": now}},
                {"$set": {"env": ENV, "owner": owner, "lease_until": now + timedelta(seconds=lease_seconds)}},
                upsert=True, return_document=ReturnDocument.AFTER,
            )
            acquired = bool(lock and lock.get("owner") == owner)
        except DuplicateKeyError:
            # A different worker owns the unexpired singleton lock document.
            acquired = False
        if acquired:
            break
        await asyncio.sleep(0.05)
    if not acquired:
        raise HTTPException(status_code=503, detail=busy_message)
    try:
        yield
    finally:
        try:
            await collection.update_one(
                {"_id": f"{ENV}:{lock_name}", "owner": owner},
                {"$set": {"lease_until": datetime.fromtimestamp(0, timezone.utc)}},
            )
        except Exception:
            logger.warning("failed to release administrative role lock; its lease will expire")


@app.middleware("http")
async def audit_denied_admin_access(request: Request, call_next):
    response = await call_next(request)
    player_action = re.fullmatch(r"/api/admin/players/([^/]+)/(suspend|ban|unban|notes)", request.url.path)
    if (player_action and 400 <= response.status_code < 500
            and not getattr(request.state, "admin_access_audited", False)):
        target_id, operation = player_action.groups()
        target_id = target_id if re.fullmatch(r"[A-Za-z0-9_-]{1,128}", target_id) else "invalid_target"
        action = "player_note_denied" if operation == "notes" else "player_moderation_denied"
        await audit_admin_denial(
            request, getattr(request.state, "authenticated_user_id", None), target_type="player",
            target_id=target_id, reason=f"Player-management request rejected (HTTP {response.status_code})",
            action=action,
        )
    elif (_is_admin_api_path(request.url.path) and response.status_code in (401, 403)
          and not getattr(request.state, "admin_access_audited", False)):
        await audit_admin_denial(
            request, getattr(request.state, "authenticated_user_id", None),
            reason="Authentication required" if response.status_code == 401 else "Access denied",
        )
    return response


@app.middleware("http")
async def attach_request_id(request: Request, call_next):
    # Server-generated only: a client-supplied ID could be used to forge links between audit records.
    request_id = uuid.uuid4().hex
    request.state.request_id = request_id
    token = audit_chain.request_id_var.set(request_id)
    try:
        response = await call_next(request)
    finally:
        audit_chain.request_id_var.reset(token)
    response.headers["X-Request-ID"] = request_id
    return response


# ---------------- recent authentication ----------------
# Sensitive administrative actions need a sign-in confirmed within the last RECENT_AUTH_MINUTES,
# read from the Clerk session token's fva claim ([first factor age, second factor age] in minutes,
# -1 = never). The 403 body is Clerk's reverification hint, which useReverification() in the
# frontend turns into Clerk's own "confirm it's you" dialog before it retries the request.
RECENT_AUTH_MINUTES = 10


class RecentAuthRequired(Exception):
    pass


def recent_auth_problem(claims) -> Optional[str]:
    fva = (claims or {}).get("fva")
    if (not isinstance(fva, (list, tuple)) or len(fva) != 2
            or not all(isinstance(age, int) and not isinstance(age, bool) for age in fva)):
        # Fail closed: without the claim the session's age cannot be proven.
        return "Session verification age is unavailable"
    first, second = fva
    if first < 0 or second < -1:
        # A session always has a verified first factor; -1 is the only "never" value.
        return "Session verification age is invalid"
    # Clerk's second_factor level: with a second factor (MFA) on the session it must be recent;
    # without one (-1) the first factor must be recent.
    age = first if second == -1 else second
    if age >= RECENT_AUTH_MINUTES:
        return "Recent verification required"
    return None


async def require_recent_auth(request: Request, actor_id: str, *, target_type="admin_api", target_id=None):
    problem = recent_auth_problem(getattr(request.state, "session_claims", None))
    if problem:
        await audit_admin_denial(request, actor_id, target_type=target_type, target_id=target_id,
                                 reason=problem, action="recent_auth_required")
        raise RecentAuthRequired(problem)


@app.exception_handler(RecentAuthRequired)
async def recent_auth_required_response(_request: Request, exc: RecentAuthRequired):
    return JSONResponse(status_code=403, content={
        "detail": "Confirm your identity to continue",
        "clerk_error": {"type": "forbidden", "reason": "reverification-error",
                        "metadata": {"reverification": {"level": "second_factor",
                                                        "afterMinutes": RECENT_AUTH_MINUTES}}},
    })


# ---------------- users & roles ----------------
ROLES = list(ROLES)
DEFAULT_ROLE = "member"
RETIRED_ROLES = {}
RANK = ROLE_RANK
AVATAR_COLORS = ["#38bdf8", "#f59e0b", "#10b981", "#f43f5e", "#a78bfa", "#eab308", "#14b8a6", "#fb7185"]
AVATAR_ICONS = ["spade", "heart", "diamond", "club", "crown", "star", "flame", "gem"]
EMPTY_STATS = {"games_played": 0, "wins": 0, "losses": 0, "draws": 0, "rounds_won": 0,
               "normal_wins": 0, "koth_wins": 0, "grand_slam_wins": 0}


def effective_role(role) -> str:
    role = RETIRED_ROLES.get(role, role)
    return role if role in ROLES else DEFAULT_ROLE


# Staff role mode, loaded from MongoDB and reconciled at startup (staff_roles.py). Until the owner
# in SUPER_ADMIN_USER_ID is confirmed, the platform keeps the v1.1.0 legacy roles.
STAFF_STATE = {"migrated": False, "owner_user_id": None, "mode": "legacy", "status": "pending",
               "message": "Owner check has not run yet"}


def staff_role_of(user) -> Optional[str]:
    return resolve_staff_role(user, migrated=STAFF_STATE["migrated"], owner_user_id=STAFF_STATE["owner_user_id"])


def permissions_of(user) -> frozenset:
    return staff_permissions(user, migrated=STAFF_STATE["migrated"], owner_user_id=STAFF_STATE["owner_user_id"])


def member_can(member, permission) -> bool:
    """Permission check for a member from current_member (or a stored user document)."""
    permissions = member.get("permissions")
    if permissions is None:
        permissions = permissions_of(member)
    return permission in permissions


def _clerk_identity(user_id: str):
    r = requests.get(f"https://api.clerk.com/v1/users/{user_id}", timeout=10,
                     headers={"Authorization": f"Bearer {os.environ['CLERK_SECRET_KEY']}", "User-Agent": "dehla-pakad"})
    r.raise_for_status()
    emails = r.json()["email_addresses"]
    verified = [e["email_address"].lower() for e in emails if (e.get("verification") or {}).get("status") == "verified"]
    email = verified[0] if verified else (emails[0]["email_address"].lower() if emails else "")
    return email, is_bootstrap_admin(verified, os.environ.get("ADMIN_EMAIL", ""))


def _as_utc_datetime(value):
    if isinstance(value, datetime):
        return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)
        except ValueError:
            return None
    return None


def _restriction_message(restriction):
    reason = str(restriction.get("reason") or "")[:500]
    if restriction.get("type") == "suspended":
        expires_at = restriction.get("expires_at")
        message = f"Your account is temporarily suspended until {expires_at}."
    else:
        message = "Your account is permanently banned."
    return f"{message} Reason: {reason}" if reason else message


def _stored_account_restriction(user):
    restriction = user.get("account_restriction")
    status = user.get("account_status")
    if status == "banned":
        if isinstance(restriction, dict) and restriction.get("type") == "banned":
            return restriction
        return {"type": "banned", "reason": "Account access is restricted", "expires_at": None}
    if status == "suspended":
        if isinstance(restriction, dict) and restriction.get("type") == "suspended":
            return restriction
        return {"type": status, "reason": "Account access is restricted", "expires_at": None}
    return restriction if isinstance(restriction, dict) else None


async def _active_account_restriction(user_id, restriction, *, retries=1):
    if not isinstance(restriction, dict):
        return None
    restriction_type = restriction.get("type")
    if restriction_type == "banned":
        return restriction
    if restriction_type != "suspended":
        # Unknown persisted restrictions fail closed rather than silently allowing access.
        return {"type": "banned", "reason": "Account access is restricted"}

    expires_at = _as_utc_datetime((restriction or {}).get("expires_at"))
    if expires_at is None or expires_at > datetime.now(timezone.utc):
        return restriction

    expired_at = now_iso()
    event = {
        "id": str(uuid.uuid4()), "env": ENV, "action": "suspension_expired",
        "actor_id": "system", "target_user_id": user_id,
        "reason": "Temporary suspension expired automatically", "timestamp": expired_at,
        "previous_status": "suspended", "new_status": "active",
        "expires_at": restriction.get("expires_at"),
    }
    result = await db.users.update_one(
        {"user_id": user_id, **IN_ENV, "account_restriction": restriction},
        {"$set": {"account_status": "active"}, "$unset": {"account_restriction": ""},
         "$push": {"moderation_history": event}},
    )
    if result.matched_count:
        try:
            await games.audit_admin(None, "player_suspension_expired", target_type="player", target_id=user_id,
                                    reason=event["reason"], previous_value={"status": "suspended"},
                                    new_value={"status": "active", "expires_at": event["expires_at"]})
        except Exception as exc:
            logger.warning("Automatic suspension expiry audit unavailable (%s)", type(exc).__name__)
        return None

    # A moderator may have changed the record while this request was expiring it.
    if retries:
        latest = await db.users.find_one({"user_id": user_id, **IN_ENV}, {"_id": 0, "account_restriction": 1})
        latest_restriction = latest.get("account_restriction") if latest else None
        if latest_restriction != restriction:
            return await _active_account_restriction(user_id, latest_restriction, retries=retries - 1)
    return restriction


async def current_member(request: Request, user: dict = Depends(require_active_session)) -> dict:
    uid = user["user_id"]
    request.state.authenticated_user_id = uid
    member = await db.users.find_one({"user_id": uid, **IN_ENV}, {"_id": 0})
    if member is None or not member.get("role"):
        email, is_admin = await run_in_threadpool(_clerk_identity, uid)
        # After the staff migration, administrators are appointed by the Super Admin only; the
        # mutable ADMIN_EMAIL allowlist no longer grants access.
        role = "admin" if is_admin and not STAFF_STATE["migrated"] else DEFAULT_ROLE
        await db.users.update_one({"user_id": uid, **IN_ENV, "role": {"$in": [None, ""]}},
                                   {"$set": {"role": role}})
        member = await db.users.find_one_and_update(
            {"user_id": uid, **IN_ENV},
            {"$setOnInsert": {"user_id": uid, "env": ENV, "role": role, "email": email, "stats": dict(EMPTY_STATS),
                              "avatar_color": random.choice(AVATAR_COLORS), "avatar_icon": random.choice(AVATAR_ICONS),
                              "created_at": now_iso()}},
            upsert=True, projection={"_id": 0}, return_document=ReturnDocument.AFTER)
    restriction = await _active_account_restriction(uid, _stored_account_restriction(member))
    if restriction:
        _health_admin_role_cache.pop(uid, None)
        raise HTTPException(status_code=403, detail=_restriction_message(restriction))
    request.state.session_claims = user.get("claims")
    role = effective_role(member["role"])
    permissions = permissions_of(member)
    if "admin:system-health:read" in permissions:
        _health_admin_role_cache[uid] = time.monotonic() + HEALTH_ADMIN_ROLE_CACHE_TTL
    else:
        _health_admin_role_cache.pop(uid, None)
    return {**member, "env": ENV, "role": role, "staff_role": staff_role_of(member), "permissions": permissions}


def require_system_health_admin():
    async def check(request: Request, user: dict = Depends(require_active_session)) -> dict:
        uid = user["user_id"]
        if not allow_admin_request(uid):
            raise HTTPException(status_code=429, detail="Too many administrative requests")
        try:
            member = await current_member(request, user)
        except PyMongoError as exc:
            cached_until = _health_admin_role_cache.get(uid, 0)
            if cached_until > time.monotonic():
                # Only the permission that was verified recently, nothing else.
                return {"user_id": uid, "env": ENV, "role": "admin",
                        "permissions": frozenset({"admin:system-health:read"})}
            logger.warning("System health request denied for user %s because admin role cannot be verified (%s)",
                           uid, type(exc).__name__)
            raise HTTPException(status_code=503, detail="System diagnostics are unavailable") from None

        if not member_can(member, "admin:system-health:read"):
            await audit_admin_denial(request, uid, reason="Missing required permission")
            raise HTTPException(status_code=403, detail="Not allowed")
        return member
    return check


async def player(member: dict = Depends(current_member)) -> dict:
    if not member.get("username"):
        raise HTTPException(status_code=428, detail="Choose a username first")
    return member


def require_role(*roles: str):
    async def check(request: Request, member: dict = Depends(current_member)) -> dict:
        changing_role = request.method == "PATCH" and request.url.path.endswith("/role")
        if not allow_admin_request(member["user_id"], "role-change" if changing_role else "role-read",
                                  limit=10 if changing_role else 120):
            raise HTTPException(status_code=429, detail="Too many administrative requests")
        if member["role"] not in roles:
            await audit_admin_denial(request, member["user_id"], reason="Insufficient role")
            raise HTTPException(status_code=403, detail="Not allowed")
        return member
    return check


def require_permission(*permissions: str):
    async def check(request: Request, member: dict = Depends(current_member)) -> dict:
        if not allow_admin_request(member["user_id"]):
            raise HTTPException(status_code=429, detail="Too many administrative requests")
        if not all(member_can(member, permission) for permission in permissions):
            await audit_admin_denial(request, member["user_id"], reason="Missing required permission")
            raise HTTPException(status_code=403, detail="Not allowed")
        return member
    return check


def require_player_permission(permission: str):
    async def check(request: Request, member: dict = Depends(current_member)) -> dict:
        is_moderation = permission in {"player:moderate", "player:ban", "player:notes:write"}
        if not allow_admin_request(member["user_id"]):
            if is_moderation:
                await audit_admin_denial(
                    request, member["user_id"], target_type="player",
                    target_id=request.path_params.get("player_id"), reason="Player-management rate limit exceeded",
                    action="player_moderation_denied",
                )
            raise HTTPException(status_code=429, detail="Too many administrative requests")
        if not member_can(member, permission):
            await audit_admin_denial(
                request, member["user_id"], target_type="player",
                target_id=request.path_params.get("player_id"), reason="Missing required player permission",
                action="player_moderation_denied" if is_moderation else "player_access_denied",
            )
            raise HTTPException(status_code=403, detail="Not allowed")
        return member
    return check


def public_user(u: dict) -> dict:
    return {"user_id": u["user_id"], "username": u.get("username"), "avatar_color": u.get("avatar_color"),
            "avatar_icon": u.get("avatar_icon"), "online": hub.online(u["user_id"]), "last_seen": u.get("last_seen"),
            "display_name": u.get("display_name") or u.get("username"), "bio": u.get("bio") or "",
            "progression": public_progression(u),
            "stats": {**EMPTY_STATS, **(u.get("stats") or {})}, "created_at": u.get("created_at"),
            # Lifetime medals: only ever changed by the server (medals.py), never by a client.
            "medals": int(u.get("medals") or 0),
            # Current league and level, derived on the server from the public medal total (leagues.py).
            "league": leagues.public_league(u.get("medals") or 0)}


async def users_by_ids(ids) -> dict:
    ids = [i for i in ids if i]
    docs = await db.users.find({"user_id": {"$in": ids}, **IN_ENV}, {"_id": 0}).to_list(len(ids) + 1)
    return {d["user_id"]: d for d in docs}


class ProfileIn(BaseModel):
    model_config = {"extra": "forbid"}

    username: Optional[str] = Field(None, min_length=3, max_length=20)
    display_name: Optional[str] = Field(None, max_length=40)
    bio: Optional[str] = Field(None, max_length=240)
    avatar_color: Optional[str] = None
    avatar_icon: Optional[str] = None


@api_router.get("/me")
async def me(member: dict = Depends(current_member)):
    g = games.active_game_for(member["user_id"])
    room = await db.rooms.find_one(scoped_query({"seats": member["user_id"], "status": "lobby"}, ENV),
                                   {"_id": 0, "code": 1})
    # Every signed-in player gets a numeric medal balance (0 if none yet), which keeps ranking exact.
    await medals.ensure(member["user_id"])
    return {**public_user(member), "email": member.get("email"), "role": member["role"],
            "staff_role": member.get("staff_role"), "staff_mode": STAFF_STATE["mode"],
            "permissions": sorted(member.get("permissions") or ()),
            "active_game_id": g["id"] if g else None, "lobby_code": room["code"] if room else None,
            "coins": await wallet.ensure(member["user_id"]),
            # Your own full league progress (with the highest league ever reached).
            "league_progress": leagues.progress(member.get("medals") or 0, member.get("highest_league_rank")),
            "avatar_colors": AVATAR_COLORS, "avatar_icons": AVATAR_ICONS}


# ---------------- coins (see wallet.py) ----------------
def player_level(member) -> int:
    return public_progression(member)["level"]


@api_router.get("/wallet")
async def wallet_state(game_type: Optional[str] = None, member: dict = Depends(player)):
    """Your coins and the coin tables, with each table's pot and payouts for one game (default Dehla Pakad)."""
    game_type = game_type or DEFAULT_GAME_TYPE
    game = definition(game_type)
    if game is None or not game.implemented:
        raise HTTPException(400, "Unknown game")
    return {**await wallet.state(member["user_id"], level=player_level(member), game_type=game_type),
            "game_type": game_type}


@api_router.get("/wallet/history")
async def wallet_history(member: dict = Depends(player)):
    return {"entries": await wallet.history(member["user_id"])}


@api_router.post("/wallet/daily")
async def wallet_daily(member: dict = Depends(player)):
    try:
        return await wallet.claim_daily(member["user_id"])
    except WalletError as error:
        raise HTTPException(409, str(error))


@api_router.post("/wallet/topup")
async def wallet_topup(member: dict = Depends(player)):
    try:
        return await wallet.claim_topup(member["user_id"])
    except WalletError as error:
        raise HTTPException(409, str(error))


# ---------------- leagues and progression (see leagues.py, medals.py) ----------------
@api_router.get("/leagues")
async def league_config(member: dict = Depends(player)):
    return leagues.config()


@api_router.get("/progression")
async def my_progression(member: dict = Depends(player)):
    """Your own league progress and recent promotions / demotions (private)."""
    uid = member["user_id"]
    return {"progress": await medals.progress(uid), "transitions": await medals.transitions(uid)}


@api_router.get("/progression/events")
async def pending_progression_events(member: dict = Depends(player)):
    """Your events not yet presented (oldest first), for showing after a refresh or reconnect."""
    return {"events": await medals.pending_events(member["user_id"])}


class EventAckIn(BaseModel):
    model_config = {"extra": "forbid"}
    ids: List[str] = Field(default_factory=list, max_length=50)


@api_router.post("/progression/events/ack")
async def acknowledge_progression_events(body: EventAckIn, member: dict = Depends(player)):
    return {"acknowledged": await medals.acknowledge(member["user_id"], body.ids)}


# ---------------- medals (see medals.py) ----------------
@api_router.get("/medals")
async def medal_state(member: dict = Depends(player)):
    uid = member["user_id"]
    return {"medals": await medals.total(uid), "per_trick": MEDALS_PER_TRICK, "per_ten": MEDALS_PER_TEN,
            "victory": VICTORY_MEDALS,
            "history": await medals.history(uid)}


async def _require_stake_seat(member, tier_id, game_type=DEFAULT_GAME_TYPE):
    """A player may sit at a stake table only at the tier's level and with the entry in their wallet."""
    tier = tier_view(tier_id, game_type)
    if not tier:
        raise HTTPException(400, "Unknown table")
    if player_level(member) < tier["min_level"]:
        raise HTTPException(403, f"The {tier['name']} unlocks at level {tier['min_level']}")
    if await wallet.ensure(member["user_id"]) < tier["entry"]:
        raise HTTPException(409, f"You need {tier['entry']} coins for the {tier['name']}")
    return tier


@api_router.patch("/me")
async def update_me(body: ProfileIn, member: dict = Depends(current_member)):
    now = time.monotonic()
    recent_updates = [hit for hit in _profile_update_hits[member["user_id"]] if now - hit < 60]
    if len(recent_updates) >= 10:
        raise HTTPException(429, "Profile updates are limited to 10 per minute")
    recent_updates.append(now)
    _profile_update_hits[member["user_id"]] = recent_updates

    upd = {}
    if body.username is not None:
        if not re.fullmatch(r"[A-Za-z0-9_]{3,20}", body.username):
            raise HTTPException(400, "Username may use letters, numbers and underscore (3-20)")
        clash = await db.users.find_one({"username_lower": {"$eq": body.username.lower(), "$type": "string"},
                                         "user_id": {"$ne": member["user_id"]}, **IN_ENV})
        if clash:
            raise HTTPException(409, "That username is taken")
        upd.update(username=body.username, username_lower=body.username.lower())
    if body.display_name is not None:
        display_name = body.display_name.strip()
        if len(display_name) > 40:
            raise HTTPException(400, "Display name must be 40 characters or fewer")
        upd["display_name"] = display_name or None
    if body.bio is not None:
        bio = body.bio.strip()
        if len(bio) > 240:
            raise HTTPException(400, "Bio must be 240 characters or fewer")
        upd["bio"] = bio
    if body.avatar_color is not None:
        if body.avatar_color not in AVATAR_COLORS:
            raise HTTPException(400, "Invalid colour")
        upd["avatar_color"] = body.avatar_color
    if body.avatar_icon is not None:
        if body.avatar_icon not in AVATAR_ICONS:
            raise HTTPException(400, "Invalid avatar")
        upd["avatar_icon"] = body.avatar_icon
    if upd:
        await db.users.update_one({"user_id": member["user_id"], **IN_ENV}, {"$set": upd})
    return await me(await current_member_by_id(member["user_id"]))


async def current_member_by_id(uid):
    m = await db.users.find_one({"user_id": uid, **IN_ENV}, {"_id": 0})
    return {**m, "role": effective_role(m.get("role")), "staff_role": staff_role_of(m), "permissions": permissions_of(m)}


@api_router.get("/users/search")
async def search_users(q: str = Query(..., min_length=1, max_length=20), member: dict = Depends(player)):
    docs = await db.users.find({"username_lower": {"$regex": "^" + re.escape(q.lower()), "$type": "string"},
                                "user_id": {"$ne": member["user_id"]}, **IN_ENV},
                               {"_id": 0}).limit(10).to_list(10)
    return [public_user(d) for d in docs]


@api_router.get("/users/{username}")
async def profile(username: str, member: dict = Depends(player)):
    u = await db.users.find_one({"username_lower": {"$eq": username.lower(), "$type": "string"}, **IN_ENV}, {"_id": 0})
    if not u:
        raise HTTPException(404, "Player not found")
    uid = u["user_id"]
    u = await ensure_streak_history(db, uid, u, env=ENV)
    friend = await db.friends.find_one({"user_id": member["user_id"], "friend_id": uid, **IN_ENV})
    pending = await db.friend_requests.find_one({"status": "pending", **IN_ENV, "$or": [
        {"from_id": member["user_id"], "to_id": uid}, {"from_id": uid, "to_id": member["user_id"]}]}, {"_id": 0})
    recent = await (db.matches.find({"player_ids": uid, **IN_ENV}, {"_id": 0, "profile_pending": 0})
                    .sort("finished_at", -1).limit(5).to_list(5))
    recent = [hide_medal_balances(row, member["user_id"]) for row in recent]
    progression = u.get("progression") or {}
    duration_count = progression.get("match_duration_count") or 0
    profile_stats = {
        "total_team_tricks_won": progression.get("team_tricks_won"),
        "average_match_duration_seconds": (
            progression.get("match_duration_seconds_total", 0) / duration_count if duration_count else None
        ),
        "current_win_streak": progression.get("current_win_streak"),
        "best_win_streak": progression.get("best_win_streak"),
    }
    return {**public_user(u), "is_me": uid == member["user_id"], "is_friend": bool(friend),
            "pending_request": bool(pending), "profile_stats": profile_stats,
            "game_stats": {"bidding": bidding_view(u)},
            "achievements": achievement_cards({**EMPTY_STATS, **(u.get("stats") or {})}, progression, u.get("achievement_unlocks")),
            "recent_matches": recent}


# ---------------- friends ----------------
class FriendRequestIn(BaseModel):
    username: str = Field(..., min_length=3, max_length=20)


@api_router.get("/friends")
async def list_friends(member: dict = Depends(player)):
    ids = [f["friend_id"] async for f in db.friends.find({"user_id": member["user_id"], **IN_ENV}, {"_id": 0})]
    users = await users_by_ids(ids)
    out = [public_user(u) for u in users.values()]
    return sorted(out, key=lambda u: (not u["online"], (u["username"] or "").lower()))


@api_router.get("/friends/requests")
async def friend_requests(member: dict = Depends(player)):
    uid = member["user_id"]
    incoming = await db.friend_requests.find({"to_id": uid, "status": "pending", **IN_ENV}, {"_id": 0}).to_list(100)
    outgoing = await db.friend_requests.find({"from_id": uid, "status": "pending", **IN_ENV}, {"_id": 0}).to_list(100)
    users = await users_by_ids([r["from_id"] for r in incoming] + [r["to_id"] for r in outgoing])
    return {"incoming": [{**r, "user": public_user(users[r["from_id"]])} for r in incoming if r["from_id"] in users],
            "outgoing": [{**r, "user": public_user(users[r["to_id"]])} for r in outgoing if r["to_id"] in users]}


@api_router.post("/friends/requests")
async def send_friend_request(body: FriendRequestIn, member: dict = Depends(player)):
    uid = member["user_id"]
    target = await db.users.find_one({"username_lower": {"$eq": body.username.lower(), "$type": "string"}, **IN_ENV}, {"_id": 0})
    if not target or target["user_id"] == uid:
        raise HTTPException(404, "Player not found")
    tid = target["user_id"]
    if await db.friends.find_one({"user_id": uid, "friend_id": tid, **IN_ENV}):
        raise HTTPException(409, "Already friends")
    reverse = await db.friend_requests.find_one({"from_id": tid, "to_id": uid, "status": "pending", **IN_ENV}, {"_id": 0})
    if reverse:
        return await respond_request(reverse["id"], "accept", member)
    if await db.friend_requests.find_one({"from_id": uid, "to_id": tid, "status": "pending", **IN_ENV}):
        raise HTTPException(409, "Request already sent")
    req = {"id": str(uuid.uuid4()), "env": ENV, "from_id": uid, "to_id": tid, "status": "pending", "created_at": now_iso()}
    await db.friend_requests.insert_one(dict(req))
    await hub.send(tid, {"type": "friend_request", "from": member["username"]})
    return {"ok": True, "status": "sent"}


@api_router.post("/friends/requests/{req_id}/{action}")
async def respond_request(req_id: str, action: str, member: dict = Depends(player)):
    if action not in ("accept", "decline"):
        raise HTTPException(400, "Invalid action")
    req = await db.friend_requests.find_one({"id": req_id, "to_id": member["user_id"], "status": "pending", **IN_ENV}, {"_id": 0})
    if not req:
        raise HTTPException(404, "Request not found")
    await db.friend_requests.update_one({"id": req_id, "to_id": member["user_id"], "status": "pending", **IN_ENV},
                                        {"$set": {"status": "accepted" if action == "accept" else "declined"}})
    if action == "accept":
        for a, b in ((req["from_id"], req["to_id"]), (req["to_id"], req["from_id"])):
            await db.friends.update_one({"user_id": a, "friend_id": b, **IN_ENV},
                                        {"$setOnInsert": {"env": ENV, "user_id": a, "friend_id": b, "since": now_iso()}}, upsert=True)
        await hub.send(req["from_id"], {"type": "friend_accepted", "by": member["username"]})
    return {"ok": True, "status": "accepted" if action == "accept" else "declined"}


@api_router.delete("/friends/{friend_id}")
async def remove_friend(friend_id: str, member: dict = Depends(player)):
    await db.friends.delete_many({"env": ENV, "$or": [{"user_id": member["user_id"], "friend_id": friend_id},
                                                        {"user_id": friend_id, "friend_id": member["user_id"]}]})
    return {"ok": True}


# ---------------- rooms ----------------
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


GameTypeIn = Literal["dehla_pakad", "bidding"]


class RoomCreateIn(BaseModel):
    target: int = Field(7, ge=1, le=99)
    turn_duration: TurnDuration = DEFAULT_TURN_DURATION
    # Omitted by clients that predate the game choice: Dehla Pakad.
    game_type: Optional[GameTypeIn] = None


class RoomJoinIn(BaseModel):
    # A room of a game other than Dehla Pakad is joined only by a client that names that game, so a client
    # built for Dehla Pakad alone never sits down at another game's table. A client that can show several
    # games lists them in game_types (an invite code does not say which game its room is for).
    game_type: Optional[GameTypeIn] = None
    game_types: Optional[List[GameTypeIn]] = Field(None, max_length=8)


StakeTierIn = Literal["free", "chai", "city", "royal", "maharaja"]


class RoomSettingsIn(BaseModel):
    target: Optional[int] = Field(None, ge=1, le=99)
    dealer_seat: Optional[int] = Field(None, ge=0, le=5)  # checked against the room's seats
    turn_duration: Optional[TurnDuration] = None
    spectators_enabled: Optional[bool] = None
    # "free" removes the stake; any other value makes the private room a stake table.
    stake_tier: Optional[StakeTierIn] = None


class MatchmakingJoinIn(BaseModel):
    tier: Optional[StakeTierIn] = None
    game_type: Optional[GameTypeIn] = None  # omitted: Dehla Pakad


class SeatsIn(BaseModel):
    seats: List[Optional[str]] = Field(..., min_length=4, max_length=6)  # checked against the room


class ReadyIn(BaseModel):
    ready: bool


class InviteIn(BaseModel):
    user_id: str


class SpectatorAccessIn(BaseModel):
    enabled: bool


class SpectatorStateIn(BaseModel):
    invite: Optional[str] = Field(None, max_length=160)


async def new_code():
    while True:
        code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(6))
        if not await db.rooms.find_one(scoped_query({"code": code}, ENV)):
            return code


def bot_user(bid, b):
    return {"user_id": bid, "username": b["username"], "avatar_color": b["avatar_color"], "avatar_icon": b["avatar_icon"],
            "online": True, "is_bot": True, "last_seen": None, "stats": dict(EMPTY_STATS), "created_at": None}


async def room_view(room):
    users = await users_by_ids(room["seats"])
    bots = room.get("bots") or {}
    return {"code": room["code"], "game_type": game_type_of(room), "host_id": room.get("host_id"),
            "is_public": room.get("is_public", False), "status": room["status"], "target": room["target"], "dealer_seat": room["dealer_seat"],
            "spectators_enabled": bool(room.get("is_public") or room.get("spectators_enabled")),
            "turn_duration": room.get("turn_duration", PUBLIC_TURN_DURATION if room.get("is_public") else DEFAULT_TURN_DURATION),
            "game_id": room.get("game_id"), "ready": {**room.get("ready", {}), **{b: True for b in bots}},
            "stake": tier_view(room.get("stake_tier"), game_type_of(room)) if room.get("stake_tier") else None,
            "seats": [bot_user(u, bots[u]) if u in bots else public_user(users[u]) if u in users else None for u in room["seats"]]}


async def broadcast_room(room):
    view = await room_view(room)
    await hub.send_many(room["seats"], {"type": "room_update", "room": view})
    return view


async def get_member_room(code, uid):
    room = await db.rooms.find_one(scoped_query({"code": code.upper()}, ENV), {"_id": 0})
    if not room or uid not in room["seats"]:
        raise HTTPException(404, "Room not found")
    return room


async def ensure_free(uid):
    if await games.is_busy(uid):
        raise HTTPException(409, "You are already in an active game")
    _remove_from_queues(uid)


# Bidding's match target is the host's choice from 30 to 54 points (docs/bidding-rules.md).
BIDDING_TARGETS = (30, 54)


def _check_target(game_type, target):
    if game_type == BIDDING and not BIDDING_TARGETS[0] <= target <= BIDDING_TARGETS[1]:
        raise HTTPException(422, f"The Bidding target lead must be from {BIDDING_TARGETS[0]} to {BIDDING_TARGETS[1]} points")


@api_router.get("/games")
async def list_games(member: dict = Depends(player)):
    """Which games this player can host in a private room, and which have public matchmaking."""
    return [{"game_type": game.id, "name": game.name, "seats": game.seats, "public_target": game.public_target,
             "private_rooms": can_start(game.id, is_public=False, stake=None, env=ENV),
             "matchmaking": matchmaking_open(game.id, ENV),
             "stakes": is_playable(game.id) or dev_competitive(game.id, ENV),
             "local_development": not is_playable(game.id) and (dev_private_rooms(game.id, ENV)
                                                                or dev_competitive(game.id, ENV)),
             # Shown to players (history, statistics, leaderboard) even while new matches are paused.
             "listed": game.listed or dev_private_rooms(game.id, ENV) or dev_competitive(game.id, ENV),
             "paused": game.listed and not game.playable}
            for game in GAMES.values() if game.implemented]


@api_router.post("/rooms")
async def create_room(body: RoomCreateIn, member: dict = Depends(player)):
    uid = member["user_id"]
    game = _room_game(body.game_type or DEFAULT_GAME_TYPE, is_public=False, stake=None)
    _check_target(game.id, body.target)
    refuse_new_play()
    await ensure_free(uid)
    await leave_all_lobbies(uid)
    room = {"env": ENV, "code": await new_code(), "game_type": game.id, "host_id": uid, "is_public": False,
            "status": "lobby", "target": body.target, "turn_duration": body.turn_duration,
            "dealer_seat": 0, "seats": [uid] + [None] * (game.seats - 1), "ready": {}, "created_at": now_iso()}
    await db.rooms.insert_one(dict(room))
    return await room_view(room)


@api_router.get("/rooms/{code}")
async def get_room(code: str, member: dict = Depends(player)):
    return await room_view(await get_member_room(code, member["user_id"]))


def _playable_game(game_type):
    """The game's definition, or 409 when this release cannot run it or it is switched off."""
    if not is_playable(game_type):
        name = (definition(game_type).name if definition(game_type) else "This game")
        raise HTTPException(409, f"{name} isn't available yet")
    return definition(game_type)


def _room_game(game_type, *, is_public, stake):
    """Like _playable_game, but also allows a private coin-free room of a game opened for local development."""
    if not can_start(game_type, is_public=is_public, stake=stake, env=ENV):
        return _playable_game(game_type)  # raises 409
    return definition(game_type)


def _room_allowed(room):
    return _room_game(game_type_of(room), is_public=bool(room.get("is_public")), stake=room.get("stake_tier"))


def _all_seats_message(room):
    if len(room["seats"]) == 4:
        return "All four seats must be filled and every player ready"
    return f"All {len(room['seats'])} seats must be filled and every player ready"


@api_router.post("/rooms/{code}/join")
async def join_room(code: str, body: Optional[RoomJoinIn] = None, member: dict = Depends(player)):
    uid = member["user_id"]
    room = await db.rooms.find_one(scoped_query({"code": code.upper()}, ENV), {"_id": 0})
    if not room or room.get("is_public"):
        raise HTTPException(404, "No room with that invite code")
    game_type = game_type_of(room)
    supported = set() if body is None else {body.game_type, *(body.game_types or ())}
    if game_type != DEFAULT_GAME_TYPE and game_type not in supported:
        raise HTTPException(409, "This room is for another game. Refresh the page to join it.")
    if uid in room["seats"]:
        return await room_view(room)
    _room_allowed(room)
    if room["status"] != "lobby":
        raise HTTPException(409, "That game has already started")
    refuse_new_play()
    await ensure_free(uid)
    await leave_all_lobbies(uid)
    room = await db.rooms.find_one_and_update(
        scoped_query({"code": room["code"], "status": "lobby", "seats": None}, ENV),
        {"$set": {"seats.$": uid}}, projection={"_id": 0}, return_document=ReturnDocument.AFTER)
    if not room:
        raise HTTPException(409, "Room is full")
    await db.invitations.update_many({"to_id": uid, "room_code": room["code"], **IN_ENV}, {"$set": {"status": "accepted"}})
    return await broadcast_room(room)


async def leave_all_lobbies(uid):
    async for room in db.rooms.find(scoped_query({"seats": uid, "status": "lobby"}, ENV), {"_id": 0}):
        await _leave(room, uid)


async def _dissolve_public(room, removed):
    """A public lobby never runs short-handed: remaining players go back to the front of the queue."""
    global mm_forming
    # From before the lobby leaves the database until its players are back in a queue they are in neither
    # place: count them as in transit (mm_forming), so the deploy activity check can never miss them.
    transit = len([s for s in room["seats"] if s and s not in removed])
    mm_forming += transit
    try:
        res = await db.rooms.delete_one(scoped_query({"code": room["code"], "status": "lobby"}, ENV))
        if res.deleted_count == 0:
            return
        await voice_service.close_room(room["code"], "The room was closed")
        keep = [s for s in room["seats"] if s and s not in removed and hub.online(s)]
        tier = room.get("stake_tier") or "free"
        game_type = game_type_of(room)
        queue = _queue_for(tier, game_type)
        closed = maintenance_block_message()  # maintenance: nobody goes back to a queue
        for u in reversed(keep if not closed else ()):
            if _queued_key(u) is None:
                queue.insert(0, u)
    finally:
        mm_forming -= transit  # no await since the queue insert: the players are always counted
    if closed:
        await hub.send_many(keep, {"type": "matchmaking_closed", "code": room["code"], "message": closed})
        await hub.send_many(list(removed), {"type": "room_left", "code": room["code"]})
        return
    await hub.send_many(keep, {"type": "requeued", "code": room["code"]})
    await hub.send_many(list(removed), {"type": "room_left", "code": room["code"]})
    await _try_match(tier=tier, game_type=game_type)


async def _leave(room, uid):
    """Remove uid from a lobby. Returns False when the room left the lobby (a start won the race)."""
    if room.get("is_public"):
        return await _dissolve_public(room, {uid})
    if uid not in room["seats"]:
        return False
    index = room["seats"].index(uid)
    seats = [None if s == uid else s for s in room["seats"]]
    ready = {k: v for k, v in room.get("ready", {}).items() if k != uid}
    humans = [s for s in seats if s and s not in (room.get("bots") or {})]
    if not humans:
        res = await db.rooms.delete_one(scoped_query({"code": room["code"], "status": "lobby"}, ENV))
        if res.deleted_count == 0:
            return False
        await db.chat_messages.delete_many({"room_code": room["code"], "channel": "private_lobby", **IN_ENV})
        await voice_service.close_room(room["code"], "The room was closed")
        await hub.send(uid, {"type": "room_left", "code": room["code"]})
        return True
    host = room.get("host_id")
    if host == uid and not room.get("is_public"):
        host = humans[0]
    # Clear only this player's seat, and only while the room is still a lobby, so a concurrent join
    # is not overwritten and a game that has already claimed the room keeps its seating.
    res = await db.rooms.update_one(
        scoped_query({"code": room["code"], "status": "lobby", f"seats.{index}": uid}, ENV),
        {"$set": {f"seats.{index}": None, "host_id": host}, "$unset": {f"ready.{uid}": ""}})
    if res.matched_count == 0:
        return False
    fresh = await db.rooms.find_one(scoped_query({"code": room["code"]}, ENV), {"_id": 0})
    if fresh:
        room.clear()
        room.update(fresh)
    else:
        room.update(seats=seats, ready=ready, host_id=host)
    await voice_service.leave_room_user(room["code"], uid)
    await broadcast_room(room)
    await hub.send(uid, {"type": "room_left", "code": room["code"]})
    return True


@api_router.post("/rooms/{code}/leave")
async def leave_room(code: str, member: dict = Depends(player)):
    room = await get_member_room(code, member["user_id"])
    if room["status"] != "lobby":
        raise HTTPException(409, "The game has started")
    if await _leave(room, member["user_id"]) is False:
        raise HTTPException(409, "The game has started")
    return {"ok": True}


def _host_only(room, uid):
    if room.get("is_public") or room.get("host_id") != uid:
        raise HTTPException(403, "Only the host can do that")
    if room["status"] != "lobby":
        raise HTTPException(409, "The game has started")


@api_router.patch("/rooms/{code}/settings")
async def room_settings(code: str, body: RoomSettingsIn, member: dict = Depends(player)):
    room = await get_member_room(code, member["user_id"])
    _host_only(room, member["user_id"])
    upd = {k: v for k, v in body.model_dump().items() if v is not None}
    if "target" in upd:
        _check_target(game_type_of(room), upd["target"])
    if upd.get("stake_tier") not in (None, "free") and game_type_of(room) != DEFAULT_GAME_TYPE and not can_start(
            game_type_of(room), is_public=False, stake=upd["stake_tier"], env=ENV):
        raise HTTPException(409, "Coin tables are not available for this game yet")
    if "dealer_seat" in upd and game_type_of(room) == BIDDING:
        raise HTTPException(409, "Bidding's first dealer is chosen at random when the match starts")
    if upd.get("dealer_seat", 0) >= len(room["seats"]):
        raise HTTPException(422, "There is no such seat at this table")
    unset = {"spectator_invite_hash": ""} if upd.get("spectators_enabled") is False else {}
    stake_tier = upd.pop("stake_tier", None)
    if stake_tier == "free":
        unset["stake_tier"] = ""
        upd["ready"] = {}
    elif stake_tier:
        if room.get("bots"):
            raise HTTPException(409, "Remove the bots first: stake tables are for human players only")
        await _require_stake_seat(member, stake_tier, game_type_of(room))
        # A new stake clears every Ready, so each player confirms the stake by readying again.
        upd.update(stake_tier=stake_tier, ready={})
    if any(key in upd for key in ("target", "dealer_seat", "turn_duration")):
        upd["ready"] = {}
    update = {"$set": upd} if upd else {}
    if unset:
        update["$unset"] = unset
    if not update:
        return await broadcast_room(room)
    result = await db.rooms.update_one(scoped_query({"code": room["code"], "status": "lobby"}, ENV), update)
    if result.matched_count == 0:
        raise HTTPException(409, "The game is starting or has already started")
    room.update(upd)
    for key in unset:
        room.pop(key, None)
    return await broadcast_room(room)


@api_router.patch("/rooms/{code}/spectator-access")
async def set_spectator_access(code: str, body: SpectatorAccessIn, member: dict = Depends(player)):
    room = await get_member_room(code, member["user_id"])
    if room.get("is_public") or room.get("host_id") != member["user_id"]:
        raise HTTPException(403, "Only a private-room host can change spectator access")
    if room.get("status") not in ("lobby", "playing"):
        raise HTTPException(409, "Spectator access is unavailable for this room")
    update = {"$set": {"spectators_enabled": body.enabled}}
    if not body.enabled:
        update["$unset"] = {"spectator_invite_hash": ""}
    result = await db.rooms.update_one(
        scoped_query({"code": room["code"], "host_id": member["user_id"], "status": room["status"]}, ENV), update,
    )
    if result.matched_count == 0:
        raise HTTPException(409, "Room state changed; refresh and try again")
    room["spectators_enabled"] = body.enabled
    if not body.enabled:
        room.pop("spectator_invite_hash", None)
    game_id = room.get("game_id")
    if not body.enabled and game_id:
        await games.revoke_spectators(game_id)
        await voice_service.revoke_game_spectators(game_id)
    game = games.games.get(game_id) if game_id else None
    if game:
        game["spectators_enabled"] = body.enabled
        await db.games.update_one(scoped_query({"id": game_id, "status": "active"}, ENV),
                                  {"$set": {"spectators_enabled": body.enabled}})
    return {"enabled": body.enabled}


@api_router.post("/rooms/{code}/spectator-invite")
async def create_spectator_invite(code: str, member: dict = Depends(player)):
    room = await get_member_room(code, member["user_id"])
    if room.get("is_public") or room.get("host_id") != member["user_id"]:
        raise HTTPException(403, "Only the private-room host can create a spectator invitation")
    if room.get("status") != "playing" or not room.get("spectators_enabled"):
        raise HTTPException(409, "Enable spectator access before creating an invitation")
    game = await games.get(room.get("game_id")) if room.get("game_id") else None
    if not game or game.get("status") != "active":
        raise HTTPException(409, "Only ongoing matches can be watched")
    invite = secrets.token_urlsafe(32)
    invite_hash = spectator_invite_hash(invite)
    result = await db.rooms.update_one(
        scoped_query({"code": room["code"], "host_id": member["user_id"], "status": "playing", "spectators_enabled": True}, ENV),
        {"$set": {"spectator_invite_hash": invite_hash}},
    )
    if result.matched_count == 0:
        raise HTTPException(409, "Spectator access changed; refresh and try again")
    # Invite rotation invalidates existing bearer grants as well as reconnects.
    await games.revoke_invited_spectators(game["id"])
    await voice_service.revoke_invited_spectators(game["id"])
    return {"game_id": game["id"], "invite": invite}


@api_router.post("/rooms/{code}/seats")
async def arrange_seats(code: str, body: SeatsIn, member: dict = Depends(player)):
    room = await get_member_room(code, member["user_id"])
    _host_only(room, member["user_id"])
    if len(body.seats) != len(room["seats"]) or sorted(filter(None, body.seats)) != sorted(filter(None, room["seats"])):
        raise HTTPException(400, "Seats must contain exactly the players in the room")
    await db.rooms.update_one(scoped_query({"code": room["code"]}, ENV), {"$set": {"seats": body.seats, "ready": {}}})
    room.update(seats=body.seats, ready={})
    return await broadcast_room(room)


@api_router.post("/rooms/{code}/ready")
async def set_ready(code: str, body: ReadyIn, member: dict = Depends(player)):
    room = await get_member_room(code, member["user_id"])
    if room["status"] != "lobby":
        raise HTTPException(409, "The game has started")
    if body.ready and room.get("stake_tier"):
        await _require_stake_seat(member, room["stake_tier"], game_type_of(room))
    room = await db.rooms.find_one_and_update(scoped_query({"code": room["code"]}, ENV), {"$set": {f"ready.{member['user_id']}": body.ready}},
                                              projection={"_id": 0}, return_document=ReturnDocument.AFTER)
    if room.get("is_public") and _all_ready(room):
        return await _start(room)
    return await broadcast_room(room)


def _all_ready(room):
    bots = room.get("bots") or {}
    return all(room["seats"]) and all(u in bots or room.get("ready", {}).get(u) for u in room["seats"])


async def _release_start_claim(code):
    await db.rooms.update_one(scoped_query({"code": code, "status": "starting"}, ENV), {"$set": {"status": "lobby"}})


# Rooms whose start is running in this process: the recovery worker leaves their holds alone.
_starting_rooms: set[str] = set()


async def _start(room):
    if room["code"] in _starting_rooms:
        raise HTTPException(409, "Game already starting")
    _starting_rooms.add(room["code"])
    try:
        return await _start_claimed(room)
    finally:
        _starting_rooms.discard(room["code"])


async def _start_claimed(room):
    refuse_new_play()
    # A player can still be in an unfinished match of a game this release does not load (active_game_for
    # cannot see it). Checked before the claim, so an error here never leaves the room "starting".
    for uid in room.get("seats") or ():
        if uid and uid not in (room.get("bots") or {}) and await games.unsupported_game_for(uid):
            raise HTTPException(409, "A player is still in another match")
    claimed = await db.rooms.find_one_and_update(
        scoped_query({"code": room["code"], "status": "lobby"}, ENV), {"$set": {"status": "starting"}},
        projection={"_id": 0}, return_document=ReturnDocument.BEFORE,
    )
    if not claimed:
        raise HTTPException(409, "Game already starting")
    room = claimed
    # A drain switched on while the claim was being written: give the room back. If this check sees no
    # drain, the claim was already stored before the drain began, so the deploy's final check counts it.
    if drain_seconds_left() > 0:
        await _release_start_claim(room["code"])
        raise HTTPException(503, DRAIN_MESSAGE)
    # The same for maintenance, which can also be switched on by the server-console tool in another
    # process: read the stored state now, after the claim. Unreadable: refused (fail closed).
    refusal = await maintenance_refusal_after_claim()
    if refusal:
        await _release_start_claim(room["code"])
        raise HTTPException(503, refusal)
    # The readiness check before the claim can be stale: a player may have left or a bot may have been
    # removed in between. Re-validate the claimed snapshot, which no lobby edit can change any more.
    if not _all_ready(room):
        await _release_start_claim(room["code"])
        raise HTTPException(409, _all_seats_message(room))
    if not can_start(game_type_of(room), is_public=bool(room.get("is_public")), stake=room.get("stake_tier"), env=ENV):
        await _release_start_claim(room["code"])
        _room_allowed(room)
    if room.get("stake_tier"):
        game = await _create_stake_game(room)
    else:
        try:
            game = await games.create(room, stake=None)
        except Exception:
            await _release_start_claim(room["code"])
            raise
    stake = game.get("stake")
    room_update = {"$set": {"status": "playing", "game_id": game["id"]}}
    if stake:
        room_update["$unset"] = {"stake_hold": ""}
    await db.rooms.update_one(scoped_query({"code": room["code"]}, ENV), room_update)
    room.update(status="playing", game_id=game["id"])
    view = await broadcast_room(room)
    await hub.send_many(room["seats"], {"type": "game_started", "game_id": game["id"], "room_code": room["code"]})
    await games.broadcast(game)
    games.kick_bots(game["id"])
    return view


async def _create_stake_game(room):
    """Take every player's entry, all or nothing, and create the game, for a claimed (``starting``) room.

    The game's id is chosen first and written on the room (the hold) before anybody is charged. Whatever
    goes wrong, games.void_start then decides between the game and its refunds, so entries are never
    refunded for a match that is played. If that cannot be decided yet, the room keeps its hold and stays
    ``starting``, and recover_stake_holds tries again. A player who can no longer pay blocks the start: a
    private room stays a lobby (409 naming the player); a public room is dissolved without them and the
    others requeue.
    """
    tier = tier_view(room["stake_tier"], game_type_of(room))
    if not tier or room.get("bots"):
        await _release_start_claim(room["code"])
        raise HTTPException(409, "Coin tables are for human players only: no bots")
    if not games.settlements.ready:
        await _release_start_claim(room["code"])
        raise HTTPException(503, "Stake tables are not available right now. Please try again later.")
    game_id = str(uuid.uuid4())
    stake = {"tier": tier["id"], "name": tier["name"], "entry": tier["entry"], "payout": tier["payout"],
             "ref": f"{room['code']}-{secrets.token_hex(6)}"}
    try:
        await durable(db.rooms).update_one(scoped_query({"code": room["code"], "status": "starting"}, ENV),
                                           {"$set": {"stake_hold": {**stake, "game_id": game_id}}})
    except Exception:
        # Nobody has been charged yet. The hold may have been stored all the same: remove it too.
        await db.rooms.update_one(scoped_query({"code": room["code"], "status": "starting"}, ENV),
                                  {"$set": {"status": "lobby"}, "$unset": {"stake_hold": ""}})
        raise
    try:
        await wallet.collect_entries(room["seats"], tier["id"], stake["ref"], game_id=game_id, entry=stake["entry"])
        return await games.create(room, stake=stake, game_id=game_id)
    except Exception as error:
        game = await games.void_start(game_id, room["code"], stake, room["seats"], game_type_of(room))
        if game:
            return game  # it was stored after all: the match goes on and nobody is refunded
        await _release_hold(room["code"], game_id)
        if not isinstance(error, WalletError):
            raise
        if not isinstance(error, InsufficientCoins):
            raise HTTPException(409, str(error))
        short = error
        name = ((await users_by_ids([short.user_id])).get(short.user_id) or {}).get("username") or "A player"
        if room.get("is_public"):
            fresh = await db.rooms.find_one(scoped_query({"code": room["code"], "status": "lobby"}, ENV), {"_id": 0})
            if fresh:
                await _dissolve_public(fresh, {short.user_id})
        raise HTTPException(409, f"{name} doesn't have the {tier['entry']} coins for the {tier['name']}")


async def _release_hold(code, game_id):
    await db.rooms.update_one(scoped_query({"code": code, "status": "starting", "stake_hold.game_id": game_id}, ENV),
                              {"$set": {"status": "lobby"}, "$unset": {"stake_hold": ""}})


async def recover_stake_holds():
    """Startup and recovery worker: decide every interrupted stake start. The room keeps its hold (and stays
    ``starting``) until either its game or its refund plan is stored. One bad room never stops the rest."""
    if not games.settlements.ready:
        return
    async for room in db.rooms.find(scoped_query({"status": "starting", "stake_hold": {"$exists": True}}, ENV), {"_id": 0}):
        if room["code"] in _starting_rooms:
            continue
        try:
            await _recover_stake_hold(room)
        except Exception as exc:
            logger.warning("an interrupted stake start will be retried (%s)", type(exc).__name__)


async def _recover_stake_hold(room):
    hold, code = room["stake_hold"], room["code"]
    if hold.get("game_id"):
        stake = {key: hold[key] for key in ("tier", "name", "entry", "payout", "ref")}
        game = await games.void_start(hold["game_id"], code, stake, room["seats"], game_type_of(room))
        if not game:
            await _release_hold(code, hold["game_id"])
            return
    else:
        # A hold written by an older version, which did not choose the game's id first.
        game = await durable(db.games).find_one(scoped_query({"stake.ref": hold["ref"]}, ENV), {"_id": 0, "id": 1, "status": 1})
        if not game:
            await wallet.refund_if_charged(room["seats"], hold["tier"], hold["ref"])
            await db.rooms.update_one(scoped_query({"code": code, "status": "starting"}, ENV),
                                      {"$set": {"status": "lobby"}, "$unset": {"stake_hold": ""}})
            return
    # The game exists: finish linking its room instead of returning it to the lobby.
    status = {"finished": "finished", "cancelled": "cancelled"}.get(game.get("status"), "playing")
    await db.rooms.update_one(scoped_query({"code": code, "status": "starting"}, ENV),
                              {"$set": {"status": status, "game_id": game["id"]}, "$unset": {"stake_hold": ""}})


async def settlement_worker(interval=RECOVERY_INTERVAL):
    """Keep retrying what could not be finished: the index check, interrupted starts and settlements."""
    older_checked = games.settlements.ready  # startup checks older matches only if settlement was ready
    while True:
        await asyncio.sleep(interval)
        try:
            if games.settlements.ready or await confirm_settlement_indexes():
                if not older_checked:
                    await games.settle_older_matches()
                    older_checked = True
                await recover_stake_holds()
                await games.settlements.recover_due()
        except Exception as exc:
            logger.warning("settlement recovery failed and will be retried (%s)", type(exc).__name__)


@api_router.post("/rooms/{code}/start")
async def start_game(code: str, member: dict = Depends(player)):
    room = await get_member_room(code, member["user_id"])
    _host_only(room, member["user_id"])
    if not _all_ready(room):
        raise HTTPException(400, _all_seats_message(room))
    _room_allowed(room)
    return await _start(room)


@api_router.post("/rooms/{code}/bots")
async def add_bot(code: str, member: dict = Depends(player)):
    room = await get_member_room(code, member["user_id"])
    _host_only(room, member["user_id"])
    if room.get("stake_tier"):
        raise HTTPException(409, "Bots can't join stake tables")
    if None not in room["seats"]:
        raise HTTPException(409, "Room is full")
    refuse_new_play()
    bots = room.get("bots") or {}
    taken = {b["username"] for b in bots.values()}
    name = next(f"Bot {n}" for n in BOT_NAMES if f"Bot {n}" not in taken)
    bid = f"bot_{uuid.uuid4().hex[:12]}"
    bot = {"username": name, "avatar_color": random.choice(AVATAR_COLORS), "avatar_icon": "bot"}
    room = await db.rooms.find_one_and_update(
        scoped_query({"code": room["code"], "status": "lobby", "seats": None}, ENV),
        {"$set": {"seats.$": bid, f"bots.{bid}": bot}}, projection={"_id": 0}, return_document=ReturnDocument.AFTER)
    if not room:
        raise HTTPException(409, "Room is full")
    return await broadcast_room(room)


@api_router.delete("/rooms/{code}/bots/{bot_id}")
async def remove_bot(code: str, bot_id: str, member: dict = Depends(player)):
    room = await get_member_room(code, member["user_id"])
    _host_only(room, member["user_id"])
    bots = room.get("bots") or {}
    if bot_id not in bots:
        raise HTTPException(404, "Bot not found")
    room = await db.rooms.find_one_and_update(
        scoped_query({"code": room["code"], "status": "lobby", "seats": bot_id}, ENV),
        {"$set": {"seats.$": None}, "$unset": {f"bots.{bot_id}": ""}}, projection={"_id": 0}, return_document=ReturnDocument.AFTER)
    if not room:
        raise HTTPException(409, "The game has started")
    return await broadcast_room(room)


@api_router.post("/rooms/{code}/invite")
async def invite(code: str, body: InviteIn, member: dict = Depends(player)):
    room = await get_member_room(code, member["user_id"])
    if room.get("is_public") or room["status"] != "lobby":
        raise HTTPException(409, "Invitations are only for private lobbies")
    if not await db.friends.find_one({"user_id": member["user_id"], "friend_id": body.user_id, **IN_ENV}):
        raise HTTPException(403, "You can only invite friends")
    if await db.invitations.find_one({"from_id": member["user_id"], "to_id": body.user_id, "room_code": room["code"], "status": "pending", **IN_ENV}):
        raise HTTPException(409, "Already invited")
    inv = {"id": str(uuid.uuid4()), "env": ENV, "from_id": member["user_id"], "from_username": member["username"],
           "to_id": body.user_id, "room_code": room["code"], "status": "pending", "created_at": now_iso()}
    await db.invitations.insert_one(dict(inv))
    await hub.send(body.user_id, {"type": "invitation", "invitation": {k: v for k, v in inv.items() if k != "_id"}})
    return {"ok": True}


@api_router.get("/invitations")
async def list_invitations(member: dict = Depends(player)):
    invs = await db.invitations.find({"to_id": member["user_id"], "status": "pending", **IN_ENV}, {"_id": 0}).sort("created_at", -1).to_list(20)
    out = []
    for inv in invs:
        room = await db.rooms.find_one(scoped_query({"code": inv["room_code"], "status": "lobby"}, ENV),
                                       {"_id": 0, "seats": 1})
        if room:
            out.append({**inv, "open_seats": room["seats"].count(None)})
    return out


@api_router.post("/invitations/{inv_id}/decline")
async def decline_invitation(inv_id: str, member: dict = Depends(player)):
    await db.invitations.update_one({"id": inv_id, "to_id": member["user_id"], **IN_ENV}, {"$set": {"status": "declined"}})
    return {"ok": True}


@api_router.get("/rooms/{code}/chat")
async def room_chat(code: str, member: dict = Depends(player)):
    room = await get_member_room(code, member["user_id"])
    msgs = await db.chat_messages.find(
        existing_room_chat_filter(room["code"], ENV), {"_id": 0}
    ).sort("ts", -1).limit(60).to_list(60)
    return list(reversed(msgs))


@api_router.get("/rooms/{code}/lobby-chat")
async def private_lobby_chat(code: str, member: dict = Depends(player)):
    try:
        return await load_private_lobby_history(db, code, member["user_id"], ENV)
    except LobbyChatAccessError:
        raise HTTPException(404, "Private lobby not found")


# ---------------- matchmaking ----------------
# Free tables use mm_queue; each stake table has its own queue. A player is in at most one queue.
mm_queue: list[str] = []
mm_stake_queues: dict[str, list[str]] = {tier: [] for tier in STAKE_TIERS}
# Every other game has its own queues, free and per stake table: (game type, tier) -> players. Dehla Pakad
# keeps mm_queue and mm_stake_queues above.
mm_game_queues: dict[tuple[str, str], list[str]] = {
    (game, tier): [] for game in GAMES if game != DEFAULT_GAME_TYPE for tier in ("free", *STAKE_TIERS)}
mm_lock = asyncio.Lock()
# Players in transit between a matchmaking queue and a public lobby, in either direction: taken off a queue
# for a room not stored yet, or from a lobby being dissolved and not yet back in a queue. Counted as queued
# by /internal/activity, so a deploy never sees them as "nothing in progress".
mm_forming = 0

# Restart drain (set by deploy.sh / rollback.sh through /internal/drain): while it lasts, no player can
# join a matchmaking queue and no game can start, so the final activity check cannot be overtaken. It
# expires on its own (an aborted deploy fails safe) and a new process always starts undrained.
DRAIN_MAX_SECONDS = 600
DRAIN_MESSAGE = "The server is restarting for an update. Please try again in a minute."
drain_until = 0.0
# Identifies one continuous drain: kept while the drain is renewed before it lapses, new after a lapse or in
# a new process. deploy.sh / rollback.sh compare it to prove nothing could start since their final check.
drain_id = None


def drain_seconds_left() -> int:
    return max(0, math.ceil(drain_until - time.monotonic()))


def current_drain_id():
    return drain_id if drain_seconds_left() > 0 else None


def refuse_if_draining():
    if drain_seconds_left() > 0:
        raise HTTPException(503, DRAIN_MESSAGE)


# ---------------- persistent administrative maintenance (maintenance.py) ----------------
# Separate from the restart drain above: the drain is in memory, set by deploy.sh and lapses on its own;
# maintenance is stored in MongoDB, set by an administrator and only ever ended by one. Neither changes
# the other. While either is in force no new match can begin; matches already running are never touched.
MAINTENANCE = {
    "doc": None,          # the last document read (maintenance.normalize)
    "loaded": False,      # False until it was read once: new matches are refused (fail closed)
    "closing": False,     # an administrator's activation is being stored right now
    "announced": None,    # (rev, effective state) last broadcast to players
    "read_failures": 0,   # consecutive failed background reads
    "last_read_at": None,
}
MAINTENANCE_POLL_SECONDS = 2
MAINTENANCE_UNKNOWN_MESSAGE = "New matches are briefly unavailable. Please try again in a moment."
maintenance_lock = asyncio.Lock()


def maintenance_block_message():
    """The maintenance reason new matches are refused now, or None. Uses the copy in memory."""
    if not MAINTENANCE["loaded"]:
        return MAINTENANCE_UNKNOWN_MESSAGE
    doc = MAINTENANCE["doc"]
    if MAINTENANCE["closing"] or maintenance.effective(doc) == "active":
        return maintenance.player_message(doc)
    return None


def new_play_block():
    """Why no new match can begin now (maintenance first, then the restart drain), or None."""
    return maintenance_block_message() or (DRAIN_MESSAGE if drain_seconds_left() > 0 else None)


def refuse_new_play():
    """For every entry point that leads to a new match: room creation, joining, bots, matchmaking, starts."""
    message = maintenance_block_message()
    if message:
        raise HTTPException(503, message)
    refuse_if_draining()


async def maintenance_refusal_after_claim():
    """The authoritative check after a start has stored its room claim: the activation flag in this
    process, then the stored document itself (so a change made by the server-console tool counts at once).
    If the document cannot be read the start is refused (fail closed). Returns the refusal or None.

    A start that passes here had stored its claim before any activation began, so it is one of the
    matches already in progress, which maintenance never stops."""
    message = maintenance_block_message()
    if message:
        return message
    try:
        doc = await maintenance.load(db.admin_state, ENV)
    except Exception as exc:  # noqa: BLE001 - fail closed for new matches only
        logger.warning("maintenance state unreadable: a match start was refused (%s)", type(exc).__name__)
        return MAINTENANCE_UNKNOWN_MESSAGE
    if maintenance.effective(doc) == "active":
        return maintenance.player_message(doc)
    return maintenance_block_message()


def platform_status():
    """Public: whether new matches can begin, and why not. Never anything about a particular player."""
    block = new_play_block()
    if MAINTENANCE["loaded"]:
        view = maintenance.public_view(MAINTENANCE["doc"])
        if MAINTENANCE["closing"] and view["state"] != "active":
            view = {**view, "state": "active"}
    else:
        view = {"state": "unknown", "reason": None, "starts_at": None, "expected_end": None}
    return {"maintenance": view, "draining": drain_seconds_left() > 0, "matchmaking_open": block is None,
            "message": block, "server_time": maintenance.now_iso()}


async def broadcast_platform_state():
    message = {"type": "platform_state", **platform_status()}
    await hub.send_many([uid for uid, sockets in list(hub.sockets.items()) if sockets], message)


async def close_matchmaking_for_maintenance():
    """Maintenance began: empty every matchmaking queue (no coins are held while queued) and close the
    public lobbies that have not started, telling the players why. Their seats are not requeued."""
    message = maintenance_block_message() or maintenance.player_message(MAINTENANCE["doc"])
    async with mm_lock:
        queued = []
        for _game_type, _tier, queue in _all_queues():
            queued.extend(queue)
            queue.clear()
    if queued:
        await hub.send_many(queued, {"type": "matchmaking_closed", "message": message})
    async for room in db.rooms.find(scoped_query({"status": "lobby", "is_public": True}, ENV), {"_id": 0}):
        try:
            await _dissolve_public(room, set())
        except Exception as exc:  # noqa: BLE001 - the ready deadline closes it later anyway
            logger.warning("a public lobby could not be closed for maintenance (%s)", type(exc).__name__)


async def apply_maintenance_doc(doc):
    """Use ``doc`` from now on; tell every connected player when what they see changes."""
    MAINTENANCE.update(doc=doc, loaded=True, read_failures=0, last_read_at=maintenance.now_iso())
    _start_pause_pass()  # the running matches follow the stored mode (drain or pause)
    state = maintenance.effective(doc)
    key = (doc["rev"], state)
    previous = MAINTENANCE["announced"]
    if key == previous:
        return
    MAINTENANCE["announced"] = key
    try:
        await broadcast_platform_state()
    except Exception as exc:  # noqa: BLE001 - players also read /platform/status
        logger.warning("maintenance notice could not be sent (%s)", type(exc).__name__)
    if state == "active" and (previous is None or previous[1] != "active"):
        await close_matchmaking_for_maintenance()
    elif state == "operational" and previous is not None and previous[1] == "active" and not drain_seconds_left():
        task = asyncio.create_task(_rematch_queues())
        _drain_tasks.add(task)
        task.add_done_callback(_drain_tasks.discard)


def _maintenance_actor(admin):
    if admin is None:
        return {"user_id": None, "username": None, "source": "server"}
    return {"user_id": admin["user_id"], "username": admin.get("username"), "source": "admin"}


def _maintenance_audit_value(doc):
    return {key: doc.get(key) for key in ("state", "rev", "reason", "starts_at", "expected_end", "mode")}


async def change_maintenance(action, admin, *, expected_rev=None, reason=None, starts_at=None, expected_end=None,
                             mode=None):
    """One administrator change, audited first, stored by compare-and-set. Returns the new document."""
    async with maintenance_lock:
        try:
            doc = await maintenance.load(db.admin_state, ENV)
        except Exception:
            raise HTTPException(503, "The maintenance state cannot be read right now. Nothing was changed.")
        if expected_rev is not None and expected_rev != doc["rev"]:
            raise HTTPException(409, "The maintenance state was changed meanwhile. Reload and try again.")
        try:
            fields = maintenance.planned(doc, action, reason=reason, starts_at=starts_at, expected_end=expected_end,
                                         actor=_maintenance_actor(admin), mode=mode)
        except maintenance.InvalidChange as exc:
            raise HTTPException(409 if "already" in str(exc) or "not scheduled" in str(exc) else 400, str(exc))
        admin_id = admin["user_id"] if admin else None
        # Audit first: if the record cannot be written, nothing changes.
        await games.audit_admin(admin_id, "maintenance_change_requested", target_type="maintenance", target_id=ENV,
                                reason=reason, previous_value=_maintenance_audit_value(doc),
                                new_value={"action": action, **{k: fields.get(k) for k in ("state", "starts_at", "expected_end", "mode")}})
        closing = fields.get("state") == "active"
        if closing:
            MAINTENANCE["closing"] = True  # before the write: see maintenance_refusal_after_claim
        try:
            new = await maintenance.store(db.admin_state, ENV, doc["rev"], fields)
        except maintenance.StaleRevision:
            MAINTENANCE["closing"] = False
            raise HTTPException(409, "The maintenance state was changed meanwhile. Reload and try again.")
        except Exception:
            # Unknown whether it was stored: read it back before letting new matches through again.
            try:
                await apply_maintenance_doc(await maintenance.load(db.admin_state, ENV))
            except Exception:
                MAINTENANCE["loaded"] = MAINTENANCE["loaded"] and not closing
            MAINTENANCE["closing"] = False
            await _audit_quietly(admin_id, "maintenance_change_failed", reason="The change could not be confirmed")
            raise HTTPException(503, "The change could not be confirmed. Reload to see the current state.")
        await apply_maintenance_doc(new)
        MAINTENANCE["closing"] = False
    names = {"schedule": "maintenance_scheduled", "activate": "maintenance_activated", "update": "maintenance_updated",
             "pause_all": "maintenance_pause_all", "resume_all": "maintenance_resume_all",
             "reopen": "maintenance_reopened" if doc["state"] == "active" or maintenance.effective(doc) == "active"
             else "maintenance_schedule_cancelled"}
    await _audit_quietly(admin_id, names[action], previous_value=_maintenance_audit_value(doc),
                         new_value=_maintenance_audit_value(new), reason=reason)
    return new


async def _audit_quietly(admin_id, action, **fields):
    try:
        await games.audit_admin(admin_id, action, target_type="maintenance", target_id=ENV, **fields)
    except Exception:
        logger.exception("failed to record %s", action)


async def maintenance_worker():
    """Reads the stored state every few seconds (changes made by the server-console tool, or by another
    process) and stores that a scheduled window has begun. The start time is enforced by
    maintenance.effective whether or not this has run yet."""
    while True:
        try:
            doc = await maintenance.load(db.admin_state, ENV)
            if doc["state"] == "scheduled" and maintenance.effective(doc) == "active":
                async with maintenance_lock:
                    doc = await maintenance.load(db.admin_state, ENV)
                    if doc["state"] == "scheduled" and maintenance.effective(doc) == "active":
                        try:
                            doc = await maintenance.store(db.admin_state, ENV, doc["rev"],
                                                          maintenance.planned(doc, "start_due", actor=_maintenance_actor(None)))
                            await _audit_quietly(None, "maintenance_started", new_value=_maintenance_audit_value(doc),
                                                 reason="Scheduled start reached")
                        except maintenance.StaleRevision:
                            doc = await maintenance.load(db.admin_state, ENV)
            await apply_maintenance_doc(doc)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - the copy in memory stays; match starts read the database
            MAINTENANCE["read_failures"] += 1
            if MAINTENANCE["read_failures"] in (1, 30):
                logger.warning("maintenance state could not be read (%s)", type(exc).__name__)
        try:
            await games.retry_pause_writes()
            if STARTUP["matches_loaded"]:
                await apply_pause_requests()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - tried again on the next round
            logger.warning("pause repair could not run (%s)", type(exc).__name__)
        await asyncio.sleep(MAINTENANCE_POLL_SECONDS)


# ---------------- maintenance pause of running matches (Phase 2B) ----------------
# The stored maintenance document says what running matches must do (maintenance.desired_mode). A pass makes
# every loaded match follow it, one match at a time under that match's lock; it runs after every change and on
# every worker round, so an interrupted pass (a crash, a restart) is completed by the next one. Each change is
# checked against the newest document just before it is written, so a pass begun before maintenance switched
# back to drain or operational never applies. Until the document has been read once, nothing is changed:
# matches stored as paused stay paused (fail closed).
PAUSE_PROGRESS = {"desired": "drain", "rev": None, "eligible": 0, "paused": [], "pending": [], "failed": [],
                  "held": [], "recovering": [], "complete": True, "updated_at": None}
STARTUP = {"matches_loaded": False}

# ---------------- shared server heartbeat (restart recovery, server_heartbeat.py) ----------------
# One document per environment, never one per match. Until the previous backend's document has been read, this
# backend writes none of its own and every match stays held (fail closed).
HEARTBEAT = {"boot_id": str(uuid.uuid4()), "known": False, "owned": False, "ref": None, "why": None,
             "carried": 0, "failures": 0, "last_ok": None}


async def read_previous_heartbeat():
    """Read the previous backend's heartbeat, tell the game service when it stopped, then write ours.
    Raises when the previous document cannot be read (nothing is written then)."""
    hb_id = server_heartbeat.key(ENV)
    doc = await db.admin_state.find_one({"_id": hb_id})
    ref, carried, why = server_heartbeat.previous_stop(doc, games.clock())
    # Every match in progress is held at this start and measured from its reference: our first document lists
    # them all (also those not loaded yet), so a crash before they are recovered reuses the same references.
    ids = [d["id"] async for d in db.games.find(scoped_query({"status": "active"}, ENV), {"_id": 0, "id": 1})]
    carry = {gid: carried.get(gid, ref) for gid in ids if carried.get(gid, ref) is not None}
    carry.update(games.held_references())
    games.resolve_restart(ref, carried)
    HEARTBEAT.update(known=True, ref=ref, why=why, carried=len(carried))
    logger.info("restart recovery: previous backend %s (%s)", "stopped at " + server_heartbeat.iso(ref) if ref else "unknown", why)
    await write_own_heartbeat(carry)


async def write_own_heartbeat(carry=None):
    """Replace the previous document with this backend's (only after it was read)."""
    hb_id = server_heartbeat.key(ENV)
    if carry is None:
        carry = games.held_references()
    doc = server_heartbeat.fresh(ENV, HEARTBEAT["boot_id"], games.clock(), carry)
    # Every field is set: the previous backend's document is fully replaced (it was read first).
    await db.admin_state.update_one({"_id": hb_id}, {"$set": doc}, upsert=True)
    HEARTBEAT.update(owned=True, failures=0, last_ok=server_heartbeat.iso(games.clock()))


async def beat(**extra):
    """One heartbeat: this backend is alive now, and which matches it still holds after its restart."""
    now = server_heartbeat.iso(games.clock())
    result = await db.admin_state.update_one(
        {"_id": server_heartbeat.key(ENV), "boot_id": HEARTBEAT["boot_id"]},
        {"$set": {"alive_at": now, "carry": server_heartbeat.carry_of(games.held_references()), **extra}})
    if not result.matched_count:
        HEARTBEAT["owned"] = False  # replaced meanwhile (only one backend may run): written again next round
        raise RuntimeError("the heartbeat belongs to another backend")
    HEARTBEAT.update(failures=0, last_ok=now)


async def stop_gracefully():
    """Hold every match (nothing moves after this), then store the shutdown time. If it cannot be stored, the
    last beat is used at the next start (the credit is then slightly smaller, never larger)."""
    carry = games.held_references()
    try:
        await games.halt_all()
        if HEARTBEAT["owned"]:
            stopped = server_heartbeat.iso(games.clock())
            await db.admin_state.update_one(
                {"_id": server_heartbeat.key(ENV), "boot_id": HEARTBEAT["boot_id"]},
                {"$set": {"stopped_at": stopped, "alive_at": stopped, "carry": server_heartbeat.carry_of(carry)}})
    except Exception as exc:  # noqa: BLE001
        logger.warning("shutdown time not stored (%s): the last heartbeat is used", type(exc).__name__)


async def heartbeat_worker():
    while True:
        try:
            if not HEARTBEAT["known"]:
                await read_previous_heartbeat()
            elif not HEARTBEAT["owned"]:
                await write_own_heartbeat()
            else:
                await beat()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - the last confirmed beat stays (the next start credits less)
            HEARTBEAT["failures"] += 1
            if HEARTBEAT["failures"] in (1, 30):
                logger.warning("server heartbeat not stored (%s)", type(exc).__name__)
        await asyncio.sleep(server_heartbeat.INTERVAL)
_pause_pass_lock = asyncio.Lock()
_pause_pass_tasks = set()
_last_pause_failures = set()


def _desired_pause():
    """(mode, rev, hold) from the document in memory, or None while it is unknown."""
    if not MAINTENANCE["loaded"] or MAINTENANCE["doc"] is None:
        return None
    doc = MAINTENANCE["doc"]
    mode = maintenance.desired_mode(doc)
    hold = {"reason": doc.get("reason") or maintenance.DEFAULT_REASON, "maintenance_rev": doc["rev"]} if mode == "pause" else None
    return mode, doc["rev"], hold


def _maintenance_hold_for_new_match():
    wanted = _desired_pause()
    return wanted[2] if wanted and wanted[0] == "pause" else None


def _start_pause_pass():
    if _pause_pass_lock.locked():
        return  # the running pass re-reads the document before each match; the worker runs it again
    try:
        task = asyncio.create_task(run_pause_pass())
    except RuntimeError:
        return
    _pause_pass_tasks.add(task)
    task.add_done_callback(_pause_pass_tasks.discard)


async def run_pause_pass():
    global _last_pause_failures
    async with _pause_pass_lock:
        wanted = _desired_pause()
        if wanted is None:
            return PAUSE_PROGRESS
        mode, rev, hold = wanted

        def still_wanted():
            now = _desired_pause()
            return now is not None and now[0] == mode

        progress = await games.reconcile_maintenance(hold, still_wanted)
        # Matches held since the restart continue only now that the maintenance state is applied: in pause mode
        # once their maintenance hold is placed (stored, or frozen in memory and retried), in drain mode at once.
        for gid in sorted(gid for gid, g in games.games.items() if match_pause.recovering(g)):
            if not still_wanted():
                break
            game = games.games.get(gid)
            if mode == "pause" and game and game.get("status") == "active" and "maintenance" not in match_pause.holds(game):
                continue  # not paused yet: stays held, the next pass tries again
            try:
                await games.end_recovery(gid)
            except Exception as exc:  # noqa: BLE001 - still held; the next pass tries again
                logger.warning("match %s stays held after the restart (%s)", gid, type(exc).__name__)
        active = [g for g in games.games.values() if g.get("status") == "active"]
        held = sorted(g["id"] for g in active if "maintenance" in match_pause.holds(g))
        confirmed = [gid for gid in held if gid not in games.pause_unsaved]
        failed = sorted(set(progress["failed"]))
        pending = sorted({g["id"] for g in active} - set(confirmed) - set(failed)) if mode == "pause" else sorted(progress["pending"])
        complete = (not pending and not failed and len(confirmed) == len(active)) if mode == "pause" else not held
        recovering = sorted(g["id"] for g in active if match_pause.recovering(g))
        complete = complete and not recovering
        PAUSE_PROGRESS.update(desired=mode, rev=rev, eligible=len(active), paused=confirmed, pending=pending,
                              failed=failed, held=held, recovering=recovering, complete=complete,
                              updated_at=maintenance.now_iso())
        if progress["changed"]:
            await _audit_quietly(None, "maintenance_matches_paused" if mode == "pause" else "maintenance_matches_resumed",
                                 new_value={"rev": rev, "affected": progress["changed"], "failed": failed,
                                            "pending": len(pending)},
                                 reason="Maintenance pause mode" if mode == "pause" else "Maintenance pause ended")
        if failed and set(failed) != _last_pause_failures:
            await _audit_quietly(None, "maintenance_pause_failures", new_value={"rev": rev, "mode": mode, "failed": failed},
                                 reason="Some matches could not be changed yet; retried automatically")
        _last_pause_failures = set(failed)
        return PAUSE_PROGRESS


def _queue_for(tier, game_type=DEFAULT_GAME_TYPE):
    tier = tier if tier in mm_stake_queues else "free"
    if game_type != DEFAULT_GAME_TYPE:
        return mm_game_queues[(game_type, tier)]
    return mm_stake_queues[tier] if tier in mm_stake_queues else mm_queue


def _all_queues():
    """(game type, tier, queue) for every matchmaking queue of every game."""
    yield DEFAULT_GAME_TYPE, "free", mm_queue
    for tier, queue in mm_stake_queues.items():
        yield DEFAULT_GAME_TYPE, tier, queue
    for (game_type, tier), queue in mm_game_queues.items():
        yield game_type, tier, queue


def _queued_players():
    return sum(len(queue) for _, _, queue in _all_queues())


def _queued_key(uid):
    """(game type, tier) of the one queue the player is in, or None."""
    return next(((game_type, tier) for game_type, tier, queue in _all_queues() if uid in queue), None)


def _queued_tier(uid):
    key = _queued_key(uid)
    return key[1] if key else None


def _remove_from_queues(uid):
    for _, _, queue in _all_queues():
        if uid in queue:
            queue.remove(uid)


def _queue_status(uid):
    game_type, tier = _queued_key(uid)
    queue = _queue_for(tier, game_type)
    return {"queued": True, "position": queue.index(uid) + 1, "waiting": len(queue), "tier": tier,
            "game_type": game_type, "stake": tier_view(tier, game_type) if tier != "free" else None}


@api_router.post("/matchmaking/join")
async def mm_join(body: Optional[MatchmakingJoinIn] = None, member: dict = Depends(player)):
    uid = member["user_id"]
    tier = (body.tier if body else None) or "free"
    game_type = (body.game_type if body else None) or DEFAULT_GAME_TYPE
    if not matchmaking_open(game_type, ENV):
        _playable_game(game_type)  # raises 409
    refuse_new_play()
    if await games.is_busy(uid):
        raise HTTPException(409, "You are already in an active game")
    if tier != "free":
        await _require_stake_seat(member, tier, game_type)
    refuse_new_play()
    await leave_all_lobbies(uid)
    async with mm_lock:
        # Checked again under the lock with no await before the append, so a join can never land in a
        # queue after the drain or maintenance was switched on (maintenance empties the queues under
        # this lock).
        refuse_new_play()
        if _queued_key(uid) != (game_type, tier):
            _remove_from_queues(uid)
            _queue_for(tier, game_type).append(uid)
    code = await _try_match(uid, tier, game_type)
    if code:
        return {"queued": False, "room_code": code}
    if _queued_tier(uid) is None:
        return await mm_status(member)
    return _queue_status(uid)


READY_TIMEOUT = 60


async def _try_match(uid=None, tier="free", game_type=DEFAULT_GAME_TYPE):
    global mm_forming
    game = definition(game_type)
    queue = _queue_for(tier, game_type)
    async with mm_lock:
        # While draining no public lobby is formed: requeued players stay in the queue, where the deploy
        # activity check counts them (a restart drops the in-memory queue anyway). A game that was switched
        # off meanwhile forms no new table either.
        if len(queue) < game.seats or new_play_block() or not matchmaking_open(game.id, ENV):
            return None
        group = [queue.pop(0) for _ in range(game.seats)]
        mm_forming += len(group)
    try:
        random.SystemRandom().shuffle(group)
        room = {"env": ENV, "code": await new_code(), "game_type": game.id, "host_id": None, "is_public": True,
                "status": "lobby", "target": game.public_target, "turn_duration": PUBLIC_TURN_DURATION,
                "dealer_seat": secrets.randbelow(game.seats), "seats": group, "ready": {}, "created_at": now_iso()}
        if tier in mm_stake_queues:
            room["stake_tier"] = tier
        await db.rooms.insert_one(dict(room))
    finally:
        mm_forming -= len(group)
    await hub.send_many(group, {"type": "match_found", "code": room["code"], "ready_timeout": READY_TIMEOUT})
    asyncio.create_task(_ready_deadline(room["code"]))
    return room["code"] if uid in group else None


async def _ready_deadline(code):
    await asyncio.sleep(READY_TIMEOUT)
    room = await db.rooms.find_one(scoped_query({"code": code, "status": "lobby"}, ENV), {"_id": 0})
    if room:
        idle = {u for u in room["seats"] if u and not room.get("ready", {}).get(u)}
        await _dissolve_public(room, idle)


@api_router.get("/matchmaking/status")
async def mm_status(member: dict = Depends(player)):
    uid = member["user_id"]
    if _queued_key(uid):
        return _queue_status(uid)
    room = await db.rooms.find_one(scoped_query({"seats": uid, "status": "lobby", "is_public": True}, ENV),
                                   {"_id": 0, "code": 1})
    return {"queued": False, "room_code": room["code"] if room else None, "waiting": len(mm_queue)}


@api_router.post("/matchmaking/leave")
async def mm_leave(member: dict = Depends(player)):
    async with mm_lock:
        _remove_from_queues(member["user_id"])
    return {"ok": True}


# ---------------- games, history, leaderboard ----------------
@api_router.get("/spectator/games")
async def spectator_games(member: dict = Depends(player)):
    projection = {
        "_id": 0, "id": 1, "is_public": 1, "status": 1, "created_at": 1,
        "players.user_id": 1, "players.seat": 1, "players.username": 1, "players.display_name": 1,
        "players.avatar_color": 1, "players.avatar_icon": 1, "players.is_bot": 1,
        "state.phase": 1, "state.round_no": 1, "state.turn": 1, "state.scores": 1,
        "state.target": 1, "state.tricks_won": 1, "game_type": 1, "state.bid_turn": 1, "state.bidder": 1,
    }
    query = {"is_public": True, "status": "active", **of_implemented_games()}
    cursor = db.games.find(scoped_query(query, ENV), projection).sort("updated_at", -1).limit(50)
    documents = await cursor.to_list(50)
    cards = []
    for game in documents:
        if games.seat_of(game, member["user_id"]) is not None:
            continue
        game["players"] = [{**p, "online": p.get("is_bot") or hub.online(p.get("user_id"))}
                            for p in game.get("players", ())]
        cards.append(public_game_card(game, games.spectators.count(game["id"])))
    return cards


@api_router.post("/spectator/games/{game_id}/state")
async def spectator_game_state(game_id: str, body: SpectatorStateIn, member: dict = Depends(player)):
    try:
        return await games.spectator_snapshot(member["user_id"], game_id, body.invite)
    except SpectatorAccessError:
        raise HTTPException(404, "Match unavailable or spectator access denied") from None


@api_router.get("/games/{game_id}")
async def get_game(game_id: str, member: dict = Depends(player)):
    game = await games.get(game_id)
    if not game or games.seat_of(game, member["user_id"]) is None:
        raise HTTPException(404, "Game not found")
    return games.view_for(game, member["user_id"])


@api_router.post("/games/{game_id}/exit")
async def exit_game(game_id: str, member: dict = Depends(player)):
    game = await games.get(game_id)
    if not game or games.seat_of(game, member["user_id"]) is None:
        raise HTTPException(404, "Game not found")
    try:
        await games.cancel(game_id, member["user_id"])
    except MatchPaused as exc:
        raise HTTPException(409, {"code": "match_paused", "message": str(exc)}) from None
    return {"ok": True, "status": "cancelled"}


@api_router.get("/matches")
async def match_history(username: Optional[str] = None, member: dict = Depends(player)):
    uid = member["user_id"]
    if username:
        u = await db.users.find_one({"username_lower": {"$eq": username.lower(), "$type": "string"}, **IN_ENV},
                                    {"_id": 0, "user_id": 1})
        if not u:
            raise HTTPException(404, "Player not found")
        uid = u["user_id"]
    rows = await (db.matches.find({"player_ids": uid, **IN_ENV}, {"_id": 0, "profile_pending": 0})
                  .sort("finished_at", -1).limit(50).to_list(50))
    if uid == member["user_id"]:
        # Your own history also lists matches an administrator cancelled: informational only, never counted.
        rows += await cancelled_history_rows(uid)
        rows.sort(key=lambda row: row.get("finished_at") or row.get("cancelled_at") or "", reverse=True)
        rows = rows[:50]
    return [hide_medal_balances(row, member["user_id"]) for row in rows]


async def cancelled_history_rows(uid, limit=50):
    """The player's informational "Cancelled by Administrator" rows, with their own refund and its
    verified status (pending, refunded or under review). Other players' amounts are not included."""
    rows = await (db.cancelled_matches.find({"player_ids": uid, **IN_ENV}, {"_id": 0, "plan_id": 0})
                  .sort("cancelled_at", -1).limit(limit).to_list(limit))
    if not rows:
        return []
    plans = {g["id"]: g.get("settlement") or {} async for g in db.games.find(
        {"id": {"$in": [r["game_id"] for r in rows]}, **IN_ENV},
        {"_id": 0, "id": 1, "settlement.status": 1, "settlement.players": 1})}
    for row in rows:
        plan = plans.get(row["game_id"]) or {}
        amount = (row.pop("refunds", None) or {}).get(uid)
        mine = next((p for p in plan.get("players") or [] if p.get("user_id") == uid), None)
        if not amount:
            row["refund"] = None
        elif mine and mine.get("coin_action") == "refund":
            row["refund"] = {"amount": amount, "status": refund_status(plan)}
        else:
            row["refund"] = {"amount": amount, "status": "under_review"}
    return rows


def hide_medal_balances(row, viewer_id):
    """Match rows show every player's medal changes but only the viewer's own lifetime balance."""
    if isinstance(row.get("medals"), dict):
        row = {**row, "medals": private_view(row["medals"], viewer_id)}
    return row


@api_router.get("/leaderboard")
async def leaderboard(by: Literal["wins", "medals", "bidding"] = "wins", page: int = 1, page_size: int = 20,
                      league: Optional[str] = None, member: dict = Depends(player)):
    """wins: Dehla Pakad's ranking (its own wins); bidding: Bidding's; medals: the overall medal ranking of
    both games."""
    if by == "medals":
        return await medal_leaderboard(member, page, page_size, league)
    if by == "bidding":
        return await bidding_leaderboard(member)
    return await wins_leaderboard(member)


# Wins in both games, for the overall medal ranking (players without a game's statistics count 0).
ALL_WINS = {"$add": [{"$ifNull": ["$stats.wins", 0]}, {"$ifNull": ["$game_stats.bidding.stats.wins", 0]}]}


# Human accounts that may be ranked: bots never have accounts; restricted accounts are left out.
def _ranked_players():
    return {"username": {"$ne": None}, "account_status": {"$nin": ["banned", "suspended"]}, **IN_ENV}


async def medal_leaderboard(member, page=1, page_size=20, league=None):
    """Lifetime-medal ranking with server-side pagination and an optional league filter. Ranks are
    global (a league filter shows that league's slice of the global order)."""
    page = max(1, min(int(page or 1), 1000))
    page_size = max(5, min(int(page_size or 20), 50))
    query = _ranked_players()
    offset = 0
    if league:
        if league not in leagues.LEAGUE_RANK:
            raise HTTPException(400, "Unknown league")
        low, high = leagues.league_range(league)
        bounds = {"$gte": low, **({"$lte": high} if high is not None else {})}
        if low == 0:  # Bronze also holds players with no medals field yet
            query["$or"] = [{"medals": bounds}, {"medals": None}]
        else:
            query["medals"] = bounds
        if high is not None:  # everyone above this league ranks ahead of it
            offset = await db.users.count_documents({**_ranked_players(), "medals": {"$gt": high}})
    total = await db.users.count_documents(query)
    # Lifetime medals, then wins in both games, then the account (stable).
    docs = await db.users.aggregate([
        {"$match": query}, {"$addFields": {"all_wins": ALL_WINS}},
        {"$sort": {"medals": -1, "all_wins": -1, "user_id": 1}},
        {"$skip": (page - 1) * page_size}, {"$limit": page_size}, {"$project": {"_id": 0, "all_wins": 0}},
    ]).to_list(page_size)
    rows = []
    for i, d in enumerate(docs):
        p = public_user(d)
        st = p["stats"]
        bidding_wins = int((((d.get("game_stats") or {}).get("bidding") or {}).get("stats") or {}).get("wins") or 0)
        rows.append({**p, "rank": offset + (page - 1) * page_size + i + 1,
                     "win_rate": round(100 * st["wins"] / st["games_played"]) if st["games_played"] else 0,
                     # Wins in both games: the ranking's tie-breaker after medals.
                     "all_wins": int(st["wins"] or 0) + bidding_wins})
    # Your own global rank: everyone ahead of you in exactly the order above (medals, then wins in both games,
    # then user id; like MongoDB, a missing medal total sorts below every number), counted on the server.
    await medals.ensure(member["user_id"])
    me = await db.users.find_one({"user_id": member["user_id"], **IN_ENV}, {"_id": 0}) or {}
    mine = int(me.get("medals") or 0)
    my_wins = (int((me.get("stats") or {}).get("wins") or 0)
               + int((((me.get("game_stats") or {}).get("bidding") or {}).get("stats") or {}).get("wins") or 0))
    ahead = await db.users.count_documents({**_ranked_players(), "medals": {"$gt": mine}})
    tied = await db.users.aggregate([
        {"$match": {**_ranked_players(), "medals": mine}}, {"$addFields": {"all_wins": ALL_WINS}},
        {"$match": {"$or": [{"all_wins": {"$gt": my_wins}},
                            {"all_wins": my_wins, "user_id": {"$lt": member["user_id"]}}]}},
        {"$count": "n"},
    ]).to_list(1)
    my_rank = ahead + (tied[0]["n"] if tied else 0) + 1
    my_league = leagues.public_league(mine)
    in_view = not league or league == my_league["id"]
    return {"by": "medals", "league": league, "page": page, "page_size": page_size, "total": total,
            "pages": max(1, -(-total // page_size)), "rows": rows,
            "me": {"rank": my_rank, "medals": mine, "league": my_league,
                   "page": ((my_rank - offset - 1) // page_size + 1) if in_view else None}}


async def bidding_leaderboard(member: dict):
    """Top 50 Bidding players: most Bidding wins, then fewer Bidding matches, then the account. Only Bidding's
    own statistics (competitive matches; practice matches never count)."""
    query = {**_ranked_players(), "game_stats.bidding.stats.games_played": {"$gt": 0}}
    order = [("game_stats.bidding.stats.wins", -1), ("game_stats.bidding.stats.games_played", 1), ("user_id", 1)]
    docs = await db.users.find(query, {"_id": 0}).sort(order).limit(50).to_list(50)
    rows = []
    for i, d in enumerate(docs):
        own = bidding_view(d)
        rows.append({**public_user(d), "rank": i + 1, "bidding": own["stats"], "win_rate": own["stats"]["win_rate"],
                     "best_win_streak": own["best_win_streak"]})
    return rows


async def wins_leaderboard(member: dict):
    """Top 50 by match wins. Every row also carries lifetime medals and the league."""
    query = {"username": {"$ne": None}, **IN_ENV}
    order = [("stats.wins", -1), ("stats.games_played", 1)]
    docs = await db.users.find(query, {"_id": 0}).sort(order).limit(50).to_list(50)
    out = []
    for i, d in enumerate(docs):
        p = public_user(d)
        st = p["stats"]
        out.append({**p, "rank": i + 1, "win_rate": round(100 * st["wins"] / st["games_played"]) if st["games_played"] else 0})
    return out


# ---------------- admin ----------------
class RoleIn(BaseModel):
    model_config = {"extra": "forbid"}
    role: str = Field(min_length=1, max_length=20)
    # Optional for API compatibility; the admin interface always asks for one.
    reason: Optional[str] = Field(None, max_length=300)


def require_role_manager():
    """Role changes: the role-management permission and a tight rate limit (recent sign-in is checked next)."""
    async def check(request: Request, member: dict = Depends(current_member)) -> dict:
        if not allow_admin_request(member["user_id"], "role-change", limit=10):
            raise HTTPException(status_code=429, detail="Too many administrative requests")
        if not member_can(member, "admin:roles:manage"):
            await audit_admin_denial(request, member["user_id"], reason="Missing required permission")
            raise HTTPException(status_code=403, detail="Not allowed")
        return member
    return check


def _role_view(user):
    staff = staff_role_of(user)
    return staff if staff is not None else effective_role(user.get("role"))


@api_router.get("/users")
async def list_users(admin: dict = Depends(require_permission("admin:administrators:read"))):
    people = await db.users.find(IN_ENV, {"_id": 0}).to_list(1000)
    can_manage = member_can(admin, "admin:roles:manage")
    if STAFF_STATE["migrated"]:
        roles = list(ASSIGNABLE_STAFF_ROLES) if can_manage else []
    else:
        roles = [r for r in ROLES if RANK[r] <= RANK[admin["role"]]] if can_manage else []
    return {"mode": STAFF_STATE["mode"], "can_manage": can_manage, "roles": roles,
            "role_labels": STAFF_ROLE_LABELS if STAFF_STATE["migrated"] else {},
            "owner_user_id": STAFF_STATE["owner_user_id"] if STAFF_STATE["migrated"] else None,
            "users": [{**public_user(p), "role": _role_view(p)} for p in people]}


@api_router.patch("/users/{user_id}/role")
async def set_role(user_id: str, body: RoleIn, request: Request, admin: dict = Depends(require_role_manager())):
    await require_recent_auth(request, admin["user_id"], target_type="player", target_id=user_id)
    async with admin_role_update_lock():
        if STAFF_STATE["migrated"]:
            return await _set_staff_role_locked(user_id, body, request, admin)
        return await _set_role_locked(user_id, body, request, admin)


async def _revoke_lost_privileges(user_id, before, after):
    _health_admin_role_cache.pop(user_id, None)
    voice_service.invalidate_user(user_id)  # any role change: never reuse a cached voice authorization read
    if "admin:spectate" in before and "admin:spectate" not in after:
        await games.revoke_admin_spectators(user_id)
        await voice_service.revoke_admin_user(user_id)
        return
    await _end_unpermitted_grants(user_id, after)


async def _end_unpermitted_grants(user_id, permissions):
    """End private-card and admin-voice access the account no longer has permission for."""
    if "admin:cards:view" not in permissions:
        await games._end_privileged(games.privileged.matching(uid=user_id, kind="cards"), "permission revoked")
    if "admin:voice" not in permissions:
        await games._end_privileged(games.privileged.matching(uid=user_id, kind="voice"), "permission revoked")
        await voice_service.revoke_admin_user(user_id)


async def _set_staff_role_locked(user_id: str, body: RoleIn, request: Request, admin: dict):
    target = await db.users.find_one({"user_id": user_id, **IN_ENV}, {"_id": 0})
    if target is None:
        await audit_admin_denial(request, admin["user_id"], target_type="player", target_id=user_id,
                                 reason="Role target not found", action="role_change_denied")
        raise HTTPException(status_code=404, detail="Not found")
    current = staff_role_of(target)
    actor_permissions = admin.get("permissions")
    if actor_permissions is None:
        actor_permissions = permissions_of(admin)
    denial = staff_role_change_denial(admin["user_id"], user_id, actor_permissions, current, body.role)
    if denial:
        await audit_admin_denial(request, admin["user_id"], target_type="player", target_id=user_id,
                                 reason=denial, action="role_change_denied")
        raise HTTPException(status_code=403, detail=denial)
    legacy = LEGACY_ROLE_FOR_STAFF[body.role]
    stamp = staff_roles.now_iso()
    update = ({"$set": {"role": legacy, "staff_role_updated_at": stamp}, "$unset": {"staff_role": ""}}
              if body.role == "member"
              else {"$set": {"role": legacy, "staff_role": body.role, "staff_role_updated_at": stamp}})
    reason = (body.reason or "").strip() or "Administrative role update"
    await _audit_role_change_requested(admin, user_id, reason, current, body.role)
    # Compare-and-set on what was read, so a concurrent change (another release) is never overwritten.
    result = await db.users.update_one({"user_id": user_id, **IN_ENV, "role": target.get("role"),
                                        "staff_role": target.get("staff_role")}, update)
    if result.matched_count == 0:
        await audit_admin_denial(request, admin["user_id"], target_type="player", target_id=user_id,
                                 reason="Role changed concurrently", action="role_change_denied")
        raise HTTPException(status_code=409, detail="The role changed meanwhile; reload and try again")
    after_doc = {**target, "role": legacy, "staff_role": None if body.role == "member" else body.role}
    await _revoke_lost_privileges(user_id, permissions_of(target), permissions_of(after_doc))
    await _audit_role_changed(admin, user_id, reason, current, body.role)
    return {"user_id": user_id, "role": body.role}


async def _audit_role_change_requested(admin, user_id, reason, previous, new):
    # Written before the change. If it cannot be written the change is not made (the error propagates).
    await games.audit_admin(admin["user_id"], "role_change_requested", target_type="player", target_id=user_id,
                            reason=reason, previous_value=previous, new_value=new)


async def _audit_role_changed(admin, user_id, reason, previous, new):
    # The change is already stored and the request record exists; a failure here is logged, not raised.
    try:
        await games.audit_admin(admin["user_id"], "role_changed", target_type="player", target_id=user_id,
                                reason=reason, previous_value=previous, new_value=new)
    except Exception as exc:  # noqa: BLE001
        logger.warning("role change stored; completion audit record failed (%s)", type(exc).__name__)


async def _set_role_locked(user_id: str, body: RoleIn, request: Request, admin: dict):
    target = await db.users.find_one({"user_id": user_id, **IN_ENV}, {"_id": 0})
    if target is None:
        await audit_admin_denial(request, admin["user_id"], target_type="player", target_id=user_id,
                                 reason="Role target not found", action="role_change_denied")
        raise HTTPException(status_code=404, detail="Not found")
    current_role = effective_role(target.get("role"))
    admin_count = (await db.users.count_documents({"role": "admin", **IN_ENV})
                   if current_role == "admin" and body.role != "admin" else 0)
    denial = role_change_denial(admin["user_id"], user_id, admin["role"], current_role, body.role, admin_count)
    if denial:
        await audit_admin_denial(request, admin["user_id"], target_type="player", target_id=user_id,
                                 reason=denial, action="role_change_denied")
        raise HTTPException(status_code=409 if denial == "Keep at least one admin" else 403, detail=denial)
    reason = (body.reason or "").strip() or "Administrative role update"
    await _audit_role_change_requested(admin, user_id, reason, current_role, body.role)
    result = await db.users.update_one({"user_id": user_id, **IN_ENV}, {"$set": {"role": body.role}})
    if result.matched_count == 0:
        await audit_admin_denial(request, admin["user_id"], target_type="player", target_id=user_id,
                                 reason="Role target not found", action="role_change_denied")
        raise HTTPException(status_code=404, detail="Not found")
    await _revoke_lost_privileges(user_id, permissions_of(target), permissions_of({**target, "role": body.role}))
    await _audit_role_changed(admin, user_id, reason, current_role, body.role)
    return {"user_id": user_id, "role": body.role}


class SuspendPlayerIn(BaseModel):
    model_config = {"extra": "forbid"}
    duration_hours: Literal[1, 6, 24, 72, 168, 720]
    reason: str = Field(min_length=1, max_length=500)


class PlayerReasonIn(BaseModel):
    model_config = {"extra": "forbid"}
    reason: str = Field(min_length=1, max_length=500)


class PlayerNoteIn(BaseModel):
    model_config = {"extra": "forbid"}
    content: str = Field(min_length=1, max_length=2000)


PLAYER_SORTS = {
    "registered_desc": [("created_at", -1), ("user_id", 1)],
    "registered_asc": [("created_at", 1), ("user_id", 1)],
    "username_asc": [("username_lower", 1), ("user_id", 1)],
    "games_desc": [("stats.games_played", -1), ("user_id", 1)],
    "wins_desc": [("stats.wins", -1), ("user_id", 1)],
    "last_active_desc": [("last_seen", -1), ("user_id", 1)],
    "last_active_asc": [("last_seen", 1), ("user_id", 1)],
}


def _validate_player_id(player_id):
    if not isinstance(player_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", player_id):
        raise HTTPException(status_code=422, detail="Invalid player ID")
    return player_id


def _player_status_filter(status, now_iso_value):
    if status == "banned":
        return {"account_status": "banned"}
    if status == "suspended":
        return {"account_status": "suspended", "$or": [
            {"account_restriction.expires_at": {"$gt": now_iso_value}},
            {"account_restriction.expires_at": {"$exists": False}},
            {"account_restriction.expires_at": None},
        ]}
    if status == "active":
        return {"$or": [
            {"account_status": {"$exists": False}},
            {"account_status": None},
            {"account_status": "active"},
            {"account_status": "suspended", "account_restriction.expires_at": {"$lte": now_iso_value}},
        ]}
    return None


def _nonnegative_count(value):
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not math.isfinite(value) or value < 0):
        return None
    return int(value)


def _admin_progression(user):
    stored = user.get("progression") if isinstance(user.get("progression"), dict) else {}
    xp = stored.get("xp")
    stats = user.get("stats") if isinstance(user.get("stats"), dict) else {}
    has_source_counters = all(
        key in stats and isinstance(stats[key], (int, float)) and not isinstance(stats[key], bool)
        and math.isfinite(stats[key]) and stats[key] >= 0
        for key in ("games_played", "wins")
    )
    if isinstance(xp, int) and not isinstance(xp, bool) and xp >= 0:
        return public_progression(user)
    if has_source_counters:
        return public_progression(user)
    return {
        "level": None, "xp": None, "xp_in_level": None, "xp_to_next_level": None,
        "progress_percent": None, "current_win_streak": stored.get("current_win_streak"),
        "best_win_streak": stored.get("best_win_streak"),
    }


def _admin_player_row(user, *, now=None):
    raw_stats = user.get("stats") if isinstance(user.get("stats"), dict) else {}
    stats = {key: _nonnegative_count(raw_stats[key]) if key in raw_stats else None for key in EMPTY_STATS}
    progression = _admin_progression(user)
    restriction = _stored_account_restriction(user)
    status = "active"
    if restriction:
        restriction_type = restriction.get("type")
        if restriction_type == "suspended":
            status = "suspended"
        else:
            status = "banned"
    expires_at = _as_utc_datetime((restriction or {}).get("expires_at"))
    if status == "suspended" and expires_at and expires_at <= (now or datetime.now(timezone.utc)):
        status = "active"
    return {
        "user_id": user["user_id"], "username": user.get("username"),
        "display_name": user.get("display_name") or user.get("username"),
        "avatar_color": user.get("avatar_color"), "avatar_icon": user.get("avatar_icon"),
        "created_at": user.get("created_at"), "account_status": status,
        "level": progression["level"], "xp": progression["xp"],
        "games_played": stats.get("games_played"), "wins": stats.get("wins"),
        "losses": stats.get("losses"), "draws": stats.get("draws"),
        "last_active_at": user.get("last_seen"), "online": hub.online(user["user_id"]),
    }


def _safe_moderation_reason(value):
    reason = str(value or "").strip()
    reason = re.sub(r"(?i)\bmongodb(?:\+srv)?://\S+", "[redacted connection string]", reason)
    reason = re.sub(r"(?i)\b(?:sk|pk)_(?:test|live)_[A-Za-z0-9_-]+", "[redacted credential]", reason)
    reason = re.sub(r"(?i)\bbearer\s+[A-Za-z0-9._~-]+", "Bearer [redacted]", reason)
    reason = re.sub(r"(?i)\b(?:token|password|secret|api[_-]?key)\s*[:=]\s*[^\s,;]+", "[redacted credential]", reason)
    return reason[:500]


async def _admin_player_or_404(player_id):
    _validate_player_id(player_id)
    user = await db.users.find_one({"user_id": player_id, **IN_ENV}, {"_id": 0})
    if not user:
        raise HTTPException(status_code=404, detail="Player not found")
    return user


async def _player_audit_event(admin, player_id, action, reason, previous_status, new_status, *, expires_at=None):
    timestamp = now_iso()
    event = {
        "id": str(uuid.uuid4()), "env": ENV, "action": action,
        "actor_id": admin["user_id"], "actor_name": admin.get("display_name") or admin.get("username"),
        "target_user_id": player_id, "reason": reason, "timestamp": timestamp,
        "previous_status": previous_status, "new_status": new_status,
        "expires_at": expires_at,
    }
    update = {"$set": {"account_status": new_status}, "$push": {"moderation_history": event}}
    if new_status == "active":
        update["$unset"] = {"account_restriction": ""}
    else:
        update["$set"]["account_restriction"] = {
            "type": new_status, "reason": reason, "actor_id": admin["user_id"],
            "started_at": timestamp, "expires_at": expires_at,
        }
    result = await db.users.update_one({"user_id": player_id, **IN_ENV}, update)
    if result.matched_count != 1:
        raise HTTPException(status_code=404, detail="Player not found")

    try:
        await games.audit_admin(
            admin["user_id"], f"player_{action}", target_type="player", target_id=player_id,
            reason=reason, previous_value={"status": previous_status},
            new_value={"status": new_status, "expires_at": expires_at},
        )
    except Exception as exc:
        # The player document contains the durable moderation event as well, so
        # history is preserved if the general audit collection is unavailable.
        logger.error("Player moderation audit persistence failed (%s)", type(exc).__name__)
    return event


async def _deny_player_moderation(request, admin, player_id, reason, *, status_code=403):
    await audit_admin_denial(request, admin["user_id"], target_type="player", target_id=player_id,
                             reason=reason, action="player_moderation_denied")
    raise HTTPException(status_code=status_code, detail=reason)


async def _player_target_or_deny(request, admin, player_id, *, action="player_moderation_denied"):
    try:
        return await _admin_player_or_404(player_id)
    except HTTPException as exc:
        if exc.status_code == 404:
            await audit_admin_denial(request, admin["user_id"], target_type="player", target_id=player_id,
                                     reason="Player not found in the active environment", action=action)
        raise


async def _close_player_sockets(player_id, restriction):
    await voice_service.leave_user(player_id)
    payload = {
        "type": "account_restricted", "message": _restriction_message(restriction),
        "expires_at": restriction.get("expires_at"),
    }
    sockets = list(hub.sockets.get(player_id, ()))
    for socket in sockets:
        ws_outbox.send(socket, payload)
    # Each connection: its queued messages and this notice first (bounded), then the close. Never waits longer
    # than ws_outbox.CLOSE_TIMEOUT + CLOSE_FLUSH_SECONDS for a stalled connection.
    await asyncio.gather(*(ws_outbox.outbox_for(socket).aclose(4423, flush_timeout=CLOSE_FLUSH_SECONDS)
                           for socket in sockets), return_exceptions=True)


@api_router.get("/admin/players")
async def admin_player_directory(
    q: Optional[str] = Query(None, max_length=80),
    status: Optional[str] = Query(None),
    registered_after: Optional[datetime] = Query(None),
    registered_before: Optional[datetime] = Query(None),
    sort: str = Query("registered_desc"),
    offset: int = Query(0, ge=0, le=1_000_000),
    limit: int = Query(25, ge=1, le=100),
    admin: dict = Depends(require_player_permission("player:read")),
):
    if status not in (None, "active", "suspended", "banned"):
        raise HTTPException(status_code=422, detail="Invalid account status filter")
    if sort not in PLAYER_SORTS:
        raise HTTPException(status_code=422, detail="Invalid player sort")
    after = _as_utc_datetime(registered_after)
    before = _as_utc_datetime(registered_before)
    if after and before and after > before:
        raise HTTPException(status_code=422, detail="Registration start must be before the end")

    clauses = [dict(IN_ENV)]
    if q and q.strip():
        term = re.escape(q.strip())
        clauses.append({"$or": [
            {"username_lower": {"$regex": f"^{term.lower()}", "$type": "string"}},
            {"username": {"$regex": f"^{term}", "$options": "i"}},
            {"user_id": {"$regex": f"^{term}"}},
        ]})
    if status:
        clauses.append(_player_status_filter(status, now_iso()))
    if after or before:
        created_range = {}
        if after:
            created_range["$gte"] = _iso_utc(after)
        if before:
            created_range["$lte"] = _iso_utc(before)
        clauses.append({"created_at": created_range})
    query = {"$and": clauses}
    projection = {
        "_id": 0, "user_id": 1, "username": 1, "username_lower": 1,
        "display_name": 1, "avatar_color": 1, "avatar_icon": 1,
        "created_at": 1, "last_seen": 1, "stats": 1, "progression": 1,
        "account_status": 1, "account_restriction.type": 1, "account_restriction.expires_at": 1,
    }
    total = await db.users.count_documents(query)
    users = await db.users.find(query, projection).sort(PLAYER_SORTS[sort]).skip(offset).limit(limit).to_list(limit)
    now = datetime.now(timezone.utc)
    return {"items": [_admin_player_row(user, now=now) for user in users],
            "total": total, "offset": offset, "limit": limit, "sort": sort}


@api_router.get("/admin/players/{player_id}")
async def admin_player_detail(player_id: str, admin: dict = Depends(require_player_permission("player:read"))):
    user = await _admin_player_or_404(player_id)
    restriction = await _active_account_restriction(player_id, _stored_account_restriction(user))
    status = restriction.get("type") if restriction else "active"
    projection = {
        "_id": 0, "id": 1, "game_id": 1, "is_public": 1, "has_bots": 1,
        "scores": 1, "target": 1, "winner_team": 1, "finished_at": 1,
        "started_at": 1, "duration_seconds": 1,
        "players.user_id": 1, "players.username": 1, "players.display_name": 1,
        "players.team": 1, "players.seat": 1, "players.is_bot": 1,
    }
    match_docs = await db.matches.find({"player_ids": player_id, **IN_ENV}, projection).sort(
        "finished_at", -1).limit(25).to_list(25)
    matches = []
    for match in match_docs:
        own_player = next((player for player in match.get("players", ()) if player.get("user_id") == player_id), None)
        team = own_player.get("team") if own_player else None
        winner = match.get("winner_team")
        valid_winner = isinstance(winner, int) and not isinstance(winner, bool) and winner in (0, 1)
        outcome = ("unknown" if "winner_team" not in match else "draw") if not valid_winner else (
            "unknown" if team not in (0, 1) else "win" if team == winner else "loss"
        )
        matches.append({
            "id": match.get("id") or match.get("game_id"), "finished_at": match.get("finished_at"),
            "started_at": match.get("started_at"), "duration_seconds": match.get("duration_seconds"),
            "is_public": bool(match.get("is_public")), "has_bots": bool(match.get("has_bots")),
            "scores": match.get("scores") if isinstance(match.get("scores"), list) else None,
            "target": match.get("target"), "winner_team": winner, "player_team": team,
            "outcome": outcome, "players": [
                {"username": player.get("username"), "display_name": player.get("display_name"),
                 "team": player.get("team"), "is_bot": bool(player.get("is_bot"))}
                for player in match.get("players", ())
            ],
        })

    raw_stats = user.get("stats") if isinstance(user.get("stats"), dict) else {}
    stats = {key: _nonnegative_count(raw_stats[key]) if key in raw_stats else None for key in EMPTY_STATS}
    games_played = stats["games_played"]
    progression = user.get("progression") or {}
    duration_count = _nonnegative_count(progression.get("match_duration_count"))
    duration_total = progression.get("match_duration_seconds_total")
    average_duration = None
    if (duration_count and isinstance(duration_total, (int, float)) and not isinstance(duration_total, bool)
            and math.isfinite(duration_total) and duration_total >= 0):
        average_duration = duration_total / duration_count

    can_view_moderation = member_can(admin, "player:moderate")
    moderation_history = [
        event for event in user.get("moderation_history", ())
        if can_view_moderation and isinstance(event, dict) and event.get("env") == ENV
    ]
    moderation_history.sort(key=lambda event: event.get("timestamp") or "", reverse=True)
    notes = []
    if member_can(admin, "player:notes:write"):
        notes = await db.admin_player_notes.find(
            {"target_user_id": player_id, **IN_ENV}, {"_id": 0, "id": 1, "target_user_id": 1,
             "author_id": 1, "content": 1, "created_at": 1, "env": 1},
        ).sort("created_at", -1).limit(100).to_list(100)
    author_ids = {note.get("author_id") for note in notes if note.get("author_id")}
    author_users = await users_by_ids(author_ids)
    safe_notes = [{
        "id": note.get("id"), "author_id": note.get("author_id"),
        "author_name": (author_users.get(note.get("author_id")) or {}).get("display_name")
                       or (author_users.get(note.get("author_id")) or {}).get("username") or "Staff member",
        "created_at": note.get("created_at"), "content": note.get("content"), "env": note.get("env"),
    } for note in notes]

    actor_ids = {event.get("actor_id") for event in moderation_history
                 if event.get("actor_id") and event.get("actor_id") != "system"}
    actor_users = await users_by_ids(actor_ids)
    safe_moderation_history = [{
        "id": event.get("id"), "action": event.get("action"),
        "actor_id": event.get("actor_id"),
        "actor_name": event.get("actor_name") or (actor_users.get(event.get("actor_id")) or {}).get("username") or "System",
        "reason": event.get("reason"), "timestamp": event.get("timestamp"),
        "expires_at": event.get("expires_at"), "previous_status": event.get("previous_status"),
        "new_status": event.get("new_status"),
    } for event in moderation_history]

    activity = ([{"kind": "registration", "timestamp": user.get("created_at"), "summary": "Player registered"}]
                if user.get("created_at") else [])
    activity.extend({"kind": "match", "timestamp": match.get("finished_at"),
                     "summary": f"Completed a match · {match['outcome']}"} for match in matches)
    activity.extend({"kind": "moderation", "timestamp": event.get("timestamp"),
                     "summary": f"Account {event.get('new_status') or event.get('action')}"}
                    for event in safe_moderation_history)
    activity.sort(key=lambda item: item.get("timestamp") or "", reverse=True)
    recent_performance = [match["outcome"] for match in matches[:5]]
    win_percent = (round(100 * stats["wins"] / games_played, 1)
                   if games_played and stats["wins"] is not None else None)
    return {
        "player": {
            "user_id": user["user_id"], "username": user.get("username"),
            "display_name": user.get("display_name") or user.get("username"),
            "avatar_color": user.get("avatar_color"), "avatar_icon": user.get("avatar_icon"),
            "created_at": user.get("created_at"), "last_active_at": user.get("last_seen"),
            "account_status": status,
        },
        "statistics": {
            "games_played": games_played, "wins": stats.get("wins"), "losses": stats.get("losses"),
            "draws": stats.get("draws"), "win_percent": win_percent,
            "average_match_duration_seconds": average_duration,
            "team_tricks_won": progression.get("team_tricks_won"),
        },
        "progression": _admin_progression(user),
        "achievements": achievement_cards(stats, progression, user.get("achievement_unlocks")),
        "recent_performance": recent_performance, "recent_activity": activity[:20],
        "match_history": matches, "moderation_history": safe_moderation_history,
        "internal_notes": safe_notes,
    }


@api_router.post("/admin/players/{player_id}/notes")
async def admin_add_player_note(player_id: str, body: PlayerNoteIn, request: Request,
                                admin: dict = Depends(require_player_permission("player:notes:write"))):
    player_id = _validate_player_id(player_id)
    user = await _player_target_or_deny(request=request, admin=admin, player_id=player_id,
                                        action="player_note_denied")
    if not user:
        raise HTTPException(status_code=404, detail="Player not found")
    content = body.content.strip()
    if not content:
        await audit_admin_denial(request, admin["user_id"], target_type="player", target_id=player_id,
                                 reason="Internal note content is required", action="player_note_denied")
        raise HTTPException(status_code=422, detail="Note content is required")
    if not allow_admin_request(admin["user_id"], "player-notes", limit=20):
        await audit_admin_denial(request, admin["user_id"], target_type="player", target_id=player_id,
                                 reason="Player note rate limit exceeded", action="player_note_denied")
        raise HTTPException(status_code=429, detail="Too many player notes")
    note = {
        "id": str(uuid.uuid4()), "env": ENV, "target_user_id": player_id,
        "author_id": admin["user_id"], "content": content, "created_at": now_iso(),
    }
    await db.admin_player_notes.insert_one(dict(note))
    try:
        await games.audit_admin(admin["user_id"], "player_note_added", target_type="player", target_id=player_id,
                                reason="Internal administrator note added")
    except Exception as exc:
        logger.error("Player note audit persistence failed (%s)", type(exc).__name__)
    return {"id": note["id"], "author_id": note["author_id"], "author_name": admin.get("display_name") or admin.get("username") or "Staff member",
            "content": note["content"], "created_at": note["created_at"], "env": ENV}


@api_router.post("/admin/players/{player_id}/suspend")
async def admin_suspend_player(player_id: str, body: SuspendPlayerIn, request: Request,
                               admin: dict = Depends(require_player_permission("player:moderate"))):
    player_id = _validate_player_id(player_id)
    reason = _safe_moderation_reason(body.reason)
    if not reason:
        await _deny_player_moderation(request, admin, player_id, "A suspension reason is required", status_code=422)
    if player_id == admin["user_id"]:
        await _deny_player_moderation(request, admin, player_id, "Staff cannot suspend their own account")
    if not allow_admin_request(admin["user_id"], "player-moderation", limit=10):
        raise HTTPException(status_code=429, detail="Too many player moderation actions")
    async with admin_role_update_lock(f"player-moderation:{player_id}", "Player moderation is busy; retry shortly"):
        user = await _player_target_or_deny(request, admin, player_id)
        restriction = await _active_account_restriction(player_id, _stored_account_restriction(user))
        if restriction:
            await _deny_player_moderation(request, admin, player_id, "Player already has an active restriction", status_code=409)
        now = datetime.now(timezone.utc)
        expires_at = _iso_utc(now + timedelta(hours=body.duration_hours))
        event = await _player_audit_event(admin, player_id, "suspended", reason, "active", "suspended", expires_at=expires_at)
    await _close_player_sockets(player_id, {"type": "suspended", "reason": reason, "expires_at": expires_at})
    return {"ok": True, "account_status": "suspended", "expires_at": expires_at, "event_id": event["id"]}


@api_router.post("/admin/players/{player_id}/ban")
async def admin_ban_player(player_id: str, body: PlayerReasonIn, request: Request,
                           admin: dict = Depends(require_player_permission("player:ban"))):
    player_id = _validate_player_id(player_id)
    reason = _safe_moderation_reason(body.reason)
    if not reason:
        await _deny_player_moderation(request, admin, player_id, "A ban reason is required", status_code=422)
    if player_id == admin["user_id"]:
        await _deny_player_moderation(request, admin, player_id, "Staff cannot ban their own account")
    if not allow_admin_request(admin["user_id"], "player-moderation", limit=10):
        raise HTTPException(status_code=429, detail="Too many player moderation actions")
    async with admin_role_update_lock(f"player-moderation:{player_id}", "Player moderation is busy; retry shortly"):
        user = await _player_target_or_deny(request, admin, player_id)
        restriction = await _active_account_restriction(player_id, _stored_account_restriction(user))
        if restriction:
            await _deny_player_moderation(request, admin, player_id, "Player already has an active restriction", status_code=409)
        event = await _player_audit_event(admin, player_id, "banned", reason, "active", "banned")
    await _close_player_sockets(player_id, {"type": "banned", "reason": reason, "expires_at": None})
    return {"ok": True, "account_status": "banned", "event_id": event["id"]}


@api_router.post("/admin/players/{player_id}/unban")
async def admin_unban_player(player_id: str, body: PlayerReasonIn, request: Request,
                             admin: dict = Depends(require_player_permission("player:ban"))):
    player_id = _validate_player_id(player_id)
    reason = _safe_moderation_reason(body.reason)
    if not reason:
        await _deny_player_moderation(request, admin, player_id, "An unban reason is required", status_code=422)
    if player_id == admin["user_id"]:
        await _deny_player_moderation(request, admin, player_id, "Staff cannot change their own restriction")
    if not allow_admin_request(admin["user_id"], "player-moderation", limit=10):
        raise HTTPException(status_code=429, detail="Too many player moderation actions")
    async with admin_role_update_lock(f"player-moderation:{player_id}", "Player moderation is busy; retry shortly"):
        user = await _player_target_or_deny(request, admin, player_id)
        restriction = await _active_account_restriction(player_id, _stored_account_restriction(user))
        if not restriction:
            await _deny_player_moderation(request, admin, player_id, "Player has no active restriction", status_code=409)
        previous_status = restriction.get("type")
        event = await _player_audit_event(admin, player_id, "unbanned", reason, previous_status, "active")
    return {"ok": True, "account_status": "active", "event_id": event["id"]}


def _iso_utc(value):
    return value.isoformat(timespec="milliseconds").replace("+00:00", "Z")


async def _admin_daily_counts(collection, date_field, start, end, extra_filter=None):
    match = {date_field: {"$gte": _iso_utc(start), "$lt": _iso_utc(end)}}
    if extra_filter:
        match.update(extra_filter)
    pipeline = [
        {"$match": match},
        {"$project": {"day": {"$substrCP": [f"${date_field}", 0, 10]}}},
        {"$group": {"_id": "$day", "count": {"$sum": 1}}},
        {"$sort": {"_id": 1}},
    ]
    return await collection.aggregate(pipeline).to_list(32)


@api_router.get("/admin/system-health")
async def admin_system_health(
    admin: dict = Depends(require_system_health_admin()),
):
    """Return secret-free, read-only diagnostics for explicitly authorized admins."""
    try:
        await asyncio.wait_for(
            games.audit_admin(admin["user_id"], "system_health_viewed", target_type="system_health"),
            timeout=1,
        )
    except Exception as exc:
        # Diagnostics remain useful while Mongo is unavailable; never return its
        # exception text because drivers may include hosts or connection details.
        logger.warning("System health access by admin %s could not be persisted (%s)",
                       admin.get("user_id"), type(exc).__name__)

    try:
        await asyncio.wait_for(db.command("ping"), timeout=3)
        database_status = "healthy"
        database_available = True
    except Exception as exc:
        logger.warning("System health MongoDB ping failed (%s)", type(exc).__name__)
        database_status = "critical"
        database_available = False

    indexes = await _verify_declared_indexes(database_available)
    spectator_index = next(
        item for item in indexes["items"] if item["declared"]["name"] == "expires_ttl"
    )
    index_initialization = {
        **INDEX_INITIALIZATION_STATE,
        "failures": [dict(failure) for failure in INDEX_INITIALIZATION_STATE["failures"]],
    }
    if database_status == "critical" or index_initialization["status"] == "critical" or indexes["status"] == "critical":
        overall_status = "critical"
    elif (indexes["status"] == "unknown" or index_initialization["status"] == "unknown"
          or not isinstance(getattr(hub, "sockets", None), dict)):
        overall_status = "unknown"
    elif indexes["status"] == "warning" or index_initialization["status"] in {"pending", "running"}:
        overall_status = "warning"
    else:
        overall_status = "healthy"

    websocket_ready = isinstance(getattr(hub, "sockets", None), dict)
    connected_clients = sum(len(sockets) for sockets in hub.sockets.values()) if websocket_ready else None
    last_verified_at = now_iso()
    return {
        "status": overall_status,
        "last_verified_at": last_verified_at,
        "environment": ENV,
        "database": {"status": database_status, "name": _safe_database_name(os.environ.get("DB_NAME"))},
        "uptime_seconds": max(0, int(time.monotonic() - PROCESS_STARTED_AT)),
        "index_initialization": index_initialization,
        "indexes": indexes,
        "spectator_ttl": {
            "status": spectator_index["verification"]["status"],
            "declared": spectator_index["declared"],
            "verification": spectator_index["verification"],
        },
        "websocket": {
            "status": "healthy" if websocket_ready else "unknown",
            "implementation": "in_process_hub",
            "connected_clients": connected_clients,
            # Messages waiting per connection right now (deepest five; no identities).
            "outbox_depths": sorted((box.depth for ws_set in (hub.sockets.values() if websocket_ready else ())
                                     for box in (ws_outbox.existing(ws) for ws in ws_set) if box is not None),
                                    reverse=True)[:5],
        },
        # Since the last one-minute summary (perf_metrics.py): latencies in ms, counters, high-water marks.
        "performance": METRICS.snapshot(),
        # Legacy mode means SUPER_ADMIN_USER_ID has not been confirmed yet (docs/admin-roles.md).
        "staff_roles": {"mode": STAFF_STATE["mode"], "status": STAFF_STATE["status"],
                        "message": STAFF_STATE["message"]},
    }


AUDIT_FIELDS = ("timestamp", "action", "admin_id", "target_type", "target_id", "success", "reason",
                "previous_value", "new_value", "request_id", "seq", "chain_error")
_AUDIT_TEXT = re.compile(r"[A-Za-z0-9_:./@-]{1,128}")


@api_router.get("/admin/audit-logs")
async def admin_audit_logs(
    admin: dict = Depends(require_permission("admin:audit:read")),
    limit: int = Query(50, ge=1, le=200),
    before: Optional[str] = Query(None, max_length=40),
    action: Optional[str] = Query(None, max_length=128),
    actor_id: Optional[str] = Query(None, max_length=128),
    target_id: Optional[str] = Query(None, max_length=128),
    success: Optional[bool] = None,
):
    """Newest first. Page with ``before`` = the last row's timestamp."""
    query = dict(IN_ENV)
    for field, value in (("action", action), ("admin_id", actor_id), ("target_id", target_id)):
        if value:
            if not _AUDIT_TEXT.fullmatch(value):
                raise HTTPException(status_code=400, detail=f"Invalid {field} filter")
            query[field] = value
    if success is not None:
        query["success"] = success
    if before:
        if _as_utc_datetime(before) is None:
            raise HTTPException(status_code=400, detail="Invalid page cursor")
        query["timestamp"] = {"$lt": before}
    rows = await db.admin_audit_logs.find(query, {"_id": 0, **{field: 1 for field in AUDIT_FIELDS}}) \
        .sort("timestamp", -1).limit(limit + 1).to_list(limit + 1)
    more = len(rows) > limit
    rows = rows[:limit]
    actors = await users_by_ids({row.get("admin_id") for row in rows} | {row.get("target_id") for row in rows})
    def name(uid):
        user = actors.get(uid) or {}
        return user.get("display_name") or user.get("username")
    entries = [{
        **{field: row.get(field) for field in AUDIT_FIELDS if field in row},
        "actor_name": name(row.get("admin_id")) if row.get("admin_id") else "System",
        "target_name": name(row.get("target_id")) if row.get("target_type") == "player" else None,
        "chained": isinstance(row.get("seq"), int),
    } for row in rows]
    return {"entries": entries, "next_before": rows[-1]["timestamp"] if more and rows else None}


@api_router.post("/admin/audit-logs/verify")
async def verify_admin_audit_chain(admin: dict = Depends(require_permission("admin:audit:read"))):
    if not allow_admin_request(admin["user_id"], "audit-verify", limit=6):
        raise HTTPException(status_code=429, detail="Too many verification requests")
    result = await audit_chain.verify(db.admin_audit_logs, ENV)
    await games.audit_admin(admin["user_id"], "audit_chain_verified", target_type="admin_audit_logs",
                            success=result["status"] == "ok",
                            new_value={key: result[key] for key in ("status", "checked", "first_seq", "last_seq",
                                                                     "unchained_records")})
    return result


@api_router.get("/admin/overview")
async def admin_overview(admin: dict = Depends(require_permission("admin:overview:read"))):
    now = datetime.now(timezone.utc)
    await games.audit_admin(admin["user_id"], "dashboard_viewed", target_type="admin_dashboard")
    today_start = datetime.combine(now.date(), datetime.min.time(), timezone.utc)
    chart_start = today_start - timedelta(days=13)
    chart_end = today_start + timedelta(days=1)
    today_iso = _iso_utc(today_start)
    counts = await asyncio.gather(
        db.users.count_documents(IN_ENV),
        db.users.count_documents({"created_at": {"$gte": today_iso}, **IN_ENV}),
        db.rooms.count_documents(scoped_query({"status": "lobby", "is_public": True}, ENV)),
        db.rooms.count_documents(scoped_query({"status": "lobby", "is_public": {"$ne": True}}, ENV)),
        db.games.count_documents(scoped_query({"status": "active"}, ENV)),
        db.matches.count_documents(scoped_query({"finished_at": {"$gte": today_iso}}, ENV)),
        db.matches.count_documents(IN_ENV),
        db.games.count_documents(scoped_query({"created_at": {"$gte": _iso_utc(chart_start), "$lt": _iso_utc(chart_end)}}, ENV)),
        db.games.count_documents(scoped_query({"created_at": {"$gte": _iso_utc(chart_start), "$lt": _iso_utc(chart_end)}, "status": "finished"}, ENV)),
    )
    total_users, new_today, public_lobbies, private_lobbies, active_matches, completed_today, total_matches, started_14d, finished_14d = counts
    active_games = [game for game in games.games.values() if game.get("status") == "active"]
    players_in_games = len({p.get("user_id") for game in active_games for p in game.get("players", ())
                            if p.get("user_id") and not p.get("is_bot")})
    active_spectators = sum(games.spectators.count(game["id"]) for game in active_games)

    registration_rows, match_rows, public_match_rows, private_match_rows, activity_users, activity_matches, activity_rooms, audit_rows = await asyncio.gather(
        _admin_daily_counts(db.users, "created_at", chart_start, chart_end, IN_ENV),
        _admin_daily_counts(db.matches, "finished_at", chart_start, chart_end, IN_ENV),
        _admin_daily_counts(db.matches, "finished_at", chart_start, chart_end, {"is_public": True, **IN_ENV}),
        _admin_daily_counts(db.matches, "finished_at", chart_start, chart_end, {"is_public": {"$ne": True}, **IN_ENV}),
        db.users.find(IN_ENV,
                      {"_id": 0, "username": 1, "display_name": 1, "created_at": 1}).sort("created_at", -1).limit(5).to_list(5),
        db.matches.find(IN_ENV, {"_id": 0, "finished_at": 1, "players.username": 1, "players.display_name": 1,
                             "scores": 1, "winner_team": 1, "is_public": 1}).sort("finished_at", -1).limit(5).to_list(5),
        db.rooms.find(IN_ENV, {"_id": 0, "is_public": 1, "status": 1, "created_at": 1}).sort("created_at", -1).limit(5).to_list(5),
        (db.admin_audit_logs.find(IN_ENV, {"_id": 0, "action": 1, "target_type": 1, "target_id": 1,
                                       "timestamp": 1, "success": 1, "reason": 1}).sort("timestamp", -1).limit(5).to_list(5)
         if member_can(admin, "admin:audit:read") else asyncio.sleep(0, result=[])),
    )
    days = [(chart_start.date() + timedelta(days=i)).isoformat() for i in range(14)]
    registrations = {row["_id"]: row["count"] for row in registration_rows}
    match_counts = {row["_id"]: row["count"] for row in match_rows}
    public_match_counts = {row["_id"]: row["count"] for row in public_match_rows}
    private_match_counts = {row["_id"]: row["count"] for row in private_match_rows}
    activity = []
    for user in activity_users:
        activity.append({"kind": "registration", "timestamp": user.get("created_at"),
                         "summary": f"{user.get('display_name') or user.get('username') or 'A player'} registered"})
    for match in activity_matches:
        names = [p.get("display_name") or p.get("username") for p in match.get("players", ()) if p.get("username")]
        scores = match.get("scores") if isinstance(match.get("scores"), list) and len(match.get("scores")) >= 2 else [0, 0]
        activity.append({"kind": "match", "timestamp": match.get("finished_at"),
                         "summary": f"Match completed · {' vs '.join(names[:2]) or 'Players'} · {scores[0]}–{scores[1]}"})
    for room in activity_rooms:
        activity.append({"kind": "room", "timestamp": room.get("created_at"),
                         "summary": f"{('Public' if room.get('is_public') else 'Private')} room created"})
    for item in audit_rows:
        activity.append({"kind": "admin", "timestamp": item.get("timestamp"),
                         "summary": f"Admin action: {item.get('action')}", "success": item.get("success", True)})
    activity.sort(key=lambda item: item.get("timestamp") or "", reverse=True)
    completion_rate = round(100 * finished_14d / started_14d, 1) if started_14d else None
    return {
        "metrics": {
            "registered_players": total_users,
            "online_players": len(hub.sockets),
            "players_in_games": players_in_games,
            "active_public_lobbies": public_lobbies,
            "active_private_lobbies": private_lobbies,
            "active_matches": active_matches,
            "active_spectators": active_spectators,
            "games_completed_today": completed_today,
            "new_registrations_today": new_today,
            "completed_matches": total_matches,
            "match_completion_rate_14d": completion_rate,
        },
        "charts": {
            "registrations": [{"day": day, "count": registrations.get(day, 0)} for day in days],
            "completed_matches": [{"day": day, "count": match_counts.get(day, 0)} for day in days],
            "public_matches": [{"day": day, "count": public_match_counts.get(day, 0)} for day in days],
            "private_matches": [{"day": day, "count": private_match_counts.get(day, 0)} for day in days],
        },
        "recent_activity": activity[:12],
    }


@api_router.get("/admin/lobbies")
async def admin_lobbies(
    q: Optional[str] = Query(None, max_length=80),
    room_type: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
    disconnected: bool = False,
    sort: str = Query("created_at_desc"),
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=100),
    admin: dict = Depends(require_permission("admin:lobbies:read")),
):
    type_values = {"public": True, "private": False}
    status_values = {"waiting": "lobby", "playing": "playing", "completed": "finished", "cancelled": "cancelled"}
    sort_values = {"created_at_desc", "created_at_asc", "duration_desc", "duration_asc", "spectators_desc"}
    if room_type and room_type not in type_values:
        raise HTTPException(422, "Invalid room type filter")
    if status and status not in status_values:
        raise HTTPException(422, "Invalid room status filter")
    if sort not in sort_values:
        raise HTTPException(422, "Invalid lobby sort")

    audit_now = time.monotonic()
    if audit_now - _admin_lobby_audit_at.get(admin["user_id"], audit_now - 300) >= 300:
        await games.audit_admin(admin["user_id"], "lobby_monitor_viewed", target_type="lobby_list")
        _admin_lobby_audit_at[admin["user_id"]] = audit_now

    room_filter = {"status": status_values[status] if status else {"$in": ["lobby", "playing"]}}
    if room_type:
        room_filter["is_public"] = True if type_values[room_type] else {"$ne": True}
    room_projection = {"_id": 0, "code": 1, "is_public": 1, "host_id": 1, "status": 1, "seats": 1,
                       "bots": 1, "created_at": 1, "target": 1, "dealer_seat": 1, "turn_duration": 1,
                       "spectators_enabled": 1, "game_id": 1}
    rooms = await db.rooms.find(scoped_query(room_filter, ENV), room_projection).sort("created_at", -1).limit(2001).to_list(2001)
    truncated = len(rooms) > 2000
    rooms = rooms[:2000]
    codes = [room["code"] for room in rooms if room.get("code")]
    game_ids = [room["game_id"] for room in rooms if room.get("game_id")]
    game_projection = {"_id": 0, "id": 1, "room_code": 1, "status": 1, "created_at": 1, "finished_at": 1,
                       "result_summary.duration_seconds": 1, "players.user_id": 1, "players.seat": 1,
                       "players.username": 1, "players.display_name": 1, "players.avatar_color": 1,
                       "players.avatar_icon": 1, "players.is_bot": 1, "state.phase": 1,
                       "state.round_no": 1, "state.turn": 1, "state.scores": 1, "state.tricks_won": 1}
    game_filter = scoped_query({"$or": ([{"id": {"$in": game_ids}}] if game_ids else []) + ([{"room_code": {"$in": codes}}] if codes else [])}, ENV)
    game_docs = await db.games.find(game_filter, game_projection).to_list(2001) if game_filter["$or"] else []
    game_by_room = {game.get("room_code"): game for game in game_docs if game.get("room_code")}
    user_ids = {uid for room in rooms for uid in room.get("seats", ()) if uid and uid not in (room.get("bots") or {})}
    user_docs = await db.users.find({"user_id": {"$in": list(user_ids)}, **IN_ENV},
                                    {"_id": 0, "user_id": 1, "username": 1, "display_name": 1,
                                     "avatar_color": 1, "avatar_icon": 1}).to_list(len(user_ids) + 1) if user_ids else []
    users_map = {user["user_id"]: user for user in user_docs}
    now = datetime.now(timezone.utc)
    items = []
    for room in rooms:
        game = game_by_room.get(room.get("code"))
        item = admin_lobby_projection(room, game, users_map, {uid: hub.online(uid) for uid in user_ids},
                                      games.spectators.count(game.get("id")) if game and game.get("id") else 0, now=now)
        if q:
            q_lower = q.casefold()
            # Search private invite codes server-side without returning them to staff.
            terms = [room.get("code", ""), item.get("owner", "")]
            terms.extend(player.get("username") or "" for player in item["players"])
            terms.extend(player.get("display_name") or "" for player in item["players"])
            if not any(q_lower in term.casefold() for term in terms):
                continue
        if disconnected and not item["disconnected_players"]:
            continue
        items.append(item)

    if sort == "created_at_asc":
        items.sort(key=lambda item: item.get("created_at") or "")
    elif sort == "duration_desc":
        items.sort(key=lambda item: item["match_duration_seconds"], reverse=True)
    elif sort == "duration_asc":
        items.sort(key=lambda item: item["match_duration_seconds"])
    elif sort == "spectators_desc":
        items.sort(key=lambda item: item["spectator_count"], reverse=True)
    else:
        items.sort(key=lambda item: item.get("created_at") or "", reverse=True)
    return {"items": items[offset:offset + limit], "total": len(items), "offset": offset, "limit": limit,
            "truncated": truncated,
            "can_spectate": member_can(admin, "admin:spectate")}


@api_router.post("/admin/games/{game_id}/spectator-state")
async def admin_spectator_game_state(game_id: str, admin: dict = Depends(require_permission("admin:spectate"))):
    try:
        return await games.admin_spectator_snapshot(admin["user_id"], game_id)
    except SpectatorAccessError:
        raise HTTPException(404, "Match unavailable or spectator access denied") from None


@api_router.get("/admin/stats")
async def admin_stats(admin: dict = Depends(require_permission("admin:overview:read"))):
    return {"users": await db.users.count_documents(IN_ENV), "online": len(hub.sockets),
            "active_games": len(games.games), "matches": await db.matches.count_documents(IN_ENV),
            "queue": _queued_players(), "open_lobbies": await db.rooms.count_documents(scoped_query({"status": "lobby"}, ENV))}


@api_router.get("/")
async def root():
    return {"message": "Dehla Pakad API"}


_FORWARDING_HEADERS = ("x-forwarded-for", "x-real-ip", "forwarded", "x-forwarded-host")


def is_direct_loopback(request: Request) -> bool:
    """True only for a request made on the server itself, straight to Uvicorn (not through Nginx, which
    always adds forwarding headers). Uvicorn runs with --no-proxy-headers, so the peer address is real."""
    host = (request.client.host if request.client else "") or ""
    return host in ("127.0.0.1", "::1") and not any(h in request.headers for h in _FORWARDING_HEADERS)


@api_router.get("/internal/activity")
async def internal_activity(request: Request):
    """In-memory activity the database cannot show, for deploy.sh before a restart: players waiting in the
    matchmaking queues, live games and connected players. Counts only; served to the server itself only
    (Nginx also blocks /api/internal/)."""
    if not is_direct_loopback(request):
        raise HTTPException(404, "Not Found")
    readiness = await deployment_readiness()
    return {
        "queued_players": _queued_players() + mm_forming,
        "active_games": sum(1 for g in games.games.values() if g.get("status") == "active"),
        "connected_players": sum(1 for sockets in hub.sockets.values() if sockets),
        "draining": drain_seconds_left() > 0,
        "drain_id": current_drain_id(),
        # Added in v1.2.0 (deploy.sh reads only the fields above).
        "maintenance_state": readiness["maintenance_state"],
        "matchmaking_open": readiness["matchmaking_open"],
        "starting_rooms": readiness["starting_rooms"],
        "pending_settlements": readiness["pending_settlements"],
    }


async def _count_or_none(name, query):
    try:
        return await getattr(db, name).count_documents(scoped_query(query, ENV))
    except Exception:  # noqa: BLE001 - shown as unknown, never as zero
        return None


async def deployment_readiness():
    """Everything that says whether a restart now would interrupt anybody. Counts only."""
    active = [g for g in games.games.values() if g.get("status") == "active"]
    by_game = {}
    for g in active:
        by_game[game_type_of(g)] = by_game.get(game_type_of(g), 0) + 1
    starting = await _count_or_none("rooms", {"status": "starting"})
    pending = await _count_or_none("games", {"settlement.status": "pending"})
    review = await _count_or_none("games", {"settlement.status": "needs_review"})
    state = maintenance.effective(MAINTENANCE["doc"]) if MAINTENANCE["loaded"] else "unknown"
    queued = _queued_players() + mm_forming
    quiet = not active and starting == 0 and queued == 0 and pending == 0
    return {
        "maintenance_state": state,
        "matchmaking_open": new_play_block() is None,
        "draining": drain_seconds_left() > 0,
        "drain_seconds_left": drain_seconds_left(),
        "active_games": len(active),
        "active_games_by_game": by_game,
        # Paused matches are still in progress: a restart never counts as safe because of a pause.
        "paused_games": sum(1 for g in active if match_pause.frozen(g)),
        "starting_rooms": starting,
        "queued_players": queued,
        "connected_players": sum(1 for sockets in hub.sockets.values() if sockets),
        "pending_settlements": pending,
        "settlements_in_review": review,
        # Ready: new matches are held back by maintenance and nothing is in progress any more.
        "ready_for_deployment": state == "active" and quiet,
        "quiet": quiet,
    }


@api_router.get("/platform/status")
async def get_platform_status():
    """Public (no sign-in): whether new matches can begin, the maintenance notice and its countdown."""
    return platform_status()


class MaintenanceChangeIn(BaseModel):
    action: Literal["schedule", "activate", "update", "reopen", "pause_all", "resume_all"]
    mode: Optional[Literal["drain", "pause"]] = None
    rev: int = Field(ge=0)
    reason: Optional[str] = Field(default=None, max_length=maintenance.REASON_MAX)
    starts_at: Optional[str] = Field(default=None, max_length=40)
    expected_end: Optional[str] = Field(default=None, max_length=40)


async def _maintenance_history(limit=50):
    actions = ["maintenance_change_requested", "maintenance_scheduled", "maintenance_activated", "maintenance_updated",
               "maintenance_reopened", "maintenance_schedule_cancelled", "maintenance_started",
               "maintenance_change_failed"]
    rows = await (db.admin_audit_logs.find({"env": ENV, "action": {"$in": actions[1:]}},
                                           {"_id": 0, "action": 1, "admin_id": 1, "timestamp": 1, "reason": 1,
                                            "new_value": 1, "previous_value": 1, "source": 1, "operator": 1})
                  .sort("timestamp", -1).limit(limit).to_list(limit))
    names = await users_by_ids([r["admin_id"] for r in rows if r.get("admin_id")])
    for row in rows:
        row["admin_username"] = (names.get(row.get("admin_id")) or {}).get("username")
    return rows


async def maintenance_admin_view():
    try:
        doc = await maintenance.load(db.admin_state, ENV)
        readable = True
    except Exception:  # noqa: BLE001
        doc, readable = MAINTENANCE["doc"] or maintenance.blank(), False
    return {
        "maintenance": {**doc, "effective": maintenance.effective(doc)},
        "readable": readable,
        "process": {"loaded": MAINTENANCE["loaded"], "read_failures": MAINTENANCE["read_failures"],
                    "last_read_at": MAINTENANCE["last_read_at"]},
        "platform": platform_status(),
        "readiness": await deployment_readiness(),
        "history": await _maintenance_history(),
        "can_manage": False,
        "pause_progress": dict(PAUSE_PROGRESS),
        "pause_enabled": match_pause_enabled(),
    }


@api_router.get("/admin/maintenance")
async def admin_maintenance(admin: dict = Depends(require_permission("admin:overview:read"))):
    view = await maintenance_admin_view()
    view["can_manage"] = member_can(admin, "admin:maintenance:manage")
    return view


@api_router.post("/admin/maintenance")
async def admin_change_maintenance(body: MaintenanceChangeIn, request: Request,
                                   admin: dict = Depends(require_permission("admin:maintenance:manage"))):
    pausing = body.action == "pause_all" or (body.action in ("schedule", "activate") and body.mode == "pause")
    if pausing or body.action == "resume_all":
        # Freezing or unfreezing every running match: the same permission and recent sign-in as one match.
        if not member_can(admin, "admin:matches:pause"):
            raise HTTPException(403, "Pausing and resuming matches needs the Super Admin or Platform Admin role")
        if pausing and not match_pause_enabled():
            raise HTTPException(409, "Match pause is switched off on this server")
        await require_recent_auth(request, admin["user_id"], target_type="maintenance", target_id=ENV)
    await change_maintenance(body.action, admin, expected_rev=body.rev, reason=body.reason,
                             starts_at=body.starts_at, expected_end=body.expected_end, mode=body.mode)
    await run_pause_pass()  # the first pass at once, so the page shows real progress
    view = await maintenance_admin_view()
    view["can_manage"] = True
    return view



# ---------------- live matches and administrative cancellation ----------------
# Off unless ADMIN_CANCEL_ENABLED=true, and only in a release that carries the admin_void guard file. In
# production it stays off until the service's admin_void rollback guard is installed (deploy/README.md).
ADMIN_VOID_GUARD = ROOT_DIR / "release_guards" / "admin_void_settlement.txt"
# Phase 2B: placing a new pause needs MATCH_PAUSE_ENABLED=true and this release's guard file. Switching it off
# never resumes anything: resuming and cancelling paused matches stay available whatever the switch says.
MATCH_PAUSE_GUARD = ROOT_DIR / "release_guards" / "paused_matches.txt"


def match_pause_enabled():
    return os.environ.get("MATCH_PAUSE_ENABLED", "").strip().lower() == "true" and MATCH_PAUSE_GUARD.is_file()
CANCEL_REASON_MIN, CANCEL_REASON_MAX = 10, 500


def admin_cancel_enabled():
    return os.environ.get("ADMIN_CANCEL_ENABLED", "").strip().lower() == "true" and ADMIN_VOID_GUARD.is_file()


def _seconds_since(stamp):
    when = maintenance.parse_time(stamp)
    return None if when is None else max(0, int((datetime.now(timezone.utc) - when).total_seconds()))


def live_match_view(game):
    """One running match for Admin > Live matches. Never any hidden card."""
    state = game.get("state") or {}
    stake = game.get("stake") or None
    try:
        turn_seat = games._rules(game).turn_seat(game)
    except Exception:  # noqa: BLE001 - informational only
        turn_seat = None
    return {
        "game_id": game["id"], "room_code": game.get("room_code"), "game_type": game_type_of(game),
        "is_public": bool(game.get("is_public")), "has_bots": bool(game.get("has_bots")),
        "stake": {key: stake.get(key) for key in ("tier", "name", "entry", "payout")} if stake else None,
        "players": [{"user_id": p["user_id"], "username": p.get("username"), "seat": p.get("seat"),
                     "team": p.get("team"), "is_bot": bool(p.get("is_bot")),
                     "connected": bool(p.get("is_bot")) or hub.online(p["user_id"])}
                    for p in game.get("players") or []],
        "scores": state.get("scores"), "target": state.get("target"), "phase": state.get("phase"),
        "round": len(state.get("rounds") or []) + 1, "turn_seat": turn_seat,
        "turn_phase": game.get("turn_phase"), "turn_deadline": game.get("turn_deadline"),
        "created_at": game.get("created_at"), "updated_at": game.get("updated_at"),
        "running_seconds": _seconds_since(game.get("created_at")),
        "idle_seconds": _seconds_since(game.get("updated_at")),
        "spectators": games.spectators.count(game["id"]),
        "pause": match_pause.admin_view(game),
        "pause_state": _pause_state(game),
    }


def refund_status(plan):
    """What players and administrators are told about refunds: "refunded" only once verified."""
    if not plan or not any(p.get("coin_action") == "refund" for p in plan.get("players") or []):
        return "not_applicable"
    return {"complete": "refunded", "needs_review": "under_review"}.get(plan.get("status"), "pending")


def cancellation_view(game):
    plan = game.get("settlement") or {}
    stake = game.get("stake") or None
    return {
        "game_id": game["id"], "room_code": game.get("room_code"), "game_type": game_type_of(game),
        "cancelled_at": game.get("cancelled_at"), "reason": game.get("cancel_reason"),
        "cancelled_by": game.get("cancelled_by_admin"),
        "stake": {key: stake.get(key) for key in ("tier", "name", "entry")} if stake else None,
        "players": [{"user_id": p["user_id"], "username": p.get("username"), "is_bot": bool(p.get("is_bot"))}
                    for p in game.get("players") or []],
        "settlement_status": plan.get("status"), "review": plan.get("review") or [],
        "refund_status": refund_status(plan),
        "refunds": [{"user_id": p["user_id"], "amount": p["coin_amount"]} for p in plan.get("players") or []
                    if p.get("coin_action") == "refund"],
    }


CANCELLATION_PROJECTION = {"_id": 0, "id": 1, "room_code": 1, "game_type": 1, "cancelled_at": 1, "cancel_reason": 1,
                           "cancelled_by_admin": 1, "stake": 1, "players": 1, "settlement.status": 1,
                           "settlement.review": 1, "settlement.players": 1, "status": 1, "cancel_kind": 1}


@api_router.get("/admin/live-matches")
async def admin_live_matches(admin: dict = Depends(require_permission("admin:lobbies:read"))):
    matches = sorted((live_match_view(g) for g in list(games.games.values()) if g.get("status") == "active"),
                     key=lambda m: m.get("created_at") or "")
    can_pause = member_can(admin, "admin:matches:pause")
    return {"matches": matches, "readiness": await deployment_readiness(),
            "cancel_enabled": admin_cancel_enabled(),
            "can_cancel": member_can(admin, "admin:matches:cancel") and admin_cancel_enabled(),
            # Resuming never depends on the switch: paused matches can always be recovered.
            "pause_enabled": match_pause_enabled(), "can_pause": can_pause and match_pause_enabled(),
            "can_resume": can_pause}


@api_router.get("/admin/match-cancellations")
async def admin_match_cancellations(admin: dict = Depends(require_permission("admin:lobbies:read"))):
    rows = await (db.games.find(scoped_query({"cancel_kind": "admin"}, ENV), CANCELLATION_PROJECTION)
                  .sort("cancelled_at", -1).limit(100).to_list(100))
    return [cancellation_view(row) for row in rows]


class MatchCancelIn(BaseModel):
    reason: str = Field(min_length=1, max_length=CANCEL_REASON_MAX)
    confirm_code: str = Field(min_length=1, max_length=16)


class AdminViewIn(BaseModel):
    session_id: str = Field(min_length=8, max_length=64)


def _supervision_refusal(exc):
    """Distinct answers for supervision refusals. The seated check is never relaxed: an administrator who
    plays in the match is refused, and is only told why."""
    if isinstance(exc, SeatedAdministrator):
        return HTTPException(403, {"code": "seated_administrator",
                                   "message": "You play in this match, so you cannot supervise it."})
    if isinstance(exc, MatchNotLive):
        return HTTPException(404, {"code": "match_not_live", "message": "This match is no longer in progress."})
    return HTTPException(409, {"code": "admin_view_required",
                               "message": "Open this match's admin spectator view again, then retry."})


async def _grant(kind, game_id, body, request, admin):
    try:
        require_supervisable(await games.get(game_id), admin["user_id"], games.seat_of)
    except SpectatorAccessError as exc:
        raise _supervision_refusal(exc) from None
    await require_recent_auth(request, admin["user_id"], target_type="game", target_id=game_id)
    try:
        await games.grant_privileged(kind, admin["user_id"], game_id, body.session_id)
    except SpectatorAccessError as exc:
        raise _supervision_refusal(exc) from None
    except Exception:
        # The authorization record could not be written: no privileged access without it.
        logger.warning("privileged %s access refused: its audit record could not be written", kind)
        raise HTTPException(503, "Access could not be recorded. Nothing was shown; please try again.") from None
    return {"ok": True, "kind": kind}


@api_router.post("/admin/matches/{game_id}/private-cards")
async def admin_show_private_cards(game_id: str, body: AdminViewIn, request: Request,
                                   admin: dict = Depends(require_permission("admin:spectate", "admin:cards:view"))):
    """Super Admin and Platform Admin only, after a recent sign-in, for their own live admin view of a match
    they do not play in. The hands go only to that view's connection (admin_private_cards)."""
    return await _grant("cards", game_id, body, request, admin)


@api_router.delete("/admin/matches/{game_id}/private-cards")
async def admin_hide_private_cards(game_id: str, member: dict = Depends(current_member)):
    ended = await games.end_privileged("cards", member["user_id"], game_id, "hidden by the administrator")
    return {"ok": True, "ended": ended}


@api_router.post("/admin/matches/{game_id}/voice-access")
async def admin_voice_access(game_id: str, body: AdminViewIn, request: Request,
                             admin: dict = Depends(require_permission("admin:spectate", "admin:voice"))):
    """Lets this admin view join the match's voice (joined muted; capacity is checked at the join)."""
    return await _grant("voice", game_id, body, request, admin)


@api_router.delete("/admin/matches/{game_id}/voice-access")
async def admin_end_voice_access(game_id: str, member: dict = Depends(current_member)):
    ended = await games.end_privileged("voice", member["user_id"], game_id, "left voice")
    return {"ok": True, "ended": ended}


@api_router.get("/admin/matches/{game_id}/inspect")
async def admin_inspect_match(game_id: str, admin: dict = Depends(require_permission("admin:spectate"))):
    """Read-only supervision of a live match: public facts only, never a hand or the deck."""
    try:
        data = await games.admin_inspection(admin["user_id"], game_id)
    except SpectatorAccessError as exc:
        raise _supervision_refusal(exc) from None
    game = data["game"]
    names = await users_by_ids(data["admin_ids"]) if data["admin_ids"] else {}
    admins = [{"display_name": (names.get(uid) or {}).get("display_name") or (names.get(uid) or {}).get("username")
               or "Administrator"} for uid in data["admin_ids"]]
    return {**admin_supervision.inspection_view(
        game, data["spectator"], hand_counts=data["hand_counts"], ordinary_spectators=data["ordinary_spectators"],
        admins=admins, voice={"participants": voice_service.participants_of(game.get("room_code") or ""),
                              **voice_service.capacity_for_game(game)},
        events=data["events"], last_action_at=data["last_action_at"]), "pause": match_pause.admin_view(game)}


@api_router.post("/admin/matches/{game_id}/cancel")
async def admin_cancel_match(game_id: str, body: MatchCancelIn, request: Request,
                             admin: dict = Depends(require_permission("admin:matches:cancel"))):
    if not admin_cancel_enabled():
        raise HTTPException(409, "Administrative match cancellation is switched off on this server")
    reason = " ".join(body.reason.split())
    if len(reason) < CANCEL_REASON_MIN:
        raise HTTPException(400, f"Give a reason of at least {CANCEL_REASON_MIN} characters (players see it)")
    game = games.games.get(game_id)
    if not game or game.get("status") != "active":
        stored = await db.games.find_one(scoped_query({"id": game_id}, ENV), CANCELLATION_PROJECTION)
        if stored and stored.get("cancel_kind") == "admin":
            return {"result": "already_cancelled", "cancellation": cancellation_view(stored)}
        raise HTTPException(409, "This match is no longer in progress")
    if body.confirm_code.strip().upper() != str(game.get("room_code") or "").upper():
        raise HTTPException(400, "Type the room code exactly to confirm")
    await require_recent_auth(request, admin["user_id"], target_type="game", target_id=game_id)
    summary = {"room_code": game.get("room_code"), "game_type": game_type_of(game),
               "stake_tier": (game.get("stake") or {}).get("tier")}
    # Audit first: if the record cannot be written, nothing changes. A crash after it changes nothing
    # either: the match is only cancelled by the single update that stores its final state and plan.
    await games.audit_admin(admin["user_id"], "match_cancel_requested", target_type="game", target_id=game_id,
                            reason=reason, new_value=summary)
    try:
        outcome = await games.admin_cancel(game_id, admin, reason)
    except GameError:
        outcome = {"result": "not_active", "game": None}
    except Exception as exc:  # noqa: BLE001 - unknown whether it was stored
        logger.warning("administrative cancellation of %s could not be confirmed (%s)", game_id, type(exc).__name__)
        await _audit_game_quietly(admin["user_id"], "match_cancel_unconfirmed", game_id, reason=type(exc).__name__)
        raise HTTPException(503, "The cancellation could not be confirmed. Reload Live matches to see whether it was stored.")
    stored = await db.games.find_one(scoped_query({"id": game_id}, ENV), CANCELLATION_PROJECTION)
    if outcome["result"] != "cancelled":
        await _audit_game_quietly(admin["user_id"], "match_cancel_not_applied", game_id,
                                  reason="The match ended another way first")
        if stored and stored.get("cancel_kind") == "admin":
            return {"result": "already_cancelled", "cancellation": cancellation_view(stored)}
        raise HTTPException(409, "The match ended another way before it could be cancelled")
    view = cancellation_view(stored or outcome["game"])
    await _audit_game_quietly(admin["user_id"], "match_cancelled", game_id, reason=reason,
                              new_value={**summary, "refunds": len(view["refunds"]),
                                         "refund_status": view["refund_status"]})
    return {"result": "cancelled", "cancellation": view}


class MatchPauseIn(BaseModel):
    reason: str = Field(min_length=1, max_length=match_pause.REASON_MAX)
    confirm_code: str = Field(min_length=1, max_length=16)


async def _pause_request(game_id, body, request, admin, *, resume):
    """Shared checks for pause and resume: reason, a match in progress, never one's own match, the room
    code typed, a recent sign-in, and the request audited before anything changes."""
    try:
        reason = match_pause.clean_reason(body.reason)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    game = games.games.get(game_id)
    if not game or game.get("status") != "active":
        raise HTTPException(409, "This match is no longer in progress")
    if games.seat_of(game, admin["user_id"]) is not None:
        raise HTTPException(403, {"code": "seated_administrator",
                                  "message": "You play in this match, so you cannot pause or resume it."})
    if body.confirm_code.strip().upper() != str(game.get("room_code") or "").upper():
        raise HTTPException(400, "Type the room code exactly to confirm")
    await require_recent_auth(request, admin["user_id"], target_type="game", target_id=game_id)
    summary = {"room_code": game.get("room_code"), "game_type": game_type_of(game),
               "holds": sorted(match_pause.holds(game))}
    try:
        await games.audit_admin(admin["user_id"], "match_resume_requested" if resume else "match_pause_requested",
                                target_type="game", target_id=game_id, reason=reason, new_value=summary)
    except Exception:
        logger.warning("match pause request not recorded: nothing was changed")
        raise HTTPException(503, "The request could not be recorded. Nothing was changed; please try again.") from None
    return reason, summary


RESUME_RESULTS = {"resuming": "resuming", "still_paused": "still_paused_for_maintenance", "not_held": "not_paused"}

# An administrator's pause is durable before it is reported: the request is stored first (match_pause_requests),
# then the match is paused. Only a pause stored on the match is "paused" (confirmed). One frozen in memory whose
# write is not confirmed is "pending" (HTTP 202): the request stays pending and apply_pause_requests applies it
# again, every worker round and after a restart, until the match's pause is stored, so a crash before the retry
# never loses it. A request is "withdrawn" by Resume (before the hold is removed), and "abandoned" when the
# match ended or changed. Requests are applied one at a time per match (_pause_request_locks).
_pause_request_locks = defaultdict(asyncio.Lock)
PENDING_PAUSE_REQUESTS = set()  # match ids with a pending request (Live matches shows them)


def _pause_state(game):
    """confirmed: a hold is stored; pending: frozen here, not stored yet (retried); requested: a stored request
    not applied yet (retried); recovering: held since the restart; None: running."""
    gid = game["id"]
    if game.get("pause") and match_pause.holds(game):
        return "pending" if gid in games.pause_unsaved else "confirmed"
    if gid in PENDING_PAUSE_REQUESTS:
        return "requested"
    if match_pause.recovering(game):
        return "recovering"
    if game.get("pause"):
        return "resuming"
    return None


async def _set_request_status(request_id, status, **extra):
    try:
        await db.match_pause_requests.update_one({"env": ENV, "id": request_id, "status": "pending"},
                                                 {"$set": {"status": status, "updated_at": now_iso(), **extra}})
        return True
    except Exception as exc:  # noqa: BLE001 - it stays pending; applying it again changes nothing
        logger.warning("pause request %s not updated (%s)", request_id, type(exc).__name__)
        return False


async def apply_pause_requests():
    """Apply every pending pause request (startup, then every worker round). A request whose match is stored
    as paused by an administrator becomes "applied"; one whose match ended becomes "abandoned"."""
    pending = [doc async for doc in db.match_pause_requests.find({"env": ENV, "status": "pending"}, {"_id": 0})]
    PENDING_PAUSE_REQUESTS.intersection_update({doc["game_id"] for doc in pending})
    for doc in pending:
        gid = doc["game_id"]
        async with _pause_request_locks[gid]:
            current = await db.match_pause_requests.find_one({"env": ENV, "id": doc["id"]}, {"_id": 0, "status": 1})
            if not current or current.get("status") != "pending":
                continue  # withdrawn by a resume meanwhile: never applied again
            game = games.games.get(gid)
            if not game or game.get("status") != "active":
                stored = await db.games.find_one(scoped_query({"id": gid}, ENV), {"_id": 0, "status": 1})
                if stored and stored.get("status") == "active":
                    continue  # stored but not loaded in this process: left for the one that runs it
                await _set_request_status(doc["id"], "abandoned", outcome="match_ended")
                PENDING_PAUSE_REQUESTS.discard(gid)
                await _audit_game_quietly(None, "match_pause_not_applied", gid, reason="match_ended",
                                          new_value={"request": doc["id"]})
                continue
            PENDING_PAUSE_REQUESTS.add(gid)
            outcome = await games.pause_hold(gid, "admin", doc["hold"])
            if outcome in ("paused", "already_held") and gid not in games.pause_unsaved:
                if await _set_request_status(doc["id"], "applied", outcome=outcome):
                    PENDING_PAUSE_REQUESTS.discard(gid)
                if outcome == "paused":
                    await _audit_game_quietly((doc.get("by") or {}).get("user_id"), "match_paused", gid,
                                              reason=doc["hold"].get("reason"),
                                              new_value={"request": doc["id"], "result": "paused", "source": "retry"})
            elif outcome == "not_active":
                await _set_request_status(doc["id"], "abandoned", outcome=outcome)
                PENDING_PAUSE_REQUESTS.discard(gid)


@api_router.post("/admin/matches/{game_id}/pause")
async def admin_pause_match(game_id: str, body: MatchPauseIn, request: Request,
                            admin: dict = Depends(require_permission("admin:matches:pause"))):
    if not match_pause_enabled():
        raise HTTPException(409, "Match pause is switched off on this server")
    reason, summary = await _pause_request(game_id, body, request, admin, resume=False)
    by = {"user_id": admin["user_id"], "username": admin.get("username")}
    hold = {"reason": reason, "by": by}
    record = {"env": ENV, "id": str(uuid.uuid4()), "game_id": game_id, "hold": hold, "by": by,
              "status": "pending", "created_at": now_iso(), "updated_at": now_iso()}
    async with _pause_request_locks[game_id]:
        try:
            await db.match_pause_requests.insert_one(dict(record))
        except Exception:
            await _audit_game_quietly(admin["user_id"], "match_pause_not_applied", game_id, reason="request_not_stored")
            raise HTTPException(503, "The pause request could not be stored. Nothing was changed; please try again.") from None
        PENDING_PAUSE_REQUESTS.add(game_id)
        outcome = await games.pause_hold(game_id, "admin", hold)
        confirmed = outcome in ("paused", "already_held") and game_id not in games.pause_unsaved
        if confirmed:
            if await _set_request_status(record["id"], "applied", outcome=outcome):
                PENDING_PAUSE_REQUESTS.discard(game_id)
        elif outcome not in ("unsaved", "already_held"):
            await _set_request_status(record["id"], "abandoned", outcome=outcome)
            PENDING_PAUSE_REQUESTS.discard(game_id)
    if not confirmed and outcome not in ("unsaved", "already_held"):
        await _audit_game_quietly(admin["user_id"], "match_pause_not_applied", game_id, reason=outcome)
        raise HTTPException(409, {"code": "pause_failed", "message":
                                  "Pause failed: the match ended or changed before it could be paused. Reload Live matches."})
    game = games.games.get(game_id)
    view = live_match_view(game) if game else None
    if not confirmed:
        # Frozen on this server, the write is not confirmed: never reported as done. The stored request is
        # applied again until the pause is stored, also after a restart.
        await _audit_game_quietly(admin["user_id"], "match_pause_pending", game_id, reason=reason,
                                  new_value={**summary, "request": record["id"]})
        return JSONResponse(status_code=202, content={"result": "pending", "match": view})
    result = "paused" if outcome == "paused" else "already_paused"
    await _audit_game_quietly(admin["user_id"], "match_paused" if result == "paused" else "match_pause_not_applied",
                              game_id, reason=reason if result == "paused" else "already_paused",
                              new_value={**summary, "result": result, "request": record["id"]})
    return {"result": result, "match": view}


@api_router.post("/admin/matches/{game_id}/resume")
async def admin_resume_match(game_id: str, body: MatchPauseIn, request: Request,
                             admin: dict = Depends(require_permission("admin:matches:pause"))):
    # Never gated by MATCH_PAUSE_ENABLED: a match paused before the switch was turned off can still resume.
    reason, summary = await _pause_request(game_id, body, request, admin, resume=True)
    async with _pause_request_locks[game_id]:
        # Withdraw the pending requests first: a request never pauses the match again after this resume.
        try:
            await db.match_pause_requests.update_many({"env": ENV, "game_id": game_id, "status": "pending"},
                                                      {"$set": {"status": "withdrawn", "updated_at": now_iso()}})
        except Exception:
            await _audit_game_quietly(admin["user_id"], "match_resume_not_applied", game_id, reason="request_not_stored")
            raise HTTPException(503, "The resume could not be stored. The match stays paused; please try again.") from None
        PENDING_PAUSE_REQUESTS.discard(game_id)
        outcome = await games.release_hold(game_id, "admin")
    result = RESUME_RESULTS.get(outcome)
    if result is None:
        await _audit_game_quietly(admin["user_id"], "match_resume_not_applied", game_id, reason=outcome)
        if outcome == "unsaved":
            raise HTTPException(503, "The resume could not be stored. The match stays paused; please try again.")
        raise HTTPException(409, "The match ended or changed before it could be resumed. Reload Live matches.")
    await _audit_game_quietly(admin["user_id"], "match_resumed" if result != "not_paused" else "match_resume_not_applied",
                              game_id, reason=reason if result != "not_paused" else "not_paused",
                              new_value={**summary, "result": result})
    game = games.games.get(game_id)
    return {"result": result, "match": live_match_view(game) if game else None}


async def _audit_game_quietly(admin_id, action, game_id, **fields):
    try:
        await games.audit_admin(admin_id, action, target_type="game", target_id=game_id, **fields)
    except Exception:
        logger.exception("failed to record %s", action)


_drain_watch_task = None
_drain_tasks = set()  # strong references, so a scheduled re-match is never garbage-collected mid-run


async def _rematch_queues():
    """A drain that ended without a restart (lifted by an aborted deploy, or lapsed) held public lobbies
    back: players requeued meanwhile would otherwise wait until someone else joins. Form them now."""
    for game_type, tier, queue in list(_all_queues()):
        try:
            game = definition(game_type)
            while not new_play_block() and matchmaking_open(game.id, ENV) and len(queue) >= game.seats:
                await _try_match(tier=tier, game_type=game_type)  # takes one table's players each time
        except Exception:
            logger.exception("Matchmaking after the restart drain failed (%s, tier %s)", game_type, tier)


async def _watch_drain():
    """Runs while a drain is in force; when it ends without a restart, matchmaking resumes."""
    global _drain_watch_task
    try:
        while (left := drain_seconds_left()) > 0:
            await asyncio.sleep(min(left, 5))
        await _rematch_queues()
    finally:
        _drain_watch_task = None


@api_router.post("/internal/drain")
async def internal_drain(request: Request, seconds: int = 120, renew: Optional[str] = None):
    """deploy.sh / rollback.sh, right before a restart: refuse new queue joins and game starts for
    `seconds` (at most DRAIN_MAX_SECONDS; 0 ends the drain). Served to the server itself only.

    `renew=<drain_id>` only extends that same drain while it is still in force (409 otherwise): a renewal
    that arrives late (after a lift, a lapse or in a restarted process) can never start a new drain."""
    global drain_until, drain_id, _drain_watch_task
    if not is_direct_loopback(request):
        raise HTTPException(404, "Not Found")
    seconds = max(0, min(int(seconds), DRAIN_MAX_SECONDS))
    if renew is not None:
        if not seconds or current_drain_id() != renew:
            raise HTTPException(409, "That drain is not in force")
        drain_until = time.monotonic() + seconds  # same drain_id
    elif seconds:
        if current_drain_id() is None:  # not draining (never, lifted or lapsed): a new drain begins
            drain_id = secrets.token_hex(8)
            logger.warning("Restart drain on for %ss: new queue joins and game starts are refused", seconds)
        drain_until = time.monotonic() + seconds
        if _drain_watch_task is None:
            _drain_watch_task = asyncio.create_task(_watch_drain())
    else:
        was_draining = current_drain_id() is not None
        drain_until, drain_id = 0.0, None
        logger.info("Restart drain ended")
        if was_draining:
            task = asyncio.create_task(_rematch_queues())  # at once; the watcher would also do it within 5 s
            _drain_tasks.add(task)
            task.add_done_callback(_drain_tasks.discard)
    return {"draining": seconds > 0, "seconds_left": drain_seconds_left(), "drain_id": current_drain_id()}


# ---------------- websocket ----------------
async def notify_presence(uid):
    friends = [f["friend_id"] async for f in db.friends.find({"user_id": uid, **IN_ENV}, {"_id": 0})]
    await hub.send_many(friends, {"type": "presence", "user_id": uid, "online": hub.online(uid)})
    g = games.active_game_for(uid)
    if g:
        await games.broadcast(g)


async def handle_social(uid, msg):
    code = str(msg.get("room_code", "")).upper()
    room = await db.rooms.find_one(scoped_query({"code": code, "seats": uid}, ENV), {"_id": 0, "seats": 1})
    if not room:
        return {"type": "error", "message": "Room not found"}
    u = await db.users.find_one({"user_id": uid, **IN_ENV}, {"_id": 0, "username": 1})
    if msg["type"] == "chat":
        text = str(msg.get("text", "")).strip()[:300]
        if not text:
            return None
        doc = {"id": str(uuid.uuid4()), "env": ENV, "room_code": code, "user_id": uid, "username": u["username"], "text": text, "ts": now_iso()}
        await db.chat_messages.insert_one(dict(doc))
        await hub.send_many(room["seats"], {"type": "chat", "message": doc})
    else:
        emoji = str(msg.get("emoji", ""))
        if emoji not in EMOJIS:
            return {"type": "error", "message": "Unknown reaction"}
        await hub.send_many(room["seats"], {"type": "reaction", "room_code": code, "user_id": uid, "emoji": emoji})
    return None


@app.websocket("/api/ws")
async def ws_endpoint(ws: WebSocket):
    # All checked-in clients send the token in the first message, keeping it out of access logs.
    await ws.accept()
    try:
        first = await asyncio.wait_for(ws.receive_json(), timeout=10)
        token = first.get("token") if isinstance(first, dict) and first.get("type") == "auth" else None
        if not isinstance(token, str) or not token:
            raise ValueError("invalid websocket authentication message")
        claims = await run_in_threadpool(verify_session_token, token)
    except (HTTPException, asyncio.TimeoutError, WebSocketDisconnect, ValueError, RuntimeError):
        with suppress(Exception):
            await ws.close(code=4401)
        return
    uid = claims["sub"]
    user = await db.users.find_one({"user_id": uid, **IN_ENV}, {
        "_id": 0, "user_id": 1, "username": 1, "role": 1, "staff_role": 1, "account_status": 1,
        "account_restriction": 1,
    })
    if not user or not user.get("username"):
        METRICS.incr("ws.closed.4428")
        await ws.close(code=4428)
        return
    restriction = await _active_account_restriction(uid, _stored_account_restriction(user))
    if restriction:
        METRICS.incr("ws.closed.4423")
        await ws.send_json({"type": "account_restricted", "message": _restriction_message(restriction),
                            "expires_at": restriction.get("expires_at")})
        await ws.close(code=4423)
        return
    sid = claims.get("sid")
    # From here on, everything sent to this connection goes through its outbox: one writer, in order, and
    # nobody ever waits for this client (ws_outbox.py).
    box = ws_outbox.outbox_for(ws)
    dead = asyncio.Event()
    box.on_dead(lambda _box: dead.set())
    # Register before checking, so a newer login that lands meanwhile still finds and closes this socket.
    socket_sessions[ws] = (uid, sid)
    try:
        await session_guard.check(uid, sid)
    except SessionReplaced:
        socket_sessions.pop(ws, None)
        await _close_replaced_socket(ws)
        ws_outbox.discard(ws)
        return
    except (SessionInvalid, SessionUnavailable) as error:
        socket_sessions.pop(ws, None)
        code = 4401 if isinstance(error, SessionInvalid) else 1013
        METRICS.incr(f"ws.closed.{code}")
        with suppress(Exception):
            await box.aclose(code)
        ws_outbox.discard(ws)
        return
    admin_socket = member_can(user, "admin:overview:read")
    if hub.add(uid, ws):
        await db.users.update_one({"user_id": uid, **IN_ENV}, {"$set": {"last_seen": now_iso()}})
        await notify_presence(uid)
    if admin_socket:
        try:
            await games.audit_admin(uid, "admin_session_connected", target_type="websocket")
        except Exception:
            logger.exception("failed to record admin WebSocket connection")
    METRICS.incr("ws.opened")

    async def handle_voice(msg):
        try:
            await voice_service.handle(uid, ws, msg)
        except Exception:
            logger.warning("Voice signaling request failed")
            await voice_service._error(ws, "Voice service is temporarily unavailable")

    async def handle_game(msg):
        reply = await _game_lane_reply(uid, ws, msg)
        if reply:
            box.enqueue(reply)
            if msg.get("type") == "sync_game" and reply.get("type") == "game_state":
                # This seat has the match state now (restart reconnection hold, game_service.player_synced):
                # only once it has actually been written. Otherwise the hold ends after its waiting period.
                if await box.flush(CLOSE_FLUSH_SECONDS * 5):
                    try:
                        await games.player_synced(reply["game_id"], uid)
                    except Exception:  # noqa: BLE001 - the hold ends at the latest after its waiting period
                        logger.warning("restart readiness not recorded")

    def voice_overflow(msg):
        payload = {"type": "voice_error", "message": "Voice signaling rate limit exceeded"}
        signal_id = msg.get("signal_id")
        if isinstance(signal_id, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,80}", signal_id):
            payload["signal_id"] = signal_id
        return payload

    connection = Connection(
        receive=lambda: receive_limited(ws),
        is_replaced=lambda: session_guard.is_replaced(uid, sid),
        on_replaced=lambda: _close_replaced_socket(ws),
        allow=lambda: hub.allow(uid),
        on_ping=lambda: (voice_service.touch(uid, ws), box.enqueue({"type": "pong"})),
        send=box.enqueue,
        handle_game=handle_game,
        handle_voice=handle_voice,
        voice_overflow=voice_overflow,
        game_overflow=lambda msg: {"type": "error", "message": "Slow down"},
        closed_errors=(WebSocketDisconnect, RuntimeError, ValueError),
    )
    try:
        g = games.active_game_for(uid)
        box.enqueue({"type": "hello", "active_game_id": g["id"] if g else None})
        box.enqueue({"type": "platform_state", **platform_status()})
        await connection.run(dead)
    except (WebSocketDisconnect, RuntimeError, ValueError):
        pass
    finally:
        # Deterministic cleanup, in this order: this connection stops being a target at once (no broadcast,
        # voice or spectator update can be queued for it any more), then its memberships end, then it closes.
        socket_sessions.pop(ws, None)
        last_socket = hub.remove(uid, ws)
        reason = connection.end_reason or box.close_reason or "ended"
        if connection.client_close_code is not None:
            code = connection.client_close_code
            METRICS.incr(f"ws.closed.client.{code if isinstance(code, int) and 1000 <= code <= 4999 else 'other'}")
        else:
            METRICS.incr(f"ws.ended.{reason}")
        if not box.dead:
            box.fail(reason, None)
        try:
            await voice_service.leave_socket(ws)
        except Exception:  # noqa: BLE001 - the rest of the cleanup must still run
            logger.exception("voice cleanup of a closed WebSocket failed")
        try:
            await games.disconnect_spectator(ws, uid)
        except Exception:  # noqa: BLE001
            logger.exception("spectator cleanup of a closed WebSocket failed")
        if admin_socket:
            try:
                await games.audit_admin(uid, "admin_session_disconnected", target_type="websocket")
            except Exception:
                logger.exception("failed to record admin WebSocket disconnection")
        if last_socket:
            _remove_from_queues(uid)
            try:
                await db.users.update_one({"user_id": uid, **IN_ENV}, {"$set": {"last_seen": now_iso()}})
                await notify_presence(uid)
            except Exception:  # noqa: BLE001 - the close below must still happen
                logger.warning("presence update after a closed WebSocket failed")
        if connection.end_reason == "message_too_large":
            with suppress(Exception):
                await box.aclose(MESSAGE_TOO_LARGE_CLOSE)
        elif box.close_reason in ws_outbox.SERVER_CLOSED_REASONS:
            # We end it (it could not keep up, or all queues together were over budget): close it, bounded.
            with suppress(Exception):
                await box.aclose(box.close_code or 1000)
        ws_outbox.discard(ws)


async def _game_lane_reply(uid, ws, msg):
    """One non-voice message of an authenticated connection (the game lane, in arrival order). The reply,
    if any, is returned to be queued for this connection."""
    kind = msg.get("type")
    reply = None
    if kind == "spectator_leave":
        await voice_service.leave_spectator(str(msg.get("game_id", "")), uid, ws)
        await games.leave_spectator(uid, str(msg.get("game_id", "")), ws)
    elif kind == "sync_game":
        game = await games.get(str(msg.get("game_id", "")))
        reply = games.view_for(game, uid) if game and games.seat_of(game, uid) is not None else {"type": "error", "message": "Game not found"}
    elif kind == "game_action":
        reply = await games.handle(uid, msg)
    elif kind == "deal_complete":
        await games.confirm_deal(uid, msg)
    elif kind == "private_lobby_chat":
        reply = await send_private_lobby_message(db, hub, lobby_chat_limiter, uid, msg, ENV)
    elif kind == "spectator_join":
        try:
            await games.join_spectator(uid, str(msg.get("game_id", "")), ws, msg.get("invite"))
        except SpectatorAccessError:
            reply = {"type": "spectator_error", "game_id": msg.get("game_id"),
                     "message": "Match unavailable or spectator access denied"}
    elif kind == "admin_spectator_join":
        game_id = str(msg.get("game_id", ""))
        role_doc = await db.users.find_one({"user_id": uid, **IN_ENV},
                                           {"_id": 0, "user_id": 1, "role": 1, "staff_role": 1})
        if not role_doc or not member_can(role_doc, "admin:spectate"):
            try:
                await games.audit_admin(uid, "authorization_denied", target_type="admin_spectator",
                                        target_id=game_id, success=False, reason="Missing spectator permission")
            except Exception:
                logger.exception("failed to record denied admin spectator subscription")
            reply = {"type": "spectator_error", "game_id": game_id,
                     "message": "Match unavailable or spectator access denied"}
        else:
            try:
                await games.join_admin_spectator(uid, game_id, ws)
                reply = {"type": "admin_spectator_session", "game_id": game_id,
                         "session_id": games.admin_session_id(game_id, uid, ws),
                         "can_view_cards": member_can(role_doc, "admin:cards:view"),
                         "can_use_voice": member_can(role_doc, "admin:voice"),
                         "voice_capacity": voice_service.capacity_for_game(games.games.get(game_id))}
            except SpectatorAccessError as exc:
                reply = {"type": "spectator_error", "game_id": game_id,
                         "message": str(exc) if "limit" in str(exc) else
                         "Match unavailable or spectator access denied"}
    elif kind in ("chat", "reaction"):
        reply = await handle_social(uid, msg)
    return reply


app.include_router(api_router)
app.include_router(clerk_router)

_CORS = cors_settings()
if not _CORS["allow_origins"]:
    logger.info("CORS_ORIGINS is not set: only same-origin browser requests are accepted")
app.add_middleware(
    CORSMiddleware,
    allow_credentials=_CORS["allow_credentials"],
    allow_origins=_CORS["allow_origins"],
    allow_methods=["*"],
    allow_headers=["*"],
)


def _fetch_clerk_owner(user_id):
    """The owner's Clerk record, None when Clerk says it does not exist."""
    try:
        r = requests.get(f"https://api.clerk.com/v1/users/{user_id}", timeout=10,
                         headers={"Authorization": f"Bearer {os.environ['CLERK_SECRET_KEY']}",
                                  "User-Agent": "dehla-pakad"})
    except requests.RequestException as exc:
        raise staff_roles.OwnerCheckUnavailable() from exc
    if r.status_code == 404:
        return None
    if r.status_code != 200:
        raise staff_roles.OwnerCheckUnavailable()
    return r.json()


def _apply_staff_state(migrated, owner_user_id, status, message):
    STAFF_STATE.update({"migrated": bool(migrated), "owner_user_id": owner_user_id if migrated else None,
                        "mode": "staff" if migrated else "legacy", "status": status, "message": message})
    _health_admin_role_cache.clear()


async def reconcile_staff_roles_once():
    async def audit(action, **fields):
        await games.audit_admin(None, action, target_type="player", **fields)

    async def fetch(user_id):
        return await run_in_threadpool(_fetch_clerk_owner, user_id)

    async with admin_role_update_lock(busy_message="Staff role reconciliation is busy"):
        result = await staff_roles.reconcile(db, ENV, owner_user_id=os.environ.get("SUPER_ADMIN_USER_ID"),
                                             fetch_clerk_user=fetch, audit=audit)
    _apply_staff_state(result["mode"] == "staff", result["owner_user_id"], result["status"], result["message"])
    return result


async def staff_roles_worker():
    delay = 30
    while True:
        try:
            result = await reconcile_staff_roles_once()
            if not result.get("retry"):
                logger.info("staff roles: %s (%s mode)", result["message"], result["mode"])
                return
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - retried below
            logger.warning("staff role reconciliation will be retried (%s)", type(exc).__name__)
            STAFF_STATE.update({"status": "pending", "message": "Owner check will be retried"})
        await asyncio.sleep(delay)
        delay = min(delay * 2, 600)


PRIVILEGED_REVALIDATE_SECONDS = 30


async def revalidate_privileged_sessions():
    """End privileged spectator and voice sessions whose account lost the permission or was restricted."""
    uids = {uid for _game_id, uid in list(games.spectators.admin_members)}
    uids |= {uid for session in list(voice_service.sessions.values())
             for uid, member in list(session["members"].items()) if member.get("admin_spectator")}
    uids |= games.privileged.users()
    revoked = 0
    for uid in uids:
        user = await db.users.find_one({"user_id": uid, **IN_ENV}, {
            "_id": 0, "user_id": 1, "role": 1, "staff_role": 1, "account_status": 1, "account_restriction": 1})
        allowed = bool(user and member_can(user, "admin:spectate")
                       and not await _active_account_restriction(uid, _stored_account_restriction(user)))
        if allowed:
            await _end_unpermitted_grants(uid, {p for p in ("admin:cards:view", "admin:voice") if member_can(user, p)})
            continue
        await games.revoke_admin_spectators(uid)
        await voice_service.revoke_admin_user(uid)
        revoked += 1
        try:
            await games.audit_admin(uid, "privileged_session_revoked", target_type="websocket",
                                    reason="Permission no longer held")
        except Exception:
            logger.warning("failed to record a revoked privileged session")
    return revoked


VOICE_SWEEP_SECONDS = 15


async def voice_sweep_worker():
    """Remove voice members that stopped sending anything (voice.STALE_AFTER_SECONDS). This used to run inside
    every client's ping, which made the pong wait for voice."""
    while True:
        await asyncio.sleep(VOICE_SWEEP_SECONDS)
        try:
            await voice_service.sweep_stale()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - checked again next round
            logger.warning("voice stale-member sweep failed (%s)", type(exc).__name__)


async def privileged_session_worker():
    while True:
        await asyncio.sleep(PRIVILEGED_REVALIDATE_SECONDS)
        try:
            await revalidate_privileged_sessions()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - checked again next round
            logger.warning("privileged session check failed (%s)", type(exc).__name__)


@app.on_event("startup")
async def startup():
    for old, new in RETIRED_ROLES.items():
        await db.users.update_many({"role": old, **IN_ENV}, {"$set": {"role": new}})
    # The stored mode applies before the first request, so a restart never falls back to legacy roles.
    stored = await staff_roles.load_state(db, ENV)
    _apply_staff_state(stored.get("migrated"), stored.get("owner_user_id"), "pending", "Owner check is running")
    app.state.staff_roles_task = asyncio.create_task(staff_roles_worker())
    # Read before the first request where possible; until it is read, new matches are refused.
    try:
        await apply_maintenance_doc(await maintenance.load(db.admin_state, ENV))
    except Exception as exc:  # noqa: BLE001 - the worker keeps trying; running matches are unaffected
        logger.warning("maintenance state not read at startup: new matches wait for it (%s)", type(exc).__name__)
    app.state.maintenance_task = asyncio.create_task(maintenance_worker())
    app.state.privileged_session_task = asyncio.create_task(privileged_session_worker())
    app.state.index_task = asyncio.create_task(ensure_indexes())
    # Already there on a normal restart. On a new database the worker confirms them once they are built.
    await confirm_settlement_indexes()
    try:
        await recover_stake_holds()
    except Exception as exc:
        logger.warning("interrupted stake starts will be recovered later (%s)", type(exc).__name__)
    # A room that still has its hold is not decided yet: it must not be started again.
    await db.rooms.update_many(scoped_query({"status": "starting", "stake_hold": {"$exists": False}}, ENV),
                               {"$set": {"status": "lobby"}})
    await db.rooms.delete_many(scoped_query({"status": "lobby", "is_public": True}, ENV))  # queue is in-memory; stale public lobbies cannot recover
    # Restart recovery: the previous backend's heartbeat is read BEFORE ours replaces it. Until it is read,
    # matches stay held (the worker keeps trying); downtime never counts against a player's timer.
    games.restart_ref_known = False
    try:
        await read_previous_heartbeat()
    except Exception as exc:  # noqa: BLE001
        logger.warning("previous heartbeat not read yet: matches stay held (%s)", type(exc).__name__)
    app.state.heartbeat_task = asyncio.create_task(heartbeat_worker())
    # Every match is held (in memory) until the stored maintenance state has been read and applied by a pause
    # pass: a restart never lets a match play before the server knows whether maintenance pauses it.
    await games.load_active(hold=True)
    STARTUP["matches_loaded"] = True
    # Restart reconnection hold: a held match whose clock waits for a human player continues once that player
    # has reconnected and received the state, or 30 s after this moment. A player's readiness may end the hold
    # directly only while maintenance does not pause matches (otherwise the pause pass decides).
    games.ready_at = games.clock()
    games.restart_release_allowed = lambda: (_desired_pause() or ("unknown",))[0] not in ("pause", "unknown")
    try:
        await apply_pause_requests()  # administrators' pauses that were requested but maybe not stored
    except Exception as exc:  # noqa: BLE001 - the worker retries every round
        logger.warning("pause requests will be applied later (%s)", type(exc).__name__)
    _start_pause_pass()
    app.state.settlement_task = asyncio.create_task(settlement_worker())
    # Performance and voice housekeeping: one task each for the whole process.
    app.state.voice_sweep_task = asyncio.create_task(voice_sweep_worker())
    app.state.loop_lag_task = asyncio.create_task(perf_metrics.loop_lag_monitor())
    app.state.perf_log_task = asyncio.create_task(perf_metrics.log_worker())


@app.on_event("shutdown")
async def shutdown_db_client():
    # Graceful shutdown: hold every match first (nothing moves after this), then store the shutdown time, so
    # the next start credits exactly the downtime. If the write fails, the last beat (at most 2 s earlier) is
    # used: the credit is then slightly smaller, never larger.
    # First stop everything that could release a hold or move a match: the maintenance worker and its pause
    # passes (a startup-recovery pass must never end a shutdown hold), and the heartbeat. games.halting makes
    # any of them that is still finishing do nothing.
    games.halting = True
    for task in (getattr(app.state, "maintenance_task", None), *list(_pause_pass_tasks),
                 getattr(app.state, "heartbeat_task", None)):
        if task:
            task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await task
    await stop_gracefully()
    await voice_service.close_all()
    for task in (app.state.settlement_task, app.state.index_task, app.state.staff_roles_task,
                 app.state.privileged_session_task):
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
    # The voice sweep and the performance workers hold no game state; stop whichever were started.
    for name in ("voice_sweep_task", "loop_lag_task", "perf_log_task"):
        task = getattr(app.state, name, None)
        if task:
            task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await task
    client.close()
