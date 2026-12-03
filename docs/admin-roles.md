# Staff roles, owner and audit log (v1.2.0)

This covers who can do what in the Admin Control Centre, how the v1.1.0 roles move to the v1.2.0 roles,
the owner (Super Admin), the recent sign-in rule and the audit log. Code: `backend/admin_ops.py`
(roles and permissions), `backend/staff_roles.py` (migration), `backend/audit_chain.py` (audit chain),
`backend/owner_recovery.py` (recovery tool).

## Roles

| Role | Can |
|---|---|
| Super Admin | everything, including changing staff roles. Exactly one: the owner account. |
| Platform Admin | everything except changing staff roles and changing coin balances |
| Wallet Admin | overview, lobbies, player lookup, wallets and settlements (pages come in a later phase) |
| Moderator | overview, lobbies, spectating, admin voice, match inspection, player moderation and notes. Never private cards. |
| Support | overview, lobbies, player lookup, player contact details and sessions (later phase), wallet view |
| Read-only | overview, lobbies, settlements view, system health |

Pausing and resuming matches (`admin:matches:pause`: one match, Pause all, Resume all, maintenance in pause
mode) is for Super Admin and Platform Admin only (`docs/admin-maintenance.md`, "Pausing matches").

The full permission list per role is `STAFF_ROLE_PERMISSIONS` in `backend/admin_ops.py`. Permissions for
later phases are listed there already, but no endpoint uses them until that phase is approved and released.
The browser hides what a role cannot use; the server checks every request again.

Economy settings (fees, payouts, XP, levels) stay read-only for every role.

## Legacy mode and the migration

Until the owner is confirmed, the platform keeps the v1.1.0 roles (admin, moderator, support) with their
v1.1.0 permissions. Admin > System health shows "Legacy (v1.1.0) roles" and the reason.

To migrate, set `SUPER_ADMIN_USER_ID` in `backend.env` to the Clerk user ID (`user_…`) of the account that
will own the platform, and restart the backend. At startup the server checks that the account:

- exists in this environment, has a username and is not banned or suspended;
- **is already an administrator** (so a mistyped ID cannot promote a player);
- exists in Clerk, is not banned or locked there, and has a verified email address.

If any check fails nothing is written and the platform stays in legacy mode. If Clerk cannot be reached,
the check is retried (30 seconds, then doubling up to 10 minutes) and nothing changes meanwhile.

An interrupted migration is safe: the completion marker is written last, so until then the server keeps
the v1.1.0 permissions, which the partly written staff roles do not change, and the next start finishes it.

When the checks pass, once and under the role lock: admin becomes Platform Admin, moderator and support keep
their role, the owner becomes Super Admin, and a state document (`admin_state`, `<env>:staff_roles`) records
that the migration is done. Every change is written to the audit log. Running it again changes nothing.

After the migration:

- `ADMIN_EMAIL` no longer creates administrators. New staff are appointed by the Super Admin on the
  Administrators page.
- Super Admin can never be given through the API. It follows the owner only. Any other account found with
  Super Admin is reduced to Platform Admin at the next startup.
- The stored owner stays Super Admin if `SUPER_ADMIN_USER_ID` is later emptied or set to an account that
  fails the checks (System health shows a warning), so the platform is never left without one.

### Changing the owner

Set `SUPER_ADMIN_USER_ID` to another account that is already a Platform Admin and restart the backend (as a
normal deploy, in a quiet window). The new owner becomes Super Admin first, then the previous owner becomes
Platform Admin. The audit log shows `super_admin_transferred`.

### Owner recovery

1. **The owner cannot sign in, but the Clerk account still exists:** recover it in Clerk (password reset,
   or support in the Clerk dashboard). The user ID does not change, so nothing else is needed.
