# v1.2.0 deployment plan

> **Status (2026-12-04): executed. Historical.**
> - v1.2.0 went live on 2026-12-03 in `/opt/dehla-pakad/releases/20261203-133905-v1.2.0`.
> - It was superseded by v1.2.1 on 2026-12-04; v1.2.0 is now the rollback target.
> - State reported by the owner after the v1.2.0 deployment:
>   - Super Admin migration completed;
>   - `BIDDING_ENABLED`, `ADMIN_CANCEL_ENABLED` and `MATCH_PAUSE_ENABLED` are true;
>   - voice 10/2;
>   - all four guards installed, including `admin-void-guard.conf`, so rollback to v1.1.0 is no longer possible;
>   - Atlas runs MongoDB 8.0.39.
>
> The "stays off" settings and the v1.1.0 statements below describe the plan as written, not the current state.

Prepared 2026-12-03. The owner runs every production step personally;
merging, tagging and deploying each need the owner's explicit approval first. Background: the readiness
report (`docs/release-readiness-v1.2.0.md`), the release checklist (`docs/release-checklist-v1.2.0.md`) and
the deploy kit (`deploy/README.md`).

## What this deploy turns on and what stays off

| Setting in `/opt/dehla-pakad/shared/backend.env` | Value | Why |
|---|---|---|
| `VOICE_MAX_PARTICIPANTS` | `10` | Approved 10/2. The mobile validation is partial and was accepted by the owner (checklist section 6A). |
| `VOICE_ADMIN_PLACES` | `2` | Same |
| `ADMIN_CANCEL_ENABLED` | **unset** | Financial: the coin-refund check on the release candidate is open, and the guards are not verified |
| `MATCH_PAUSE_ENABLED` | **unset** | The guards and the pause refusal checks are not verified |
| `SUPER_ADMIN_USER_ID` | **empty** | Legacy (v1.1.0) roles. No data is migrated, and rollback stays code-only. Consequences: readiness report section 3B |
| `ADMIN_SPECTATOR_LIMIT` | leave unset (default 5) | Unchanged decision |
| `BIDDING_ENABLED` and every other existing key | **unchanged** | Nothing financial is switched on or changed by this deploy |

Operating rules until their checks pass:
- No Admin > Maintenance and no `maintenance_recovery.py` in production. While the roles are in legacy
  mode, the server also refuses maintenance, cancellation, pause and private cards for every account.
- `admin-void-guard.conf` is installed only together with `ADMIN_CANCEL_ENABLED`. It makes systemd refuse
  v1.1.0, so installing it ends rollback to v1.1.0.

## Stage A: source control (local; only after the owner's approval)

`REL` is the tip of `release/v1.2.0` (the documentation commit). `development` and `main` are both at
`ea29e12` (v1.1.0), an ancestor of `REL`, so both move by fast-forward only. There is no merge commit and
no force push. Fast-forwarding `development` to the pull request's head marks the pull request as merged.

```bash
git fetch origin --tags
REL=$(git rev-parse origin/release/v1.2.0)
git merge-base --is-ancestor origin/development "$REL" && echo "development fast-forwards"
git merge-base --is-ancestor origin/main "$REL" && echo "main fast-forwards"
git push origin "$REL:refs/heads/development"
git push origin "$REL:refs/heads/main"
git tag -a v1.2.0 "$REL" -m "v1.2.0: administration, maintenance, supervision and pause (Phases 0-2B)"
git push origin refs/tags/v1.2.0
git ls-remote origin refs/heads/development refs/heads/main 'refs/tags/v1.2.0^{}'   # all three = REL
```

If a push is refused, for example by branch protection, stop and report it. Do not force-push.

## Stage B: preflight (read-only, before the maintenance window)

