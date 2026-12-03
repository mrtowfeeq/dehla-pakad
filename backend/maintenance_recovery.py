"""Server-console control of administrative maintenance, for when nobody can use Admin > Maintenance.

    python maintenance_recovery.py <path to backend.env> status
    python maintenance_recovery.py <path to backend.env> activate --reason "..."   [--apply]
    python maintenance_recovery.py <path to backend.env> reopen                     [--apply]

Without --apply it only shows what would change. With --apply it asks, at the terminal, for the
environment name to be typed back, writes an audit record first, then changes the stored state by
compare-and-set. A running backend picks the change up within a few seconds (and a match start always
reads the stored state itself, so nothing can start once it is stored).

Who may use it: only a server operator who can read the backend's environment file. The tool does not
rely on network location. It refuses to run when the file can be read or written by other users (it must
be chmod 600), when it is not run as the file's owner (the service user) or root, and without an
interactive terminal. The audit record names the operating-system account that ran it. Nothing secret is
printed. See docs/admin-maintenance.md, "Recovery".
"""

import asyncio
import getpass
import os
import socket
import stat
import sys

from dotenv import dotenv_values
from motor.motor_asyncio import AsyncIOMotorClient

import audit_chain
import maintenance


def environment_of(config):
    return "live" if str(config.get("CLERK_PUBLISHABLE_KEY", "")).startswith("pk_live_") else "preview"


def operator_problem(env_file, *, posix=None, euid=None, isatty=None):
    """Why this account may not use the tool, or None."""
    posix = os.name == "posix" if posix is None else posix
    if not os.path.isfile(env_file):
        return "the environment file does not exist"
    if posix:
        info = os.stat(env_file)
        if info.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
            return "the environment file can be read or written by other users (it must be chmod 600)"
        euid = os.geteuid() if euid is None else euid
        if euid not in (0, info.st_uid):
            return "run it as the service user that owns the environment file (sudo -u dehla) or as root"
    if not (sys.stdin.isatty() if isatty is None else isatty):
        return "it needs a person at an interactive terminal"
    return None


def operator_name():
    who = os.environ.get("SUDO_USER") or getpass.getuser()
    return f"{who}@{socket.gethostname()}"


async def run(config, action, reason, apply, confirm):
    env = environment_of(config)
    client = AsyncIOMotorClient(config["MONGO_URL"], appname="dehla-pakad-maintenance-recovery",
                                serverSelectionTimeoutMS=10000)
    try:
        db = client[config["DB_NAME"]]
        doc = await maintenance.load(db.admin_state, env)
        print(f"environment: {env}")
        print(f"maintenance: {maintenance.effective(doc)} (stored: {doc['state']}, revision {doc['rev']})")
        if doc["reason"]:
            print(f"reason shown to players: {doc['reason']}")
        if action == "status":
            return 0
        actor = {"user_id": None, "username": None, "source": "server_console", "operator": operator_name()}
        try:
            fields = maintenance.planned(doc, action, reason=reason, actor=actor)
        except maintenance.InvalidChange as exc:
            print(f"refused: {exc}")
            return 3
        print(f"change: {action} -> {fields.get('state', doc['state'])}")
        if not apply:
            print("dry run: nothing was changed (add --apply to change it)")
            return 0
        if confirm(f"Type the environment name '{env}' to confirm: ").strip() != env:
            print("cancelled: nothing was changed")
            return 1
        # Audit first: if the record cannot be written, nothing is changed.
        await audit_chain.append(db.admin_audit_logs, {
            "env": env, "admin_id": None, "action": "maintenance_change_requested", "target_type": "maintenance",
            "target_id": env, "timestamp": maintenance.now_iso(), "success": True, "source": "server_console",
            "operator": actor["operator"], "reason": reason or "Server-console maintenance change",
            "previous_value": {k: doc.get(k) for k in ("state", "rev", "reason")},
            "new_value": {"action": action, "state": fields.get("state")},
        }, env)
        try:
            new = await maintenance.store(db.admin_state, env, doc["rev"], fields)
        except maintenance.StaleRevision:
            print("refused: the maintenance state changed meanwhile; run it again")
            return 3
        await audit_chain.append(db.admin_audit_logs, {
            "env": env, "admin_id": None, "target_type": "maintenance", "target_id": env,
            "action": "maintenance_activated" if action == "activate" else "maintenance_reopened",
            "timestamp": maintenance.now_iso(), "success": True, "source": "server_console",
            "operator": actor["operator"], "reason": reason or "Server-console maintenance change",
            "new_value": {k: new.get(k) for k in ("state", "rev", "reason")},
        }, env)
        print(f"done: maintenance is now {maintenance.effective(new)} (revision {new['rev']})")
        return 0
    finally:
        client.close()


def main(args, *, confirm=input):
    flags = [a for a in args if a.startswith("--")]
    rest = [a for a in args if not a.startswith("--")]
    reason = None
    if "--reason" in args:
        i = args.index("--reason")
        if i + 1 >= len(args):
            rest = []
        else:
            reason = args[i + 1]
            rest = [a for a in rest if a != reason]
    if len(rest) != 2 or rest[1] not in ("status", "activate", "reopen") or set(flags) - {"--apply", "--reason"}:
        print("usage: maintenance_recovery.py <path to backend.env> status|activate|reopen [--reason TEXT] [--apply]",
              file=sys.stderr)
        return 2
    env_file, action = rest
    problem = operator_problem(env_file) if action != "status" else None
    if problem:
        print(f"refused: {problem}", file=sys.stderr)
        return 4
    try:
        return asyncio.run(run(dotenv_values(env_file, interpolate=False), action, reason, "--apply" in flags, confirm))
    except Exception as exc:  # never print the text: it can contain the connection string or a key
        print(f"maintenance recovery could not be completed: {type(exc).__name__}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