2. **The Clerk account is lost and another Platform Admin exists:** change the owner as above.
3. **No other administrator exists:** on the server, run the recovery tool against an account that has
   signed in, has a verified email and is not banned:

   ```bash
   cd /opt/dehla-pakad/current/backend
   sudo -u dehla ../venv/bin/python owner_recovery.py /opt/dehla-pakad/shared/backend.env user_XXXX           # dry run
   sudo -u dehla ../venv/bin/python owner_recovery.py /opt/dehla-pakad/shared/backend.env user_XXXX --apply   # asks for the username
   ```

   It only makes that account a Platform Admin (audited as `owner_recovery_admin_granted`); it never
   grants Super Admin. Then set `SUPER_ADMIN_USER_ID` to the same ID and restart: the startup check moves
   ownership. Running it needs the server's environment file, so only a server administrator can use it.

## Recent sign-in

Changing a staff role needs a sign-in confirmed in the last 10 minutes. Later phases use the same rule for
card visibility, admin voice, personal information, match cancellation, wallet changes and account recovery.

The server reads the Clerk session token's `fva` claim (minutes since the first and second factor were
last verified). When it is too old the server answers HTTP 403 with Clerk's reverification hint, the
browser shows Clerk's own "confirm it's you" dialog (`useReverification`), and the request is sent again
with a fresh token. Cancelling changes nothing. Every refusal is audited as `recent_auth_required`.

Rules, matching Clerk's `second_factor` level: an account with a second factor (MFA) on the session must
have confirmed that factor in the last 10 minutes; an account without one (`-1`) must have confirmed its
password (first factor) in the last 10 minutes. MFA itself is not required. The claim is taken only from
the session token after its signature is verified. A missing claim, a value that is not two whole numbers,
a first factor of `-1` (never) or any other negative value is refused.

If the token has no `fva` claim the server refuses (fails closed). **Before release, confirm the production
Clerk instance's session tokens include `fva`** (session token version 2). Without it, nobody can change
roles until it is enabled.

## Privileged sessions

Every 30 seconds the server checks each open admin spectator view, admin voice session and private-card
grant against the database, and ends any whose account lost the permission or was banned or suspended
(`privileged_session_revoked`). A role change made through the API ends them immediately; losing only
`admin:cards:view` or only `admin:voice` ends only that grant.

## Match supervision (v1.2.0 Phase 2)

Administrators open a live match from Admin > Live matches: **Spectate** (the table) or **Inspect** (a
read-only page: teams, players, cards left, connection, current turn and timer, scores, round, spectators,
voice participants and recent public events). Neither has any control over cards, scores, turns or the
result. An administrator who plays in a match cannot open either for that match, through the browser or
directly through the API or the WebSocket (`404`).

Administrator places: up to `ADMIN_SPECTATOR_LIMIT` administrators (default 5) per match, separate from the
ordinary spectator limit. They are admitted even in a private room with spectators switched off, and they
never use or block an ordinary spectator place.

Administrative spectating is **silent** (owner decision, 2026-12-03; it replaces the earlier presence
indicator). Players and spectators are not told when an administrator starts or stops watching, shows or
hides private cards, or leaves: no indicator, no notification, and administrators are never in the
spectator count. Every one of these steps is still in the audit log, and administrators watching are shown
on the inspection page. The one exception is voice: an administrator who joins voice chat is labelled
"Administrator" for everyone in it.

### Private cards

Only Super Admin and Platform Admin hold `admin:cards:view` (legacy admins never do). Cards are hidden by
default; **Show private cards** needs a recent sign-in (Clerk re-verification) every time it is granted.

- The grant is bound to the administrator, the match and the session id of that one admin view (issued by
  the server on `admin_spectator_join`, on that WebSocket). Another tab, another match or a reconnection
  does not have it; nothing is restored automatically.
- It ends on Hide, leaving, disconnecting, opening another match, a new connection, the host revoking
  spectator access, losing the permission, a ban or suspension, and the match ending.
- The hands are pushed only to that WebSocket (`admin_private_cards`) after every change of the match: each
  card played (by a player, a bot or the turn timer), each dealing stage, each trick and each round, with the
  match's `seq`. No polling. They are sent before any other watcher's update and each connection is served
  on its own, so a slow connection elsewhere never delays them; the browser keeps only the newest (`seq`).
  Only the cards already dealt to a seat are sent: never the undealt deck or the deal order. In Bidding the
  message also gives the seats playing in Hath Band.
