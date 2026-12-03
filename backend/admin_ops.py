"""Admin role permissions and safe operational lobby projections."""

from datetime import datetime, timezone

try:
    from backend.game_types import definition, game_type_of
except ModuleNotFoundError:  # pragma: no cover - run from the backend folder
    from game_types import definition, game_type_of


ROLES = ("admin", "moderator", "support", "member")
DEFAULT_ROLE = "member"
ROLE_RANK = {role: len(ROLES) - index for index, role in enumerate(ROLES)}
ROLE_PERMISSIONS = {
    "admin": frozenset({
        "admin:overview:read", "admin:lobbies:read", "admin:spectate", "admin:voice",
        "admin:players:read", "admin:roles:manage", "admin:audit:read",
        "admin:system-health:read",
        "player:read", "player:moderate", "player:ban", "player:notes:write",
    }),
    # admin:voice keeps v1.1.0 behaviour (admin spectators could join voice); private cards are never legacy.
    "moderator": frozenset({"admin:overview:read", "admin:lobbies:read", "admin:spectate", "admin:voice",
                             "player:read", "player:moderate", "player:notes:write"}),
    "support": frozenset({"admin:overview:read", "admin:lobbies:read", "player:read"}),
    "member": frozenset(),
}


# ---- v1.2.0 staff roles ----
# Staff roles replace the legacy roles once the owner (SUPER_ADMIN_USER_ID) is confirmed and the
# one-time migration has run. Every staff role is written together with a legacy `role` value
# (LEGACY_ROLE_FOR_STAFF), so v1.1.0 keeps working after a rollback: it reads `role` only.
STAFF_ROLES = ("super_admin", "platform_admin", "wallet_admin", "moderator", "support", "read_only")
# Super Admin is never assigned through the API: it follows the configured owner identity.
ASSIGNABLE_STAFF_ROLES = ("platform_admin", "wallet_admin", "moderator", "support", "read_only", "member")
LEGACY_ROLE_FOR_STAFF = {
    "super_admin": "admin", "platform_admin": "admin", "moderator": "moderator", "support": "support",
    # No v1.1.0 role is narrow enough: these accounts have no staff access after a rollback.
    "wallet_admin": "member", "read_only": "member", "member": "member",
}
STAFF_FOR_LEGACY = {"admin": "platform_admin", "moderator": "moderator", "support": "support", "member": "member"}
STAFF_ROLE_LABELS = {
    "super_admin": "Super Admin", "platform_admin": "Platform Admin", "wallet_admin": "Wallet Admin",
    "moderator": "Moderator", "support": "Support", "read_only": "Read-only", "member": "Player",
}
# Permissions marked "later" are declared now so the matrix is reviewed once; no endpoint grants
# them until their phase ships.
ALL_STAFF_PERMISSIONS = frozenset({
    "admin:overview:read", "admin:lobbies:read", "admin:spectate", "admin:players:read",
    "admin:administrators:read", "admin:roles:manage", "admin:audit:read", "admin:system-health:read",
    "player:read", "player:moderate", "player:ban", "player:notes:write",
    # later phases
    "admin:maintenance:manage", "admin:matches:cancel", "admin:matches:pause", "admin:voice", "admin:cards:view",
    "player:pii:read", "player:sessions:manage",
    "wallet:read", "wallet:adjust", "settlements:read", "settlements:retry",
})
STAFF_ROLE_PERMISSIONS = {
    "super_admin": ALL_STAFF_PERMISSIONS,
    "platform_admin": ALL_STAFF_PERMISSIONS - {"admin:roles:manage", "wallet:adjust"},
    "wallet_admin": frozenset({"admin:overview:read", "admin:lobbies:read", "player:read",
                               "wallet:read", "wallet:adjust", "settlements:read", "settlements:retry"}),
    "moderator": frozenset({"admin:overview:read", "admin:lobbies:read", "admin:spectate", "admin:voice",
                            "player:read", "player:moderate", "player:notes:write"}),
    "support": frozenset({"admin:overview:read", "admin:lobbies:read", "player:read",
                          "player:pii:read", "player:sessions:manage", "wallet:read"}),
    "read_only": frozenset({"admin:overview:read", "admin:lobbies:read", "settlements:read",
                            "admin:system-health:read"}),
    "member": frozenset(),
}
# Legacy mode (before the migration) keeps the v1.1.0 permissions, plus the read-only
# Administrators and Audit Logs pages for the legacy admin role.
LEGACY_EXTRA_PERMISSIONS = {"admin": frozenset({"admin:administrators:read"})}


