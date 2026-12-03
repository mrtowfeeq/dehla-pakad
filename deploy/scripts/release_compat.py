"""Can this release run against the database as it is now? Read-only. Used three ways:

* rollback.sh, before anything is drained or switched;
* deploy.sh, before its automatic switch back to the previous release;
* systemd, before every start of the backend (ExecStartPre in deploy/systemd/release-guard.conf, run from a
  fixed copy in /opt/dehla-pakad/shared/guards/), so an older release started any other way (an older
  deploy.sh or rollback.sh, a hand-made symlink, a reboot) is refused too.

    <python> release_compat.py <backend.env> <release folder>

A release says what it can handle with files in backend/release_guards/:

    persistent_maintenance.txt  it keeps administrative maintenance (v1.2.0 and later). An older release
                                ignores it and would silently reopen matchmaking, so it is refused while
                                maintenance is active or scheduled.
    admin_void_settlement.txt   it settles administrative cancellations ("admin_void") and shows their
                                history. An older release is refused once any such cancellation exists.
    paused_matches.txt          it keeps paused matches paused (v1.2.0 Phase 2B). An older release would give
                                a paused turn a fresh clock and silently resume it, so it is refused while any
                                match in progress is paused or maintenance is set to pause running matches.

A release that has every file is always allowed, without reading the database: this check can never stop
a current release from starting, not even while the database is unreachable.

Exit codes: 0 allowed; 6 refused (the reasons are printed); 2 the database could not be read (refused, for
an older release only). Prints only states and counts, never connection details.
"""
import sys
from pathlib import Path

GUARDS = {
    "maintenance": "persistent_maintenance.txt",
    "admin_void": "admin_void_settlement.txt",
    "pause": "paused_matches.txt",
}


def missing_guards(release):
    folder = Path(release) / "backend" / "release_guards"
    return {name for name, file in GUARDS.items() if not (folder / file).is_file()}


def maintenance_state(doc, now):
    """operational, scheduled or active (the same rule as backend/maintenance.py)."""
    state = (doc or {}).get("state") or "operational"
    if state not in ("operational", "scheduled", "active"):
        return "active"
    return state


def problems_for(db, env, missing):
    """Why this release may not run now (empty: it may). ``db``: a pymongo database."""
    problems = []
    if "maintenance" in missing:
        doc = db.admin_state.find_one({"_id": f"{env}:maintenance"}, {"_id": 0, "state": 1})
        state = maintenance_state(doc, None)
        if state != "operational":
            problems.append(
                f"administrative maintenance is {state}: this release does not know about it and would reopen "
                "matchmaking. Reopen maintenance first (Admin > Maintenance, or backend/maintenance_recovery.py), "
                "or roll back to a release that has release_guards/persistent_maintenance.txt.")
    if "pause" in missing:
        doc = db.admin_state.find_one({"_id": f"{env}:maintenance"}, {"_id": 0, "state": 1, "mode": 1}) or {}
        if maintenance_state(doc, None) != "operational" and doc.get("mode", "drain") != "drain":
            problems.append(
                "maintenance is set to pause running matches: this release does not know about paused matches. "
                "Use Resume all matches (or reopen maintenance) first, or roll back only to a release that has "
                "release_guards/paused_matches.txt.")
        if db.games.count_documents({"env": env, "status": "active", "pause": {"$ne": None}}, limit=1):
            problems.append(
                "paused matches exist: this release would silently resume them with a fresh clock. Resume or "
                "cancel them first (Admin > Live matches), or roll back only to a release that has "
                "release_guards/paused_matches.txt.")
    if "admin_void" in missing:
        if db.games.count_documents({"env": env, "cancel_kind": "admin"}, limit=1):
            problems.append(
                "administrative cancellations exist: this release cannot show or settle them. Roll back only to a "
                "release that has release_guards/admin_void_settlement.txt.")
    return problems


def check(cfg, missing):
    from pymongo import MongoClient

    url, db_name = cfg.get("MONGO_URL"), cfg.get("DB_NAME")
    if not url or not db_name:
        raise LookupError("MONGO_URL / DB_NAME missing")
    env = "live" if str(cfg.get("CLERK_PUBLISHABLE_KEY", "")).startswith("pk_live_") else "preview"
    client = MongoClient(url, appname="dehla-pakad-release-compat", serverSelectionTimeoutMS=10000,
                         connectTimeoutMS=10000, socketTimeoutMS=15000)
    try:
        return problems_for(client[db_name], env, missing)
    finally:
        client.close()


def main(args):
    if len(args) != 2:
        print("usage: release_compat.py <backend.env> <release folder>", file=sys.stderr)
        return 2
    env_file, release = args
    missing = missing_guards(release)
    if not missing:
        print("release compatibility: allowed (the release keeps maintenance, administrative cancellations and paused matches)")
        return 0
    try:
        from dotenv import dotenv_values

        problems = check(dotenv_values(env_file, interpolate=False), missing)
    except Exception as exc:  # never print the text: it can contain the connection string
        print(f"release compatibility: could not read the database ({type(exc).__name__}); refused", file=sys.stderr)
        return 2
    if problems:
        for problem in problems:
            print(f"release compatibility: refused: {problem}", file=sys.stderr)
        return 6
    print("release compatibility: allowed (an older release, but nothing it would mishandle exists now)")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
