# v1.2.0 release readiness report

Prepared 2026-12-03, after the feature freeze; updated the same day after the mobile voice test. Scope:
Phases 0, 1, 2 and 2B, committed on `release/v1.2.0` (on top of `v1.1.0`), with a pull request into
`development`. At the time of writing, nothing had been merged, tagged, deployed or changed on production.
**Status (2026-12-04):**
- v1.2.0 was deployed on 2026-12-03 and superseded by v1.2.1 on 2026-12-04 (see `deployment-plan-v1.2.0.md`).
- Known issues from this report remain open, including the voice signalling rate limit (section 3A) and the
  deferred manual checks (section 5).

Detailed evidence:
`docs/release-checklist-v1.2.0.md`. Deployment steps and commands: `docs/deployment-plan-v1.2.0.md`.

## 1. Verdict

**Ready for a controlled release, subject to the owner's approval to merge, tag and deploy.** Every
automated check passed. One known defect is open: the voice signalling rate limit (section 3A). It is
recorded for a separate post-release fix and does not block the deploy. The owner accepted the partial mobile voice
validation on 2026-12-03 (section 3, item 1). v1.2.0 is deployed with every new administrative and
financial control switched off and the staff roles in legacy (v1.1.0) mode (section 3B). Each control is
then enabled later, on its own, behind its own checks (section 4).

## 2. What v1.2.0 contains

| Phase | Content | Production switch |
|---|---|---|
| 0 | Staff roles (Super Admin, Platform Admin, Moderator, Support, …), recent sign-in (Clerk `fva`) for sensitive actions, hash-chained audit log with verification, owner recovery tool | `SUPER_ADMIN_USER_ID` (empty = v1.1.0 roles) |
| 1 | Persistent maintenance (scheduled/active, drain), administrative match cancellation with refunds (`admin_void`), Live matches and Cancellations pages, server-console recovery, release-compatibility guards, safer release pruning | Maintenance: always available (no flag); cancellation: `ADMIN_CANCEL_ENABLED` |
| 2 | Read-only match inspection, administrator private-card view (re-verification), silent administrative spectating, administrator voice, voice capacity division | `VOICE_MAX_PARTICIPANTS`, `VOICE_ADMIN_PLACES`, `ADMIN_SPECTATOR_LIMIT` |
| 2B | Persistent pause/resume (individual and maintenance pause mode), 3-second resume countdown, restart recovery (server heartbeat), restart reconnection hold, faster WebSocket reconnect | Pause: `MATCH_PAUSE_ENABLED`; restart recovery: always on |

Size: 55 files changed (+4,105/−338 lines) and 61 new files (code, tests, deploy guards and docs, these
release documents included). No `.env` file is in the change set.

Game rules are unchanged. The only engine additions are `admin_void` (an administrator ends a match: no
winner, no forfeit) and a read-only `admin_hands`.

## 3. Release blockers (must be cleared before the production deploy)

Cleared on 2026-12-03: the release-candidate real-MongoDB campaign (34 passed, 1 opt-in test skipped) and
the 20-run check of the intermittent race test (20 of 20 passed). See section 7.

**Unresolved: the cause of the single earlier race-test failure is still unknown.** It happened once during
Phase 1, its traceback was not kept, and it has not been reproduced since (6 combined, 8 single, 20 RC
runs). It is therefore not known whether a safety assertion (no entry charged after maintenance was stored)
or only the "race was exercised" check failed. The latter is the working hypothesis, not a finding. The
owner accepts this residual risk by approving the release; a repeat must be kept in full and treated as a
blocker until the failing assertion is known (checklist section 1).

