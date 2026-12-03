"""Staff role migration and owner (Super Admin) reconciliation.

The owner is the Clerk user ID in SUPER_ADMIN_USER_ID: an immutable identity, set by whoever controls
the server's environment file. Nothing in the API can grant Super Admin.

``reconcile`` runs at startup, under the role-mutation lock. It is idempotent:

* Until a valid owner is confirmed, nothing is written and the platform stays in legacy (v1.1.0) mode.
* The first time a valid owner is confirmed, every legacy staff account gets the matching staff role
  (admin -> platform_admin, moderator, support) and the owner gets super_admin. A state document marks
  the migration as done.
* Afterwards it repairs records an older release changed (a rollback), moves Super Admin when the
  configured owner changes to another valid account, and removes Super Admin from anyone else.
* It never removes the current Super Admin unless a valid replacement is confirmed, so the platform is
  never left without one, and it never promotes an account that was not already a staff administrator.
"""

import logging
from datetime import datetime, timezone

try:
    from backend.admin_ops import LEGACY_ROLE_FOR_STAFF, STAFF_FOR_LEGACY, STAFF_ROLE_PERMISSIONS, effective_admin_role
except ModuleNotFoundError:  # pragma: no cover - run from the backend folder
    from admin_ops import LEGACY_ROLE_FOR_STAFF, STAFF_FOR_LEGACY, STAFF_ROLE_PERMISSIONS, effective_admin_role

log = logging.getLogger(__name__)

STATE_KEY = "staff_roles"
LEGACY_STAFF_ROLES = ("admin", "moderator", "support")


class OwnerCheckUnavailable(Exception):
    """Clerk could not be asked; try again later instead of treating the owner as invalid."""


def state_id(env):
    return f"{env}:{STATE_KEY}"


def now_iso():
    # The same format as audit record timestamps, so the two compare as strings.
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


_now = now_iso


async def legacy_role_changes(db, env):
    """Latest role change per account written by an older release (no chain position, no chain_error).

    v1.1.0 audits every role change it makes; v1.2.0 records are chained (or flagged chain_error)."""
    rows = await db.admin_audit_logs.find(
        {"env": env, "action": "role_changed", "success": True, "seq": {"$exists": False},
         "chain_error": {"$exists": False}},
        {"_id": 0, "target_id": 1, "timestamp": 1},
    ).to_list(None)
    latest = {}
    for row in rows:
        target, stamp = row.get("target_id"), str(row.get("timestamp") or "")
        if target and stamp > latest.get(target, ""):
            latest[target] = stamp
    return latest


async def load_state(db, env):
    doc = await db.admin_state.find_one({"_id": state_id(env)}, {"_id": 0})
    return doc or {}


def clerk_owner_problem(clerk_user):
    """Why a Clerk user record cannot be the owner, or None. Only verified email addresses count."""
    if not isinstance(clerk_user, dict):
        return "Owner account was not found in Clerk"
    if clerk_user.get("banned") or clerk_user.get("locked"):
        return "Owner account is banned or locked in Clerk"
    verified = [e for e in clerk_user.get("email_addresses") or ()
                if (e.get("verification") or {}).get("status") == "verified"]
    if not verified:
        return "Owner account has no verified email address"
    return None


def local_owner_problem(user, *, current_owner_id):
    if not user:
        return "Owner account has not signed in to this environment yet"
    if not user.get("username"):
        return "Owner account has not finished creating a profile"
    if user.get("account_status") in {"banned", "suspended"} or isinstance(user.get("account_restriction"), dict):
        return "Owner account is restricted"
    legacy = effective_admin_role(user.get("role"))
    # Only an existing administrator can become the owner: a mistyped ID cannot promote a player.
    if legacy != "admin" and not (user.get("staff_role") == "super_admin" and user.get("user_id") == current_owner_id):
        return "Owner account must already be an administrator"
    return None