def resolve_staff_role(user, *, migrated, owner_user_id):
    """The staff role a stored user document grants, or None in legacy mode.

    A staff role counts only while its legacy `role` still matches; otherwise the record was changed
    by an older release (rollback) and the legacy role wins. Super Admin also requires the owner identity.
    """
    if not migrated:
        return None
    user = user or {}
    legacy = effective_admin_role(user.get("role"))
    staff = user.get("staff_role")
    if staff in STAFF_ROLE_PERMISSIONS and LEGACY_ROLE_FOR_STAFF[staff] == legacy:
        if staff != "super_admin" or (owner_user_id and user.get("user_id") == owner_user_id):
            return staff
        return "platform_admin"
    return STAFF_FOR_LEGACY[legacy]


def staff_permissions(user, *, migrated, owner_user_id):
    staff = resolve_staff_role(user, migrated=migrated, owner_user_id=owner_user_id)
    if staff is not None:
        return STAFF_ROLE_PERMISSIONS[staff]
    legacy = effective_admin_role((user or {}).get("role"))
    return ROLE_PERMISSIONS[legacy] | LEGACY_EXTRA_PERMISSIONS.get(legacy, frozenset())


def staff_role_change_denial(actor_id, target_id, actor_permissions, current_staff, new_staff):
    """Denial reason for a role change after the migration, or None when permitted."""
    if "admin:roles:manage" not in actor_permissions:
        return "Not allowed"
    if target_id == actor_id:
        return "Administrators cannot change their own role"
    if new_staff == "super_admin":
        return "Super Admin follows the configured owner account and cannot be assigned here"
    if new_staff not in ASSIGNABLE_STAFF_ROLES:
        return "Invalid role"
    if current_staff == "super_admin":
        return "The Super Admin role cannot be changed here"
    return None


def effective_admin_role(role):
    return role if role in ROLE_PERMISSIONS else DEFAULT_ROLE


def has_admin_permission(role, permission):
    return permission in ROLE_PERMISSIONS[effective_admin_role(role)]


def admin_audit_activity_visible(role):
    return has_admin_permission(role, "admin:audit:read")


def is_bootstrap_admin(verified_emails, configured_emails):
    """Match only verified Clerk email addresses against the explicit allowlist."""
    allowlist = {email.strip().casefold() for email in configured_emails.split(",") if email.strip()}
    return any(isinstance(email, str) and email.strip().casefold() in allowlist
               for email in verified_emails)


def role_change_denial(actor_id, target_id, actor_role, current_role, new_role, admin_count):
    """Return a stable denial reason for role changes, or None when permitted."""
    if target_id == actor_id:
        return "Administrators cannot change their own role"
    if new_role not in ROLES:
        return "Invalid role"
    if ROLE_RANK.get(new_role, -1) > ROLE_RANK.get(effective_admin_role(actor_role), -1):
        return "Not allowed"
    if effective_admin_role(current_role) == "admin" and new_role != "admin" and admin_count <= 1:
        return "Keep at least one admin"
    return None