- They are never in player payloads, ordinary spectator payloads, the inspection data, browser storage,
  application logs or the audit log. The browser keeps them in memory only and drops them at once on Hide,
  on `admin_private_cards_cleared`, on a disconnection and when the view closes.
- The audit record `private_cards_view_started` is written before anything is shown; if it cannot be
  written, access is refused (`503`). `private_cards_view_ended` records the end and its reason. Opening the
  inspection page writes `match_inspected` (at most once per ten minutes per administrator and match).

### Administrator voice

`admin:voice` (Super Admin, Platform Admin, Moderator; legacy admin and moderator keep it as in v1.1.0).
Joining needs a recent sign-in and is granted for that one admin view (`admin_voice_access_granted` /
`admin_voice_access_ended`). The administrator joins muted, without the microphone being captured, and has
separate microphone, sound and leave controls; everyone in voice sees "Administrator" next to the name.
While private cards are shown the microphone is off and cannot be turned on; hiding the cards does not turn
it back on. See docs/voice-chat.md for capacity and for what is and is not enforced by the server.

## Audit log

Admin > Audit logs (Super Admin and Platform Admin) lists records newest first, with filters.

New records are chained: `seq` (1, 2, 3 … per environment), `prev_hash` and `hash` (SHA-256 of the record).
A unique index on `(env, seq)` stops two writers taking the same place. Each record made during an API
request also has `request_id`, which the response returns as the `X-Request-ID` header.

Every staff role change is recorded before it is made (`role_change_requested`, then `role_changed`). If the
first record cannot be written, the change is not made. The startup migration works the same way.

"Verify chain" checks the newest 20,000 chained records (the result shows how many exist in total) and reports changed records, missing records and
broken links. Records without `seq` (written before v1.2.0, or by v1.1.0 after a rollback) are counted as
unchained, not as errors. If the chain cannot be read, the record is still stored, marked `chain_error`.

Limits:

- Anyone who can write to the database could rebuild the whole chain. It detects accidental or partial
  changes and missing records, not a determined database administrator.
- Removing the newest records leaves a shorter chain that is still valid, so that is not detected.
- Only the newest 20,000 records are checked, and the link from the oldest checked record to the one before
  it is not checked. At most 50 problems are listed.

## Rollback to v1.1.0

**A rollback to v1.1.0 brings back its weaker permission model for as long as v1.1.0 runs:** every Super
Admin and Platform Admin is a full v1.1.0 admin (any admin can change roles, `ADMIN_EMAIL` creates admins
again, role changes need no recent sign-in), audit records are not chained, and the privileged-session
check does not run. Wallet Admin and Read-only accounts lose all access.

- **Roles.** Every staff role is stored with a v1.1.0 role (`role`) as well: Super Admin and Platform Admin
  as admin, moderator and support unchanged, Wallet Admin and Read-only as member (they have no access under
  v1.1.0). v1.1.0 ignores `staff_role`.
- **Changes made while v1.1.0 runs.** v1.1.0 changes only `role`. When v1.2.0 starts again, any account whose
  `role` no longer matches its staff role takes the role from `role` (admin → Platform Admin), audited as
  `staff_role_reconciled`. Super Admin stays with the owner; if v1.1.0 demoted the owner, the owner gets
  admin back. A new administrator created by v1.1.0's `ADMIN_EMAIL` becomes a Platform Admin.
- **Revocations made while v1.1.0 runs.** v1.1.0 stores Wallet Admin and Read-only as member, so a
  revocation there can leave the stored role unchanged. v1.2.0 therefore also reads v1.1.0's own audit
  records: if v1.1.0 changed an account's role after its staff role was last set, the v1.1.0 role wins
  (a Wallet Admin left at member stays a player). This depends on v1.1.0 having written that audit record.
- **Audit log.** v1.1.0 writes records without `seq`; they show as unchained. The chain continues from the
  highest `seq`. The extra index `env_seq_unique` only covers records with `seq`, so v1.1.0's inserts work.
- **New collection** `admin_state` is ignored by v1.1.0.