1. **Clerk `fva` claim** (readiness report, section 3B). Sign in on https://dehlapakad.tech as an
   administrator. In the browser's developer console, run:

   ```js
   JSON.parse(atob((await window.Clerk.session.getToken()).split('.')[1].replace(/-/g, '+').replace(/_/g, '/'))).fva
   ```

   This prints only the claim. `[n, m]`, for example `[0, -1]`, means it is present. `undefined` means it
   is missing: then role changes and administrator voice are refused after the deploy until Clerk session
   token version 2 is enabled (the owner's decision: deploy anyway or postpone). Do not copy or share the
   token itself. If the console reports that `window.Clerk` is undefined, the command could not run. That
   does not mean the claim is missing: check the session token version in the Clerk dashboard (production
   instance) instead.
2. **On the VPS: current state.** Note the folder printed by `readlink`. It is the rollback target,
   `<V110_FOLDER>`.

   ```bash
   readlink -f /opt/dehla-pakad/current
   sudo -u dehla /opt/dehla-pakad/repo/deploy/scripts/rollback.sh --list
   systemctl cat dehla-pakad | grep -E "ExecStartPre|AssertPathExists"     # existing settlement / Bidding guards
   sudo -u dehla git -C /opt/dehla-pakad/repo status --short                # must be empty
   df -h /opt
   sudo grep -nE '^(VOICE_MAX_PARTICIPANTS|VOICE_ADMIN_PLACES|ADMIN_CANCEL_ENABLED|MATCH_PAUSE_ENABLED|SUPER_ADMIN_USER_ID|ADMIN_SPECTATOR_LIMIT|BIDDING_ENABLED)=' /opt/dehla-pakad/shared/backend.env
   ```

   The last command prints only those non-secret keys.

## Stage C: backup (in the maintenance window)

3. **Atlas:** Backup, then "Take Snapshot Now" on the production cluster. Wait until it shows as completed,
   then note its time.
4. **VPS dump** (verified; `deploy.sh` takes another one before switching, so do not use `--skip-backup`):

   ```bash
   sudo -u dehla /opt/dehla-pakad/repo/deploy/scripts/backup.sh predeploy
   ls -lt /opt/dehla-pakad/shared/backups | head -3
   ```

5. **Environment file:** keep a private copy, then edit it to match the table above.

   ```bash
   sudo cp -p /opt/dehla-pakad/shared/backend.env /opt/dehla-pakad/shared/backend.env.pre-v1.2.0
   sudoedit /opt/dehla-pakad/shared/backend.env
   sudo grep -nE '^(VOICE_MAX_PARTICIPANTS|VOICE_ADMIN_PLACES|ADMIN_CANCEL_ENABLED|MATCH_PAUSE_ENABLED|SUPER_ADMIN_USER_ID)=' /opt/dehla-pakad/shared/backend.env
   ```

   Expected: `VOICE_MAX_PARTICIPANTS=10` and `VOICE_ADMIN_PLACES=2`. `SUPER_ADMIN_USER_ID=` is empty or
   absent. Neither `ADMIN_CANCEL_ENABLED` nor `MATCH_PAUSE_ENABLED` is present. The running v1.1.0 backend
   ignores the change until it restarts.

## Stage D: checkout and the start guard

6. Put the server's checkout on the tag:

   ```bash
   sudo -u dehla git -C /opt/dehla-pakad/repo fetch --tags origin
   sudo -u dehla git -C /opt/dehla-pakad/repo checkout --detach v1.2.0
   sudo -u dehla git -C /opt/dehla-pakad/repo rev-parse HEAD      # = REL from stage A
   ```

7. **Install the systemd start guard** (`release-guard.conf`; checklist section 3). It runs
   `release_compat.py` before every start.
   - It allows a release that has all three guard files (v1.2.0) without reading the database.
   - It allows v1.1.0 only while no maintenance, pause or administrative cancellation exists, which is
     true now. Rollback to v1.1.0 therefore stays possible.

   It is installed before the deploy, so the deploy's own restart proves that a normal start works with
   the guard.

   ```bash
   sudo install -d -o root -g root -m 0755 /opt/dehla-pakad/shared/guards
   sudo install -o root -g root -m 0644 /opt/dehla-pakad/repo/deploy/scripts/release_compat.py /opt/dehla-pakad/shared/guards/release_compat.py
   # by hand first, exactly as systemd will run it; both must print "exit 0"
   sudo -u dehla /opt/dehla-pakad/current/venv/bin/python /opt/dehla-pakad/shared/guards/release_compat.py /opt/dehla-pakad/shared/backend.env /opt/dehla-pakad/current; echo "exit $?"
   sudo -u dehla /opt/dehla-pakad/current/venv/bin/python /opt/dehla-pakad/shared/guards/release_compat.py /opt/dehla-pakad/shared/backend.env /opt/dehla-pakad/repo; echo "exit $?"
   sudo install -D -m 0644 /opt/dehla-pakad/repo/deploy/systemd/release-guard.conf /etc/systemd/system/dehla-pakad.service.d/release-guard.conf
   sudo systemctl daemon-reload
   systemctl cat dehla-pakad | grep -E "ExecStartPre|AssertPathExists"      # the new ExecStartPre line plus the existing guards
   ```

   If either manual run does not exit 0, stop. Remove nothing else, and report the printed reason. To
   undo: `sudo rm /etc/systemd/system/dehla-pakad.service.d/release-guard.conf && sudo systemctl daemon-reload`.
   Do **not** install `admin-void-guard.conf` now.

## Stage E: deploy

8. Run the deploy:

   ```bash
   sudo -u dehla /opt/dehla-pakad/repo/deploy/scripts/deploy.sh v1.2.0
   ```

   - It refuses while matches, lobbies or queued players exist. Wait and retry; never use `--allow-active`
     or `--skip-backup`.
   - It runs its checks, builds, takes a verified backup, asks for confirmation, drains, checks again,
     switches, restarts and health-checks.
   - On failure it switches back to `<V110_FOLDER>` by itself (`release_compat.py` allows that).
   - Expected: no guard warning, since the copy is installed and equal.

## Stage F: verification after the deploy

9. Service and logs:

   ```bash
   systemctl status dehla-pakad --no-pager
   readlink -f /opt/dehla-pakad/current                                     # the new v1.2.0 folder
   cat "$(readlink -f /opt/dehla-pakad/current)/DEPLOYED"
   cmp /opt/dehla-pakad/current/deploy/scripts/release_compat.py /opt/dehla-pakad/shared/guards/release_compat.py && echo "guard copy equal"
   curl -fsS https://dehlapakad.tech/api/                                   # {"message":"Dehla Pakad API"}
   journalctl -u dehla-pakad -n 300 --no-pager | grep -iE "error|traceback|staff roles|maintenance state|heartbeat"
   ```

   Expected log line: `staff roles: Staff roles are in legacy mode: SUPER_ADMIN_USER_ID is not
   configured (legacy mode)`. There should be no tracebacks.
10. **Admin > System health:**
    - every index healthy, including `cancelled_matches`, `match_pause_requests` and
      `admin_audit_logs.env_seq_unique`;
    - the database is healthy;
    - Staff roles shows the expected legacy-mode warning.
11. **Smoke test** (browser, a quiet moment):
    - sign in and see the green "Online" status;
    - Dehla Pakad: a private room with bots, play one complete round;
    - spectate it from a second account;
    - voice: join, hear each other, leave (two devices);
    - Admin:
      - Live matches lists the match, and Inspect opens read-only;
      - Admin > Maintenance offers no controls (legacy mode);
      - the Administrators page loads;
    - if `fva` was present: an administrator voice join asks for re-verification and then joins muted.
    - Bidding: only if it is enabled in production today, open a private table with bots.
12. **Voice monitoring** (first days; post-release, no extended test campaign):

    ```bash
    journalctl -u dehla-pakad --since "24 hours ago" --no-pager | grep -c rate_limit_exceeded
    ```

    Any non-zero count points to the known signalling defect (readiness report section 3A). Also watch
    for player reports of "I can hear everyone except one person", and note TURN use in
    `/var/log/turnserver/turn.log`.

## Rollback (if the deploy must be undone)

Code-only; the database is not changed back. While every control is off, v1.2.0 leaves nothing that
v1.1.0 cannot read (readiness report section 3C), and `release_compat.py` confirms this before switching.

```bash
sudo -u dehla /opt/dehla-pakad/repo/deploy/scripts/rollback.sh --list
sudo -u dehla /opt/dehla-pakad/repo/deploy/scripts/rollback.sh <V110_FOLDER>
```

- Only with no active match. Never use `--allow-active`.
- Run `rollback.sh` from the v1.2.0 checkout, as above. It runs the compatibility check twice.
- Restore the backend environment file only if the rollback must also restore v1.1.0 settings:
  `sudo cp -p /opt/dehla-pakad/shared/backend.env.pre-v1.2.0 /opt/dehla-pakad/shared/backend.env`, before
  the rollback. v1.1.0 ignores the new keys, and its voice cap stays 6 in code.
- Restore the Atlas snapshot only for confirmed data damage (`deploy/README.md`, Database recovery).

## Later, each on its own with separate approval (not part of this deploy)

1. Voice signalling fix (readiness report section 3A) as its own branch, review and release.
2. Guard refusal verification (checklist section 3), in a quiet window:
   - activate maintenance from the server console;
   - run `release_compat.py` against `<V110_FOLDER>` and expect exit 6, naming maintenance;
   - against `current`, expect 0;
   - reopen at once.

   ```bash
   cd /opt/dehla-pakad/current/backend
   sudo -u dehla ../venv/bin/python maintenance_recovery.py /opt/dehla-pakad/shared/backend.env activate --reason "Guard verification" --apply
   sudo -u dehla ../venv/bin/python /opt/dehla-pakad/shared/guards/release_compat.py /opt/dehla-pakad/shared/backend.env <V110_FOLDER>; echo "exit $?"   # 6
   sudo -u dehla ../venv/bin/python /opt/dehla-pakad/shared/guards/release_compat.py /opt/dehla-pakad/shared/backend.env /opt/dehla-pakad/current; echo "exit $?"   # 0
   sudo -u dehla ../venv/bin/python maintenance_recovery.py /opt/dehla-pakad/shared/backend.env reopen --apply
   ```

3. Persistent maintenance in production: only after step 2.
4. `ADMIN_CANCEL_ENABLED=true`, after:
   - the coin-refund check on the release candidate in both games;
   - installing `admin-void-guard.conf` (this ends rollback to v1.1.0).
5. `MATCH_PAUSE_ENABLED=true`: after the pause refusal check (checklist section 5B) and the runbook note
   that paused matches block deploys.
6. `SUPER_ADMIN_USER_ID`, after:
   - `fva`;
   - real-Clerk re-verification for a role change, with and without a second factor;
   - privileged sessions ended on role changes.

   The migration then runs once at the next restart and keeps the legacy `role` field in step.
7. Deferred voice checks in real use: battery, long sessions, Bidding at 10, reconnect, iPhone, mobile
   data/TURN, administrator voice on a phone.
