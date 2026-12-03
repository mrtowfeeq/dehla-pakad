"""Owner recovery: make one existing account a platform administrator, from the server only.

    python owner_recovery.py <path to backend.env> <Clerk user ID>            # shows what would change
    python owner_recovery.py <path to backend.env> <Clerk user ID> --apply    # asks for the username, then applies

Use it only when no Super Admin can sign in and no other administrator exists to take over (see
docs/admin-roles.md, "Owner recovery"). It never grants Super Admin itself: after it, put the same ID in
SUPER_ADMIN_USER_ID and restart the backend, and the normal owner check at startup does the rest.

The account must already exist in this environment with a username, must not be banned or suspended, and
Clerk must confirm it exists, is not banned or locked, and has a verified email address. The change is
written to the audit log. Nothing secret is printed.
"""

import asyncio
import sys

import requests
from dotenv import dotenv_values
from motor.motor_asyncio import AsyncIOMotorClient

import audit_chain
import staff_roles


def clerk_user(secret_key, user_id):
    r = requests.get(f"https://api.clerk.com/v1/users/{user_id}", timeout=10,
                     headers={"Authorization": f"Bearer {secret_key}", "User-Agent": "dehla-pakad"})
    if r.status_code == 404:
        return None
    r.raise_for_status()
    return r.json()


def recovery_problem(user, clerk):
    if not user or not user.get("username"):
        return "this account has not signed in to this environment or has no username"
    if user.get("account_status") in {"banned", "suspended"} or isinstance(user.get("account_restriction"), dict):
        return "this account is banned or suspended"
    return staff_roles.clerk_owner_problem(clerk)


async def run(config, user_id, apply, confirm):
    env = "live" if str(config.get("CLERK_PUBLISHABLE_KEY", "")).startswith("pk_live_") else "preview"
    client = AsyncIOMotorClient(config["MONGO_URL"], appname="dehla-pakad-owner-recovery",
                                serverSelectionTimeoutMS=10000)
    try:
        db = client[config["DB_NAME"]]
        user = await db.users.find_one({"user_id": user_id, "env": env}, {"_id": 0})
        clerk = clerk_user(config["CLERK_SECRET_KEY"], user_id)
        problem = recovery_problem(user, clerk)
        if problem:
            print(f"refused: {problem}")
            return 3
        state = await staff_roles.load_state(db, env)
        migrated = bool(state.get("migrated"))
        print(f"environment: {env}; staff roles: {'migrated' if migrated else 'legacy (not migrated yet)'}")
        print(f"account: @{user['username']} (current role: {user.get('staff_role') or user.get('role')})")
        if user.get("role") == "admin":
            print("already an administrator: set SUPER_ADMIN_USER_ID to this ID and restart the backend")
            return 0
        print("change: platform administrator (legacy role admin" + (", staff role platform_admin)" if migrated else ")"))
        if not apply:
            print("dry run: nothing was changed (add --apply to change it)")
            return 0
        if confirm(f"Type the username @{user['username']} to confirm: ").strip().lstrip("@") != user["username"]:
            print("cancelled: nothing was changed")
            return 1
        # Never Super Admin: only the startup owner check grants that.
        update = {"role": "admin", **({"staff_role": "platform_admin"} if migrated else {})}
        # Audit first: if the record cannot be written, nothing is changed.
        await audit_chain.append(db.admin_audit_logs, {
            "env": env, "admin_id": None, "action": "owner_recovery_admin_granted", "target_type": "player",
            "target_id": user_id, "timestamp": staff_roles.now_iso(),
            "success": True, "reason": "Owner recovery run on the server",
            "previous_value": {"role": user.get("role"), "staff_role": user.get("staff_role")},
            "new_value": update,
        }, env)
        result = await db.users.update_one(
            {"user_id": user_id, "env": env, "role": user.get("role"), "staff_role": user.get("staff_role")},
            {"$set": {**update, "staff_role_updated_at": staff_roles.now_iso()}})
        if not result.matched_count:
            await audit_chain.append(db.admin_audit_logs, {
                "env": env, "admin_id": None, "action": "owner_recovery_skipped", "target_type": "player",
                "target_id": user_id, "timestamp": staff_roles.now_iso(), "success": False,
                "reason": "Account changed meanwhile; nothing was changed",
            }, env)
            print("refused: the account changed meanwhile; run it again")
            return 3
        print("done: now set SUPER_ADMIN_USER_ID to this ID in backend.env and restart the backend")
        return 0
    finally:
        client.close()


def main(args):
    flags = [a for a in args if a.startswith("--")]
    rest = [a for a in args if not a.startswith("--")]
    if len(rest) != 2 or set(flags) - {"--apply"}:
        print("usage: owner_recovery.py <path to backend.env> <Clerk user ID> [--apply]", file=sys.stderr)
        return 2
    try:
        return asyncio.run(run(dotenv_values(rest[0], interpolate=False), rest[1], "--apply" in flags, input))
    except Exception as exc:  # never print the text: it can contain the connection string or a key
        print(f"owner recovery could not be completed: {type(exc).__name__}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