1. **Ten-participant voice test on mobile devices: partially validated; the owner accepted the partial
   result for a controlled release on 2026-12-03.**
   - Approved by the owner on 2026-12-03: `VOICE_MAX_PARTICIPANTS=10`, `VOICE_ADMIN_PLACES=2` in both
     games, i.e. 8 regular places plus 2 reserved administrator places. Dehla Pakad 4 players + 4
     spectators + 2 administrators; Bidding 6 players + 2 spectators + 2 administrators. There is no
     interim fallback to the v1.1.0 values (6/0).
   - Unused administrator places stay reserved: players and spectators never use them. All existing voice
     access restrictions are unchanged (permission, recent sign-in, per-view grant, at most two
     administrators, seated players always keep their places, nobody is removed to make room).
   - The code default and hard limit are now 10 (v1.1.0: 6). Because 10/2 is also the code default,
     deploying v1.2.0 activates it. Set both values explicitly in `backend.env` anyway.
   - **Performed** (isolated local harness, real frontend, unchanged WebRTC code, one real Android phone
     on Wi-Fi plus nine automated browser participants; results in checklist section 6A):
     - a baseline with 4 in voice for 10 minutes;
     - a full Dehla Pakad channel with all 10 (4 players, 4 spectators, 2 administrators) for
       **6.4 minutes**. The run was planned for 30 minutes and was stopped early at the owner's request.
     - All 10 connected, packet loss 0.0 % for every listener, real audio everywhere, no voice
       disconnections, no thermal throttling on the phone.
   - **Unverified (not passed), moved to post-release monitoring:**
     - battery drain (the phone was charging);
     - long-session heat (the temperature was still rising slowly at 6.4 minutes);
     - Bidding at 10;
     - disconnect/reconnect;
     - iPhone/Safari;
     - mobile data and TURN relay;
     - an administrator's voice checked by hand on a real phone.
2. **Source control: done.** v1.2.0 is committed on `release/v1.2.0`, pushed, and the pull request into
   `development` is open for the owner's review. Merging, tagging and deploying each need the owner's
   explicit approval.

Not blockers, but must be part of the deploy itself (standard procedure, `deploy/README.md`):

- Confirm an Atlas cluster snapshot exists. `deploy.sh` also takes and verifies a `mongodump` before
  switching.
- Deploy in a quiet window. `deploy.sh` refuses while any match, public lobby or starting room exists, and
  drains the backend.
- Keep `ADMIN_CANCEL_ENABLED` and `MATCH_PAUSE_ENABLED` **unset**. Keep `SUPER_ADMIN_USER_ID` **empty**
  (v1.1.0 roles) until its checks are done. The consequences were confirmed in the code (section 3B).
- **Do not use Admin > Maintenance in production** until the guards (section 4) are installed and verified.
  It has no feature flag. While the staff roles stay in legacy mode, no account has
  `admin:maintenance:manage`, so the server refuses it in any case. The server-console tool
  (`maintenance_recovery.py`) can still set it and must not be used either.
- Read-only preflight: confirm the production Clerk session tokens carry `fva` (section 3B). This matters
  even with `SUPER_ADMIN_USER_ID` empty.
- After the deploy: Admin > System health shows every index healthy, including `cancelled_matches`,
  `match_pause_requests` and the partial `admin_audit_logs.env_seq_unique`.
- Restart recovery needs a previous heartbeat. The deploy restart has none, but it runs with no match in
  progress, so nothing is affected. The new release writes its heartbeat within 2 s of starting, and every
  later restart is credited.

## 3A. Known defect: voice signalling rate limit (separate post-release fix)

Found in the mobile voice test on 2026-12-03. The production code is unchanged and the defect is not
fixed in v1.2.0.

- `backend/voice.py` accepts at most 100 signalling messages per user per 10 seconds (`RATE_LIMIT`,
  `RATE_WINDOW_SECONDS`).
- A participant who joins a full channel sends an offer or answer and its ICE candidates to each of the
  nine others. A desktop with many network adapters (VPN, WSL, Hyper-V, Docker) produced about 12–15
  candidates per peer. That exceeded the limit, and the server dropped candidates and once a
  `voice_answer`.
- The affected pair never connected: those two could not hear each other, while everyone else could. The
  app has no ICE restart or renegotiation, so it did not recover within 5 minutes. Leaving and rejoining
  voice is the user-side workaround.
- Phones and single-network clients stayed under the limit: 0 rejections in every phone run. The test
  harness avoided the problem by passing only Wi-Fi candidates to its automated participants. The app
  itself was not changed.
- v1.1.0 has the same limit with at most 6 participants (5 peers), so the defect is not new. It is more
  likely at 10, and possibly with TURN, which adds relay candidates.
- Monitoring: the backend logs each refusal as a `voice_signal` event with
  `"rejection_reason":"rate_limit_exceeded"`.
- Separate fix after the release (its own branch, review and approval). The options:
  - size the limit for a full channel, or exempt ICE candidates within a separate cap;
  - and/or add an ICE restart or renegotiation when a pair fails.

  Then retest 10 participants including a desktop with many adapters.

## 3B. `SUPER_ADMIN_USER_ID` and the Phase 0 staff-role migration (reconciled 2026-12-03)