def _public_player(player, seat, user=None, online=False):
    user = user or {}
    return {
        "seat": seat,
        "team": seat % 2,
        "username": player.get("username") or user.get("username"),
        "display_name": player.get("display_name") or user.get("display_name") or user.get("username") or player.get("username"),
        "avatar_color": player.get("avatar_color") or user.get("avatar_color"),
        "avatar_icon": player.get("avatar_icon") or user.get("avatar_icon"),
        "is_bot": bool(player.get("is_bot")),
        "online": bool(player.get("is_bot") or online),
    }


def _duration_seconds(started_at, ended_at=None, now=None):
    def parse(value):
        if not isinstance(value, str):
            return None
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed
        except ValueError:
            return None

    start = parse(started_at)
    end = parse(ended_at) or now or datetime.now(timezone.utc)
    return max(0, int((end - start).total_seconds())) if start else 0


def admin_lobby_projection(room, game, users_by_id, online_by_user, spectator_count, *, now=None):
    """Return lobby operations data without Mongo/Clerk identifiers or hidden card state."""
    game = game or {}
    state = game.get("state") if isinstance(game.get("state"), dict) else {}
    game_players = {
        player.get("user_id"): player for player in game.get("players", ())
        if isinstance(player, dict) and player.get("user_id")
    }
    bot_users = room.get("bots") if isinstance(room.get("bots"), dict) else {}
    players = []
    game_def = definition(game_type_of(room))
    seat_limit = game_def.seats if game_def else len(room.get("seats") or ())
    for seat, uid in enumerate(room.get("seats", ())[:seat_limit]):
        if not uid:
            continue
        player = game_players.get(uid) or bot_users.get(uid) or {}
        user = users_by_id.get(uid, {})
        players.append(_public_player(player, seat, user, online_by_user.get(uid, False)))

    host = users_by_id.get(room.get("host_id"), {})
    host_bot = bot_users.get(room.get("host_id"), {})
    status = {"lobby": "waiting", "playing": "playing", "active": "playing", "finished": "completed", "cancelled": "cancelled"}.get(
        game.get("status") or room.get("status"), "waiting"
    )
    turn = state.get("turn")
    current_player = next((p["display_name"] or p["username"] for p in players if p["seat"] == turn), None)
    started_at = game.get("created_at")
    ended_at = game.get("finished_at")
    now = now or datetime.now(timezone.utc)
    duration = (game.get("result_summary") or {}).get("duration_seconds")
    if not isinstance(duration, int) or duration < 0:
        duration = _duration_seconds(started_at, ended_at, now)
    state_summary = None
    if game:
        state_summary = {
            "phase": state.get("phase"),
            "round": state.get("round_no"),
            "current_player": current_player,
            "scores": list(state.get("scores", ()))[:2] if isinstance(state.get("scores"), (list, tuple)) else [],
            "tricks_won": list(state.get("tricks_won", ()))[:2] if isinstance(state.get("tricks_won"), (list, tuple)) else [],
        }

    return {
        # Private room codes are bearer join credentials; staff monitoring must not
        # disclose them to roles that only have read access to lobby operations.
        "code": room.get("code") if room.get("is_public") else None,
        "room_type": "public" if room.get("is_public") else "private",
        "owner": host.get("display_name") or host.get("username") or host_bot.get("username") or "Unknown",
        "players": players,
        "occupied_seats": len(players),
        "game_type": game_type_of(room),
        "seat_limit": seat_limit,
        "status": status,
        "created_at": room.get("created_at"),
        "match_started_at": started_at,
        "match_duration_seconds": duration,
        "spectator_count": max(0, int(spectator_count)),
        "disconnected_players": any(not p["online"] and not p["is_bot"] for p in players),
        "current_state": state_summary,
        "settings": {
            "target": room.get("target"),
            "turn_duration": room.get("turn_duration"),
            "dealer_seat": room.get("dealer_seat"),
            "spectators_enabled": bool(room.get("spectators_enabled")),
        },
        "game_id": game.get("id") if game.get("status") == "active" else None,
        "watch_allowed": bool(game.get("status") == "active"),
    }