async def reconcile(db, env, *, owner_user_id, fetch_clerk_user, audit):
    """Bring staff roles in line with the configured owner. Returns a status dict for System health.

    ``fetch_clerk_user(user_id)`` returns the Clerk user dict, None when Clerk says it does not exist,
    or raises OwnerCheckUnavailable. ``audit(action, **fields)`` writes an audit record.
    """
    in_env = {"env": env}
    state = await load_state(db, env)
    migrated = bool(state.get("migrated"))
    stored_owner = state.get("owner_user_id") if migrated else None
    owner_user_id = (owner_user_id or "").strip() or None

    problem = None
    confirmed_owner = None
    if owner_user_id is None:
        problem = "SUPER_ADMIN_USER_ID is not configured"
    else:
        user = await db.users.find_one({"user_id": owner_user_id, **in_env}, {"_id": 0})
        problem = local_owner_problem(user, current_owner_id=stored_owner)
        if problem is None:
            try:
                problem = clerk_owner_problem(await fetch_clerk_user(owner_user_id))
            except OwnerCheckUnavailable:
                return {"mode": "staff" if migrated else "legacy", "owner_user_id": stored_owner,
                        "status": "pending", "message": "Owner check is waiting for Clerk", "retry": True}
        if problem is None:
            confirmed_owner = owner_user_id

    if not migrated and confirmed_owner is None:
        return {"mode": "legacy", "owner_user_id": None, "status": "warning",
                "message": f"Staff roles are in legacy mode: {problem}", "retry": False}

    owner = confirmed_owner or stored_owner
    changes = []

    async def set_staff(user, staff, reason):
        legacy = LEGACY_ROLE_FOR_STAFF[staff]
        stamp = now_iso()
        update = ({"$set": {"role": legacy, "staff_role_updated_at": stamp}, "$unset": {"staff_role": ""}}
                  if staff == "member"
                  else {"$set": {"role": legacy, "staff_role": staff, "staff_role_updated_at": stamp}})
        previous = {"role": user.get("role"), "staff_role": user.get("staff_role")}
        # Audit first: a change is never stored without a record. If the update then finds the account
        # changed meanwhile, a second record says it was skipped.
        await audit("staff_role_reconciled", target_id=user["user_id"], reason=reason,
                    previous_value=previous, new_value={"role": legacy, "staff_role": None if staff == "member" else staff})
        result = await db.users.update_one(
            {"user_id": user["user_id"], **in_env, "role": user.get("role"), "staff_role": user.get("staff_role")},
            update)
        if result.matched_count:
            changes.append(user["user_id"])
        else:
            await audit("staff_role_reconcile_skipped", target_id=user["user_id"], success=False,
                        reason="Account changed meanwhile; checked again at the next start")

    # Owner first, so there is never a moment without a Super Admin.
    owner_doc = await db.users.find_one({"user_id": owner, **in_env}, {"_id": 0}) if owner else None
    if owner_doc and (owner_doc.get("staff_role") != "super_admin" or owner_doc.get("role") != "admin"):
        await set_staff(owner_doc, "super_admin",
                        "Owner confirmed" if owner_doc.get("staff_role") != "super_admin"
                        else "Owner legacy role restored after a rollback")

    candidates = await db.users.find(
        {**in_env, "$or": [{"staff_role": {"$exists": True}}, {"role": {"$in": list(LEGACY_STAFF_ROLES)}}]},
        {"_id": 0, "user_id": 1, "role": 1, "staff_role": 1, "staff_role_updated_at": 1},
    ).to_list(None)
    legacy_changes = await legacy_role_changes(db, env) if migrated else {}
    for user in candidates:
        if user["user_id"] == owner:
            continue
        legacy = effective_admin_role(user.get("role"))
        staff = user.get("staff_role")
        if staff == "super_admin":
            # Not the owner: keep the access an administrator had, nothing more.
            await set_staff(user, "platform_admin" if legacy == "admin" else STAFF_FOR_LEGACY[legacy],
                            "Super Admin belongs only to the configured owner")
        elif staff in STAFF_ROLE_PERMISSIONS and LEGACY_ROLE_FOR_STAFF[staff] == legacy:
            # Matching is not enough when an older release changed the role after the staff role was set:
            # v1.1.0 stores Wallet Admin and Read-only as member, so "demoted to member" looks unchanged.
            changed_later = legacy_changes.get(user["user_id"], "") > str(user.get("staff_role_updated_at") or "")
            if changed_later and STAFF_FOR_LEGACY[legacy] != staff:
                await set_staff(user, STAFF_FOR_LEGACY[legacy],
                                "Role changed by an older release after the staff role was set")
            continue
        elif staff is None and legacy == "member":
            continue
        else:
            # Missing, unknown, or changed by an older release: the legacy role decides.
            await set_staff(user, STAFF_FOR_LEGACY[legacy],
                            "Initial staff role migration" if not migrated else "Legacy role changed by an older release")

    new_state = {"migrated": True, "owner_user_id": owner}
    if not migrated or stored_owner != owner:
        # Audit first; the state write is the last step, so an interrupted run is simply repeated.
        await audit("staff_roles_migrated" if not migrated else "super_admin_transferred",
                    target_id=owner, reason="Owner identity confirmed",
                    previous_value={"owner_user_id": stored_owner}, new_value={"owner_user_id": owner,
                                                                               "accounts_updated": len(changes)})
        await db.admin_state.update_one(
            {"_id": state_id(env)},
            {"$set": {**new_state, "env": env, "updated_at": now_iso()},
             "$setOnInsert": {"migrated_at": now_iso()}},
            upsert=True)
    status = "ok" if confirmed_owner else "warning"
    message = "Owner confirmed" if confirmed_owner else f"Configured owner not applied: {problem}"
    return {"mode": "staff", "owner_user_id": owner, "status": status, "message": message, "retry": False,
            "accounts_updated": len(changes)}