Leaving `SUPER_ADMIN_USER_ID` empty is the intended v1.2.0 starting state. The consequences were confirmed
in `backend/staff_roles.py`, `backend/admin_ops.py` and the startup code in `backend/server.py`:

- **No data is changed.** `staff_roles.reconcile` returns "legacy mode" before writing anything when the
  ID is empty. No account gets a staff role, no `admin_state` migration marker is written, and the audit
  log gets no migration records. So there is nothing to undo on a rollback.
- **The v1.1.0 roles and permissions stay in force** (admin, moderator, support): `ROLE_PERMISSIONS`, plus
  the read-only Administrators page for admins. `ADMIN_EMAIL` keeps bootstrapping administrators as in
  v1.1.0. There is no Super Admin.
- **New controls are unavailable to every account, whatever their flags.** The legacy roles do not include
  these permissions:
  - `admin:maintenance:manage` (Admin > Maintenance);
  - `admin:matches:cancel`;
  - `admin:matches:pause`;
  - `admin:cards:view` (private cards);
  - `wallet:*` and `settlements:*`.

  The server refuses these requests with 403. This reinforces the rule that they stay off.
- **Still available in legacy mode:**
  - for admins and moderators: Live matches, read-only inspection, silent spectating and administrator
    voice (`admin:spectate`, `admin:voice`), as in v1.1.0 plus the Phase 2 read-only pages;
  - for admins: role changes, as in v1.1.0.
- **Admin > System health shows a warning**, "Staff roles are in legacy mode: SUPER_ADMIN_USER_ID is not
  configured". This is expected and not a fault.
