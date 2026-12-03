# v1.2.0 release readiness report

Prepared 2026-12-03, after the feature freeze. Scope: Phases 0, 1, 2 and 2B, all uncommitted on the
`development` branch on top of `v1.1.0` (HEAD = the `v1.1.0` tag). Nothing has been committed, pushed,
deployed or changed on production. Detailed evidence: `docs/release-checklist-v1.2.0.md`.

## 1. Verdict

**Not yet ready to deploy. No code defect is open, and every automated check passed.** Two release
blockers remain, and each needs an action or approval from the owner (section 3). Once they are cleared, v1.2.0 can be deployed with every new
administrative control switched off. Each control is then enabled later, on its own, behind its own
checks (section 4).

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

1. **Ten-participant voice test on mobile devices (production activation requirement for the approved
   voice configuration).**
   - Approved by the owner on 2026-12-03: `VOICE_MAX_PARTICIPANTS=10`, `VOICE_ADMIN_PLACES=2` in both
     games, i.e. 8 regular places plus 2 reserved administrator places. Dehla Pakad 4 players + 4
     spectators + 2 administrators; Bidding 6 players + 2 spectators + 2 administrators. There is no
     interim fallback to the v1.1.0 values (6/0).
   - Unused administrator places stay reserved: players and spectators never use them. All existing voice
     access restrictions are unchanged (permission, recent sign-in, per-view grant, at most two
     administrators, seated players always keep their places, nobody is removed to make room).
   - The code default and hard limit are now 10 (v1.1.0: 6). The division is covered by automated tests;
     it has **not** been checked by hand at 10 places.
   - **Not yet performed:** 10 simultaneous voice participants on mobile devices (audio quality, CPU,
     battery, heat, with nine peer connections per browser; checklist sections 5 and 6).
   - Because 10/2 is also the code default, deploying v1.2.0 activates it. The mobile test must therefore
     pass before the production deploy. Set both values explicitly in `backend.env`.
2. **Owner review and the source-control step.** All of v1.2.0 sits uncommitted on `development`.
   - Per AGENTS.md it goes onto a feature/release branch and is reviewed before it reaches `main` and
     production.
   - Each step needs the owner's explicit approval: the commit, the push and the pull request.

Not blockers, but must be part of the deploy itself (standard procedure, `deploy/README.md`):

- Confirm an Atlas cluster snapshot exists. `deploy.sh` also takes and verifies a `mongodump` before
  switching.
- Deploy in a quiet window. `deploy.sh` refuses while any match, public lobby or starting room exists, and
  drains the backend.
- Keep `ADMIN_CANCEL_ENABLED` and `MATCH_PAUSE_ENABLED` **unset**. Keep `SUPER_ADMIN_USER_ID` **empty**
  (v1.1.0 roles) until its checks are done (section 4).
- **Do not use Admin > Maintenance in production** until the guards (section 4, item 1) are installed. It
  has no feature flag, so this is an operating rule, not an enforced one.
- After the deploy: Admin > System health shows every index healthy, including `cancelled_matches`,
  `match_pause_requests` and the partial `admin_audit_logs.env_seq_unique`.
- Restart recovery needs a previous heartbeat. The deploy restart has none, but it runs with no match in
  progress, so nothing is affected. The new release writes its heartbeat within 2 s of starting, and every
  later restart is credited.

## 4. Mandatory checks before enabling each control (separate approval each)

| Before enabling | Required first |
|---|---|
| Persistent maintenance in production, `ADMIN_CANCEL_ENABLED`, `MATCH_PAUSE_ENABLED` | Rollback guards installed and verified (checklist section 3): root-owned `release_compat.py` copy (`cmp` equal), `release-guard.conf` and `admin-void-guard.conf` drop-ins, refusal verified by hand, normal restart verified |
| `ADMIN_CANCEL_ENABLED=true` | The guards above, plus manual coin-refund verification on the release candidate (cancel a coin table in both games: every entry refunded once, no fee, "Refunded" only after verification) |
| `MATCH_PAUSE_ENABLED=true` | The guards above (including the `paused_matches.txt` refusal check) and the runbook note that paused matches block deployments |
| `SUPER_ADMIN_USER_ID` (staff roles migration) | Production Clerk session tokens carry `fva` (token version 2). Real-Clerk re-verification for a role change, with and without a second factor. Role changes end the target's privileged sessions (checklist section 2) |
| `VOICE_MAX_PARTICIPANTS=10`, `VOICE_ADMIN_PLACES=2` (active from the deploy, see section 3, item 1) | The ten-participant voice test on mobile devices (10 simultaneous participants, e.g. 4 players + 4 spectators + 2 administrators; audio, CPU, battery, heat). Recommended with it: a hand check of the 10-place division in both games |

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

1. Owner: the ten-participant voice test on mobile devices (section 3, item 1).
2. Owner approval: commit v1.2.0 to a release branch, push, open a pull request, review.
3. Deploy with all new controls off (section 3 list) and voice at 10/2, check System health.
4. Later, one at a time, each with its checks (section 4):
   1. guards
   2. persistent maintenance
   3. `ADMIN_CANCEL_ENABLED`
   4. `MATCH_PAUSE_ENABLED`
   5. `SUPER_ADMIN_USER_ID`