- **One consequence even with the ID empty:** in v1.2.0, a role change (`PATCH /api/users/{id}/role`) and
  an administrator voice or private-card grant need a recent sign-in. That comes from Clerk's `fva` claim,
  and a missing claim is refused (fail closed). If the production Clerk instance does not issue `fva`,
  role changes that worked in v1.1.0, and administrator voice, are refused with "Confirm your identity to
  continue". Players are not affected.
  - The deployment plan therefore checks `fva` read-only before the deploy.
  - If it is missing, either deploy and accept that role changes and admin voice are unavailable until
    Clerk session token version 2 is enabled (a Clerk dashboard change, the owner's decision), or postpone.
- **Setting the ID later** runs the one-time migration at the next restart. It writes `staff_role` and
  keeps the legacy `role` field in step, so v1.1.0 still reads the correct role after a rollback. Accounts
  given Wallet Admin or Read-only have no staff access under v1.1.0. It stays gated on the checks in
  section 4: `fva`, real-Clerk re-verification, privileged sessions ended on role changes.

## 3C. Rollback compatibility with what v1.2.0 writes at startup (confirmed 2026-12-03)

v1.2.0 runs no migration of existing documents at startup while `SUPER_ADMIN_USER_ID` is empty. It writes
only the following:

| Startup write | Effect on a rollback to v1.1.0 |
|---|---|
| Retired role names rewritten (`users.role`) | Same code as v1.1.0; no change |
| Staff-role reconciliation | Nothing written while the ID is empty (section 3B) |
| New indexes: `cancelled_matches`, `match_pause_requests` (new collections); partial unique `admin_audit_logs.env_seq_unique` (only documents with `seq`); partial non-unique `games.env_cancel_kind_cancelled` | Left in place. v1.1.0 audit records have no `seq`, so the partial unique index never refuses them. Unused indexes cost nothing. |
| Server heartbeat document in `admin_state` | Ignored by v1.1.0 |
| Audit records with `seq`/chain fields | v1.1.0's audit page projects named fields only, so the extra fields are ignored |
| Active matches loaded with a restart hold (`clock_at`) | Ignored by v1.1.0. Deploys and rollbacks run with no active match in any case. |
| Room clean-up (starting → lobby, public lobbies deleted, stake holds recovered) | Same as v1.1.0 |

State that v1.1.0 cannot handle exists only after a control is used: persistent maintenance, a paused match
or pause mode, or an administrative cancellation. `release_compat.py` refuses a v1.1.0 target in exactly
those cases (`rollback.sh` twice, `deploy.sh` before its automatic switch back, and systemd once
`release-guard.conf` is installed). With every control off, a rollback to v1.1.0 is code-only and safe.
The standing rule still applies: no active match, never `--allow-active`.

Installing `admin-void-guard.conf` makes systemd refuse to start any release without
`release_guards/admin_void_settlement.txt`, which includes v1.1.0. From that point the earliest rollback
target is v1.2.0. The deployment plan therefore installs that drop-in only together with
`ADMIN_CANCEL_ENABLED`. `release-guard.conf` is installed right after the deploy, because it still allows
v1.1.0 while none of that state exists. This orders the guards more precisely than checklist section 3,
which installs both before any control. Each control still needs both installed and verified first.

## 4. Mandatory checks before enabling each control (separate approval each)

| Before enabling | Required first |
|---|---|
| Persistent maintenance in production, `ADMIN_CANCEL_ENABLED`, `MATCH_PAUSE_ENABLED` | Rollback guards installed and verified (checklist section 3): root-owned `release_compat.py` copy (`cmp` equal), `release-guard.conf` and `admin-void-guard.conf` drop-ins, refusal verified by hand, normal restart verified |
| `ADMIN_CANCEL_ENABLED=true` | The guards above, plus manual coin-refund verification on the release candidate (cancel a coin table in both games: every entry refunded once, no fee, "Refunded" only after verification) |
| `MATCH_PAUSE_ENABLED=true` | The guards above (including the `paused_matches.txt` refusal check) and the runbook note that paused matches block deployments |
| `SUPER_ADMIN_USER_ID` (staff roles migration) | Production Clerk session tokens carry `fva` (token version 2). Real-Clerk re-verification for a role change, with and without a second factor. Role changes end the target's privileged sessions (checklist section 2) |
| `VOICE_MAX_PARTICIPANTS=10`, `VOICE_ADMIN_PLACES=2` (active from the deploy, see section 3, item 1) | Partially validated and accepted by the owner (2026-12-03): Dehla Pakad at 10 for 6.4 minutes on one Android phone plus nine automated participants. The battery, long-session heat, Bidding at 10, reconnect, iPhone, mobile data/TURN and hand-checked admin voice are unverified and monitored after the release. The rate-limit defect (section 3A) is fixed separately. |

## 5. Optional / deferred manual checks (automated coverage exists; not blocking)

The owner stopped these on 2026-12-03. They are **deferred, not passed**:

- Pausing in every phase:
  - Dehla Pakad: trump selection, grace, Koth, Grand Slam and between rounds. Partly observed: the deal
    and turns were recorded, and the Koth pause was frozen correctly in the decision period.
  - Bidding: the deal and bidding. Trump choice and play passed.
- Exit/Forfeit disabled while paused, spectator view of the pause, repeated pause/resume, maintenance
  pause mode end to end, pending pause, role refusals, flag off, cancelling a paused coin match, the pause
  audit records, `active_matches.py` with a paused match.
- Phase 2 security checks performed only by automated tests: seated administrator refusal (observed once
  in passing), private room watching, Moderator refusal for private cards, cards cleared on reconnect or
  role removal, supervision audit records.
- Staff-role change with Clerk re-verification. This becomes mandatory before `SUPER_ADMIN_USER_ID`
  (section 4).
- Manual coin refund on the release candidate (both games). Not performed on the RC; mandatory before
  `ADMIN_CANCEL_ENABLED` (section 4).

Every outstanding manual financial and security check, with its status and what it gates, is reconciled in
one table at the end of `docs/release-checklist-v1.2.0.md`. None is marked passed.

Skipped automated test: the opt-in primary step-down test in `test_settlement_mongo.py`
(`SETTLEMENT_TEST_STEP_DOWN=1`) was skipped in every real-MongoDB run, including the RC campaign.

## 6. Review findings (Phase 0 to 2B)

**Financial safety.**
- Settlement gains only the `admin_void` outcome. It refunds every human's entry with no fee, uses an
  immutable plan, and stores an idempotent `cancellation` history row (upsert on a unique index, plan-id
  mismatch goes to review).
- Winner, forfeit, exit and start-refund paths are unchanged.
- Real-MongoDB kill-at-every-write suites cover cancellation in both games, racing the last card and an
  exit, and stake rooms starting while maintenance is stored. All passed on the release candidate, and the
  race test passed 20 of 20 separate runs (section 7).

**Security.**
- Every new administrative endpoint requires its specific permission:
  - audit: `admin:audit:read`
  - maintenance: `admin:maintenance:manage`
  - live matches: `admin:lobbies:read`
  - inspection: `admin:spectate`
  - private cards: `admin:cards:view`
  - voice: `admin:voice`
  - cancellation: `admin:matches:cancel`
  - pause: `admin:matches:pause`
- Sensitive actions additionally need a recent sign-in. Ending one's own card or voice access needs only
  the session.
- `/api/platform/status` is public by design: maintenance state and countdown only.
- A seated administrator cannot pause, inspect or show cards for their own match. The pause refusal was
  observed in testing.
- No secret is in the change set; `.env` is ignored, and `.env.example` holds placeholders only.
- Known limitation: the microphone lock while cards are shown is enforced in the browser only
  (peer-to-peer audio, documented in `docs/voice-chat.md`).

**Database integrity.**
- New unique indexes exist only on new collections (`cancelled_matches`, `match_pause_requests`). The
  partial unique index on `admin_audit_logs.seq` doesn't apply to v1.1.0 records, which have no `seq`. No
  migration of existing documents can fail on a duplicate.
- The staff-role migration runs once at startup only when `SUPER_ADMIN_USER_ID` is set, keeps the v1.1.0
  `role` field in step, and is audited.
- Settlement pauses itself until its required unique indexes are confirmed (existing behaviour, now
  including `cancelled_matches`).

**Deployment compatibility.**
- `release_compat.py` refuses an older release in three cases: while maintenance is active or scheduled,
  while any match is paused or pause mode is set, and once any administrative cancellation exists.
- It runs in three places: `rollback.sh` (before draining and again before switching), `deploy.sh` (before
  its automatic switch back; the service is stopped instead), and systemd before every start (once
  installed).
- Rolling back to v1.1.0 is otherwise safe. The heartbeat document, `clock_at` and the staff fields are
  ignored by v1.1.0.
- Line endings for `deploy/**` and `*.sh` are forced to LF by `.gitattributes`. `active_matches.py` has CRLF
  in the Windows working copy only and is normalised on commit.
- Old-release pruning keeps every rollback target, and a pruning problem never fails a finished deploy.

**Restart recovery (Phase 2B).**
- Verified manually (steps 4a, 4b, 4c, recorded) and by real Uvicorn and real-MongoDB kill tests.
- After a graceful restart the remaining time is exact to the millisecond. A crash can cost up to 2 s,
  never adds time, and has automated coverage only.
- The reconnection hold waits at most 30 s after startup.

## 7. Test results (final, 2026-12-03, on the frozen code)

| Suite | Result |
|---|---|
| Backend, full (`pytest tests`) | **2,086 passed, 2 skipped** (after the voice correction; 2,083 before it) |
| Frontend, full (48 suites) | **628 passed** (after the voice correction) |
| Production build | **Compiled successfully**, rebuilt after the voice correction (no frontend source changed, only test fixtures) |
| Real MongoDB 8.0.38 RC campaign (5 suites) | **34 passed, 1 skipped** (opt-in primary step-down test), 25 min 50 s |
| Intermittent race test, 20 separate runs | **20 passed, 0 failed** |
| Manual (owner) | Phase 1 accepted; Phase 2 accepted; Phase 2B: pause/resume, overlap and restart steps 4a/4b/4c passed; the rest deferred (section 5) |

The voice correction (10/2) was made while the RC campaign was running. It changes only `backend/voice.py`
constants and docstrings, which the real-MongoDB suites do not exercise.

Real-MongoDB runs used the retained, verified MongoDB 8.0.38 archive on a local three-member replica set;
nothing was downloaded. Outputs are in
`dehla-pakad-test-results/mongodb-8.0.38-2026-12-03-phase2b/rc-2026-12-03/`.

## 8. Recommended order

1. Done: the ten-participant voice test (partial, accepted); the release branch, its push and the pull
   request.
2. Owner approval: merge into `development`, fast-forward `main`, tag `v1.2.0`.
3. Deploy with all new controls off (section 3 list), staff roles in legacy mode and voice at 10/2. Then
   check System health, install `release-guard.conf`, and monitor voice (`docs/deployment-plan-v1.2.0.md`).
4. After the release: the voice signalling fix (section 3A), as its own change.
5. Later, one at a time, each with its checks (section 4):
   1. guard refusal verification
   2. persistent maintenance
   3. `ADMIN_CANCEL_ENABLED`, with `admin-void-guard.conf`
   4. `MATCH_PAUSE_ENABLED`
   5. `SUPER_ADMIN_USER_ID`
