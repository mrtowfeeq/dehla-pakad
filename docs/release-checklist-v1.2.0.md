# v1.2.0 release checklist (Phases 0, 1, 2 and 2B)

Every item must be ticked before v1.2.0 goes to production. Nothing here was done on production by the
developer; production steps need the owner's separate approval.

## 1. Automated tests (local)

- [x] Phase 1 real-MongoDB suites on MongoDB 8.0.38, three-member local replica set (2026-12-03):
  `tests/test_admin_cancel_mongo.py`, `test_settlement_mongo.py`, `test_bidding_mongo.py`:
  27 passed, 1 skipped (the opt-in step-down test).
- [x] Full backend suite (1,917 passed, 2 skipped), full frontend suite (561 passed), production build.
- [x] Re-run the real-MongoDB suites on the final release candidate (after Phase 2B): 34 passed, 1 skipped
  (2026-12-03; section 6).
- [x] Phase 2 focused suites: `tests/test_admin_supervision.py`, `test_voice_chat.py`,
  `test_spectator_mode.py`; frontend `SpectatorView`, `VoicePanel`, `AdminMatchInspect` tests. Phase 2
  changes no settlement or persistence code, so no real-MongoDB campaign was run for it.
- [x] After Phase 2 (2026-12-03): full backend suite 1,950 passed, 2 skipped; full frontend suite 582
  passed; production build OK.

### Open item: one unexplained intermittent failure

During the Phase 1 run, `test_admin_cancel_mongo.py::test_stake_rooms_starting_while_another_client_stores_maintenance_never_charge_a_later_claim`
failed **once**, when run in one process after the race tests. Its traceback was not kept, so the cause is
**not confirmed**. It then passed in 6 combined runs, 8 runs on its own and the final full run.

- Most likely cause (unproven): the check that the race was exercised (some starts ahead of the activation
  and some behind it) can fail by chance in a slow first run. Since then the test runs up to 40 rounds until
  both outcomes were seen.
- Every other assertion of the test is a deterministic safety property (no start claimed after maintenance
  was stored ever charges an entry; every room ends playing with each entry once, or in the lobby with
  nobody charged).
- [x] Before release: run that test at least 20 times on the replica set and keep the full output of any
  failure. A failure of a safety assertion is a release blocker. Done 2026-12-03 on the release candidate:
  **20 of 20 separate runs passed**, so no failure output exists.
- **Unresolved:** the cause of the single earlier failure is **still unknown**. It was never reproduced
  (6 combined runs, 8 single runs, the Phase 1 full run, 20 RC runs), and without its traceback it cannot
  be determined whether a safety assertion or the "race exercised" check failed. The explanation above
  remains a hypothesis. If it ever fails again, keep the full output and treat it as a blocker until the
  failing assertion is known.

## 2. Phase 0: remaining manual security checks (real Clerk)

- [ ] Production Clerk session tokens include the `fva` claim (session token version 2). Read-only check at
  release; without it nobody can change roles (docs/admin-roles.md, "Recent sign-in").
- [ ] Real Clerk re-verification: a role change with a sign-in older than 10 minutes shows Clerk's "confirm
  it's you" dialog, succeeds after confirming, changes nothing when cancelled, and is audited
  `recent_auth_required`. With and without a second factor on the account.
- [ ] Role changes end the target's privileged sessions at once, and the 30-second check ends them after a
  change made elsewhere.

## 3. Production: rollback guards BEFORE enabling the new controls

Install and verify these **before** setting `ADMIN_CANCEL_ENABLED=true` or `MATCH_PAUSE_ENABLED=true` **and
before anybody schedules or activates persistent maintenance** in production (deploy/README.md, section 10). Until both are verified,
leave `ADMIN_CANCEL_ENABLED` and `MATCH_PAUSE_ENABLED` unset and do not use Admin > Maintenance in production.

- [ ] Root-owned copy of the check: `/opt/dehla-pakad/shared/guards/release_compat.py` (installation steps
  in `deploy/systemd/release-guard.conf`); `cmp` shows it equals the current release's
  `deploy/scripts/release_compat.py`, and `deploy.sh` prints no guard warning.
- [ ] `release-guard.conf` installed in `/etc/systemd/system/dehla-pakad.service.d/`, `daemon-reload` done;
  `systemctl cat dehla-pakad` shows the `ExecStartPre` line.
- [ ] `admin-void-guard.conf` installed next to it (and the existing settlement and Bidding guards still
  present); `systemctl cat dehla-pakad` shows its `AssertPathExists` line. Note: from then on, systemd
  will not start v1.1.0 (it has no `admin_void_settlement.txt`), so the earliest rollback target becomes
  v1.2.0. The deployment plan installs it together with `ADMIN_CANCEL_ENABLED` (readiness report
  section 3C).
- [ ] Verify the guard refuses: with maintenance scheduled or active, `release_compat.py` run by hand against
  a v1.1.0 release folder exits 6 and names maintenance; against the current release it exits 0.
- [ ] Verify a normal restart still works with the guards installed (in a maintenance window).
- [ ] Only then: `ADMIN_CANCEL_ENABLED=true` in `/opt/dehla-pakad/shared/backend.env` (separate approval).

Not covered by any guard (keep in the runbook): starting an older backend by hand outside systemd,
removing the drop-ins, restoring a database backup taken before maintenance began.

## 4. Phase 1: manual verification (local)

- [x] Admin > Maintenance and Admin > Live matches pages (local, 2026-12-03).
- [x] Scheduled maintenance: countdown banner, start at the set time, every new-match control blocked with
  the reason (never "restarting"), queue emptied, Draining/Ready shown. Confirmed by the owner.
- [x] A match running when maintenance is activated plays to its end (Draining, then Ready); reopening
  restores everything. Confirmed by the owner.
- [x] Clerk re-verification during a match cancellation (local, 2026-12-03). Defect found and fixed: our
  modal confirmation dialog left Clerk's dialog unusable (Radix sets `pointer-events: none` on <body>,
  traps focus and hides the rest of the page). Open dialogs are now suspended while Clerk's dialog is
  shown (`lib/dialogSuspension.js`, `hooks/useVerifiedRequest.js`); the owner confirmed it works.
- [ ] The same with a staff-role change (Admin > Administrators).
- [x] Administrative cancellation (local, 2026-12-03): Cancellations tab, "Cancelled by Administrator"
  History rows, refund, balances, statistics/XP/rankings unchanged, room closed. Confirmed by the owner.
- [x] Server-console recovery tool (local, Windows): `status`, dry run, refusal without an interactive
  terminal, refusal on a wrong confirmation, activation and successful reopening; audit records present
  (`source: server_console`, operator) and Admin > Audit logs "Verify chain" reports Intact. The Linux-only
  checks (environment file chmod 600, owner or root) are covered by automated tests; repeat them on the
  server when the tool is first needed there.

**Phase 1 manual verification: accepted by the owner on 2026-12-03.** Still open for the final release:

- [ ] Manual coin refund verification on the final release candidate: administratively cancel a coin table
  (Dehla Pakad and Bidding) and confirm each entry is refunded exactly once, with no fee, and shown as
  Refunded only after verification.
- [ ] Staff-role change with Clerk re-verification (section 2 and above).
- [x] The intermittent race-test failure (section 1): 20 of 20 separate runs passed on the release candidate
  (2026-12-03). Not reproduced; the cause of the single earlier failure remains unconfirmed.
- [ ] The production rollback guards (section 3) before any use of the new controls in production.

## 5. Phase 2: administrative match supervision (local manual verification)

Implemented locally. Nothing here is enabled or changed on production.

- [x] Admin > Live matches: Inspect opens the read-only page for both games (desktop and mobile widths):
  teams, names, cards left, connection, current turn and timer, scores, round, spectators, voice
  participants, recent events. No control changes the match.
- [ ] A seated administrator cannot Inspect, Spectate (admin view) or show cards for their own match.
- [ ] Private room with spectators switched off: an administrator can still watch; ordinary spectators
  cannot.
- [x] Silent spectating (replaces the presence indicator, owner decision 2026-12-03): players and spectators
  see nothing when an administrator starts or stops watching or shows/hides cards; the spectator count
  excludes administrators; the inspection page lists them; in voice an administrator is labelled.
- [x] Private hands update live, without refresh: every card (including timer auto-plays and bots), the deal
  stages, tricks and the next round, in both games and in Hath Band; also with a second (slow or
  backgrounded) device watching the same match.
- [x] Super Admin or Platform Admin: Show private cards asks for re-verification, then shows every hand
  (Dehla Pakad: during the 5 + 4 + 4 deal only the dealt cards; Bidding: six hands, Hath Band seats marked).
  Hide removes them at once.
- [ ] Moderator: no Show private cards control; a direct request is refused (403).
- [ ] Reconnecting, opening another match, leaving, the match ending, or removing the role: the cards
  disappear and do not come back without a new Show (and re-verification).
- [x] Admin voice: re-verification, joins muted with no microphone prompt; microphone, sound and leave work
  separately; others see "Administrator". Showing cards turns the microphone off and disables it; hiding the
  cards leaves it off.
- [ ] Audit log: `private_cards_view_started` / `_ended`, `admin_voice_access_granted` / `_ended`,
  `match_inspected`; no card appears in any record.

**Phase 2 manual verification: accepted by the owner on 2026-12-03** (local), including the corrected
inspection page, live private cards, silent administrative spectating and administrator voice access
(with the voice division as it was then: 8 places; corrected to 10 below). The five security checks still unticked above (seated administrator,
private room, Moderator refusal, cards cleared on reconnect/role removal, audit records) are covered by
automated tests only and were not performed manually: they stay open (section 6).

Production activation (each needs the owner's separate approval):

- [ ] Voice capacity of 10 (owner correction 2026-12-03, replacing the earlier 8; **approved 2026-12-03, no
  fallback to 6/0**): `VOICE_MAX_PARTICIPANTS=10`,
  `VOICE_ADMIN_PLACES=2` (also the defaults; the hard limit is now 10). 8 regular places + 2 administrator
  places: Dehla Pakad 4 players + 4 spectators + 2 administrators; Bidding 6 players + 2 spectators + 2
  administrators. Unused administrator places stay reserved. Intended v1.2.0 production configuration.
  It was to be enabled only after a ten-participant voice test on mobile devices passed. That test was
  **partially performed**, and the owner accepted the partial result for a controlled release on
  2026-12-03 (section 6A). Set both values explicitly in `backend.env`.
- [x] Local check of the voice division at the earlier 8 places: Bidding with six players in voice, an
  administrator joins; Dehla Pakad 4 + 2 + 2; nobody is removed (owner, 2026-12-03).
- [x] Automated check of the 10-place division (2026-12-03): Dehla Pakad 4 + 4 + 2 and Bidding 6 + 2 + 2,
  a fifth Dehla spectator (third Bidding spectator) refused while both administrator places are unused,
  administrators then admitted, a third administrator refused, nobody removed (`test_voice_chat.py`,
  `test_bidding_rooms.py`). Not yet checked by hand at 10 places.
- [ ] `ADMIN_SPECTATOR_LIMIT` left at its default (5) unless the owner decides otherwise.
- [ ] Known limitation accepted: the microphone lock while cards are shown is enforced in the browser only
  (peer-to-peer audio; see docs/voice-chat.md).

## 5B. Phase 2B: persistent match pause and resume (local manual verification)

Implemented locally 2026-12-03 (`docs/admin-maintenance.md`, "Pausing matches"). Manual results are recorded per item below; unchecked items are open.

Automated (local):

- [x] `tests/test_match_pause.py`: 40 passed (both games, every phase with a clock, overlapping holds,
  repeated requests, restart while paused and while counting down, unsaved writes, stale callbacks, a
  concurrent move, maintenance transitions, endpoints, the release check).
- [x] Review fixes (2026-12-03): matches held at startup until the maintenance state is known (both games,
  drain and pause mode, stored pause and countdown kept, failed clock write keeps it held); durable pause
  requests (pending reported as 202, a crash before the retry re-applies it, resume withdraws, ended match
  abandoned, failed reported); reopening removes only maintenance holds, a failed removal is retried, and a
  backend down during the reopen removes them at startup: `tests/test_match_pause.py` 57 passed; related
  backend suites 1,155 passed; frontend pause tests (spectator notice above every layer and during the
  countdown, table notice above the round result, pending/requested badges) 89 passed; build OK. The
  real-MongoDB pause suite was not re-run for these fixes (see section 6).
- [x] Suites touching `game_service`, `server` or maintenance: 1,631 passed, 1 skipped; settlement and
  administrative cancellation after the final change: 832 passed; admin, maintenance and deploy: 377 passed.
- [x] Frontend: `PausedOverlay`, `AdminLiveMatches` (pause dialog, badge, maintenance progress),
  `BiddingTable` (paused table), with `GameTable`, `SpectatorView`, `AdminMatchInspect`, `Admin`: 79 passed;
  production build OK.
- [x] Restart recovery (server heartbeat, 2026-12-03, after the step 4a finding below):
  `tests/test_restart_recovery.py` 29 passed (both games, every clock, graceful shutdown, crash, repeated
  restarts including a crash during and soon after recovery, expired timers, missing/invalid/future/stale
  records, unreadable heartbeat, failed shutdown write, failing beats, paused match, maintenance hold, resume
  countdown, one shared document read before it is replaced); with `tests/test_match_pause.py`: 86 passed.
- [x] Real MongoDB 8.0.38 (retained verified archive, not downloaded again), 2026-12-03:
  `tests/test_restart_recovery_mongo.py` (a backend killed before and after every write of its startup,
  recovery and graceful shutdown, both games, then two restarts: never longer, at most one interval shorter,
  one heartbeat document) with `tests/test_match_pause_mongo.py`: 7 passed. This run found and fixed a crash
  within 2 s of recovery reusing the older carried moment (up to 2 s extra).
- [x] Real MongoDB 8.0.38, three-member local replica set, from the retained verified archive (not downloaded again), 2026-12-03: `tests/test_match_pause_mongo.py` (the backend killed at every pause and resume write, both games, and a stale second copy of a paused match) with `test_admin_cancel_mongo.py`, `test_settlement_mongo.py`, `test_bidding_mongo.py`: 32 passed, 1 skipped (the opt-in step-down test). Output kept in `dehla-pakad-test-results/mongodb-8.0.38-2026-12-03-phase2b/`.

Manual (local, real Clerk, two browsers or more; each item open until performed). On 2026-12-03 the owner
stopped the remaining repetitive manual pause checks: they are **deferred, not passed**. Each keeps its
automated coverage; the one partly observed is noted (the seated-administrator refusal was observed in
passing: "You play in this match, so you cannot pause or resume it").

- [x] Owner, 2026-12-03, `MATCH_PAUSE_ENABLED=true` locally: a Dehla Pakad match paused from Admin > Live
  matches during a player's turn; on Resume the table showed the 3-second countdown and play continued.
  Only this was confirmed; the other checks below stay open.

- [ ] **Deferred (owner decision 2026-12-03, not passed):** Dehla Pakad, pause by an administrator during: trump selection, the deal, a player's turn, the grace
  period, a Koth decision, a Grand Slam decision, the pause between rounds. Each time: the overlay shows the
  reason and "Paused by an administrator", cards and scores stay visible, no move is possible, bots wait, the
  timer does not run; after Resume, a 3-second countdown, then the same turn with the time it had left.
  Recorded so far (2026-12-03, `watch_4a.log`; timers only, the on-screen checks still to be confirmed):
  the deal (paused 10:26:49 with 8.854 s, resumed with exactly 8.854 s) and a player's turn (several, exact).
  Koth decision, owner, 2026-12-03, controlled local scenario (engine-played deal seeded into a local test
  database; separate test backend and frontend on ports 8001/3001; a second Platform Admin account appointed
  in that test database through the Administrators page, because a seated administrator may not pause):
  stored paused with 30 s, resumed after the 3-second countdown, paused again during the decision with
  exactly 3.163 s left in the decision period (not grace); prompt hidden, cards, tens and scores unchanged
  (confirmed by the owner). The resume and the decision itself (step 6.3) were NOT performed. Not tested
  manually: trump selection, grace period and the pause between rounds in Dehla Pakad, the Grand Slam
  decision, and the on-screen checks for the deal. Automated coverage: `tests/test_match_pause.py` (every
  phase with a clock, both games). The isolated environment was closed and its test database dropped.
- [ ] **Deferred (owner decision 2026-12-03, not passed):** Bidding, the same during the deal, bidding, trump choice and play.
  Owner, 2026-12-03 (recorded, `watch_4a.log`, UTC): trump choice PASSED: Bidding match d2a9ffe8 paused at
  10:34:51.8 with 7.633 s; resumed, 3-second countdown to 10:35:50.433; deadline 10:35:58.073 = exactly
  7.633 s; seq and hands unchanged; the owner confirmed overlay, no move, timer frozen. Play (grace period)
  PASSED: paused 10:43:53.6 with 3.907 s of grace; resumed after the 3-second countdown (to 10:44:35.570);
  grace deadline 10:44:39.492 = exactly 3.907 s; hands unchanged; confirmed by the owner. Deal and
  bidding: open.
- [ ] **Deferred (owner decision 2026-12-03, not passed):** Exit Match and Forfeit are disabled while paused; closing the tab and reconnecting shows the paused
  table (and the countdown when resuming) without a refresh; voice keeps working.
- [ ] **Deferred (owner decision 2026-12-03, not passed):** Spectators and an administrator spectating see the pause; no private card appears in any pause message.
- [ ] **Deferred (owner decision 2026-12-03, not passed):** Repeated Pause (two administrators) keeps the first remaining time; repeated Resume does not restart
  the countdown.
- [ ] **Deferred (owner decision 2026-12-03, not passed):** Maintenance in pause mode: start it with "Pause them"; the progress reaches "All N running matches are
  paused"; a new room cannot start; Resume all leaves a match an administrator paused still paused; Reopen.
- [x] Overlap: pause a match individually, then Pause all, then Resume all (still paused), then Resume.
  Owner, 2026-12-03: individual pause + maintenance in pause mode; Resume all and Reopen both kept the
  individual pause; the manual Resume showed the 3-second countdown and play continued normally.
- [x] Restart the backend while a match is paused, and once during the countdown: it comes back paused /
  counts down again from 3 with the same remaining time.
  Steps 4b and 4c, owner, 2026-12-03 (recorded, `watch_4a.log`, backend without `--reload`; UTC), PASSED:
  4b: administrator pause stored 10:18:45.946 with 1.962 s on the owner's turn; graceful stop 10:19:58.770,
  start 10:20:56.450: still paused (same hold, reason, frozen 1.962 s, rev 1), no resume, no countdown, the
  match record unchanged. Manual Resume ~10:22:47.5: 3-second countdown to 10:22:50.520, then the turn
  deadline 10:22:52.495 = exactly 1.962 s; grace and auto-play as normal.
  4c: administrator pause 10:27:31.669 with 12.313 s; Resume ~10:28:25.8 (countdown to 10:28:28.817); graceful
  stop during it at 10:28:27.692 (1.1 s left); start 10:29:28.366; held until the owner reconnected, then a
  new full countdown (rev 3, to 10:29:36.921); turn deadline 10:29:49.234 = exactly 12.313 s. Turn, trick,
  scores (1–2, round 3), tricks won and every hand (fingerprint) unchanged across both restarts; normal play
  afterwards. (One more restart while running, 10:25:34.660 → 10:26:01.049: 11.603 s kept exactly.)
- [x] Restart the backend while a match is running: the table shows "Held while the server starts up" until
  the maintenance state is read, then continues with the time it had.
  Step 4a, owner, 2026-12-03 (first attempt): reconnected, cards, scores and turn unchanged, but the timer
  went to "Auto" (grace). Root cause: the downtime was counted against the stored wall-clock deadline (both
  games). Fixed with the server heartbeat ("Restart recovery" in `docs/admin-maintenance.md`). To be
  repeated: the first restart after the fix has no previous heartbeat and still counts downtime; the
  second restart is the one that verifies it.
  Second attempt, owner, 2026-12-03: still reported a different timer. Dev data showed every restart credited
  its downtime; a real Uvicorn `--reload` reproduction restored the exact remaining time. Confirmed frontend
  issue: while the game connection was down the table kept counting down the old deadline (to 0 s). Fixed:
  "Reconnecting to server…" notice, no countdown and no moves until the server's state arrives again (both
  games; `GameTable.reconnect.test.jsx`, `BiddingTable.test.jsx`; 39 passed, build OK). The original
  discrepancy is NOT yet verified as resolved: open until the recorded restart test confirms it.
  Third attempt, owner, 2026-12-03 (recorded): stopped at 12 s, 2 s after reconnecting. The read-only
  recording showed two defects: (1) the backend restored exactly 11.675 s but resumed the clock 10.1 s
  before the browser had reconnected (backoff up to 8 s plus sign-in); (2) in an earlier restart a pause
  pass running 38 ms after the shutdown released the shutdown hold and stored a full turn (8 s extra).
  Fixed (approved): the shutdown stops the maintenance worker, pause passes and heartbeat before it freezes,
  and nothing releases a shutdown hold; after a restart the match waits (at most 30 s after startup) for
  the human whose clock runs, then the 3-second countdown; the browser reconnects within 2 s ("Restart
  recovery" in `docs/admin-maintenance.md`). Automated results: `test_restart_reconnect_hold.py` 31 passed (with `test_restart_recovery.py` and `test_match_pause.py`: 117); frontend 47 passed (incl. the 2 s backoff test), build OK; real Uvicorn on the local replica set, both games: reconnect 10 s late → held, then countdown, clock 0.11–0.16 s shorter (Ctrl+C to freeze), never longer; no reconnect → continued 33 s after startup (30 s + countdown), 0.11–0.21 s shorter; shutdown with a pause pass every 5 ms → 0.13–0.16 s shorter, no release; real-MongoDB kill-at-every-write (`test_restart_recovery_mongo.py`, `test_match_pause_mongo.py`) 7 passed.
  Fourth attempt, owner, 2026-12-03 (recorded, read-only watcher `watch_4a.log`; backend without
  `--reload`): PASSED, confirmed by the owner. Three restarts of Dehla Pakad match 1490d096 during the
  player's turn, all graceful; the remaining time stored at the freeze equals the time restored exactly:
  | stop (`stopped_at`) | left at stop | new boot | countdown starts (player back) | resumed | left after |
  | 10:10:45.294 | 11.327 s | 10:10:57.319 | 10:11:01.493 (+4.2 s) | 10:11:04.499 | 11.327 s |
  | 10:11:10.450 | 5.376 s | 10:11:29.437 | 10:11:34.957 (+5.5 s) | 10:11:37.964 | 5.376 s |
  | 10:11:51.927 | 11.030 s | 10:12:02.377 | 10:12:09.558 (+7.2 s) | 10:12:12.565 | 11.030 s |
  (UTC.) The match stayed held until the player had reconnected, then the 3-second countdown ran
  (`resume_at` − `paused_at` = 3.000 s each time). Turn, seq, trick, scores, tricks won and every hand
  (size and fingerprint) were identical before and after each restart; afterwards the normal grace and
  auto-play timeouts ran as before. The first of the three was shut down by the backend still running the
  old code (started before the fix), the other two by the new code. The original timer discrepancy is
  resolved for graceful restarts; a crash restart was not part of this manual step (automated only).
- [ ] **Deferred (owner decision 2026-12-03, not passed):** Pending pause: with the database write failing (local only), Pause reports "Pause pending" and the
  badge says "not saved yet"; once the database is back it becomes "Paused · administrator".
- [ ] **Deferred (owner decision 2026-12-03, not passed):** Refusals: Moderator, Wallet Admin, Support and Read-only see no Pause button and get 403; an
  administrator seated in the match gets 403; a wrong room code or a reason under 10 characters is refused;
  re-verification is requested when the sign-in is not recent.
- [ ] **Deferred (owner decision 2026-12-03, not passed):** `MATCH_PAUSE_ENABLED` off: no Pause button and the note is shown; a match paused earlier can still be
  resumed and cancelled; switching the flag off resumed nothing.
- [ ] **Deferred (owner decision 2026-12-03, not passed):** Cancel a paused coin match: refunded once, players see the cancellation.
- [ ] **Deferred (owner decision 2026-12-03, not passed):** Audit log: `match_pause_requested`, `match_paused`, `match_resume_requested`, `match_resumed`,
  `maintenance_pause_all`, `maintenance_matches_paused`, `maintenance_resume_all`,
  `maintenance_matches_resumed`, with the administrator, reason and match ids.
- [ ] **Deferred (owner decision 2026-12-03, not passed):** `deploy/scripts/active_matches.py` while a match is paused prints it in `active_matches` and in
  `paused_matches`; the deployment readiness on Admin > Maintenance is not "Ready".

Production activation (separate approval):

- [ ] Rollback guards from section 3 installed and verified, including the refreshed root-owned
  `release_compat.py` copy that knows `paused_matches.txt` (`cmp` with the release's copy).
- [ ] Verify the guard refuses: with a match paused (or maintenance in pause mode), `release_compat.py` run by
  hand against a release folder without `backend/release_guards/paused_matches.txt` exits 6 with "paused
  matches exist" (or the pause-mode message); against the current release it exits 0.
- [ ] Only then: `MATCH_PAUSE_ENABLED=true` in `/opt/dehla-pakad/shared/backend.env`. Until then leave it unset.
- [ ] Runbook note: a paused match is **not** deployment-safe; deployments wait for it like any running match.

## 6. Still open before the v1.2.0 release

- [~] **Mobile voice performance: partial; the owner accepted the partial validation for a controlled
  release (2026-12-03).** Dehla Pakad at 10 for 6.4 minutes (planned 30) on one Android phone plus nine
  automated participants; results and the unverified parts are in section 6A. Not marked passed.
- [ ] **Voice signalling rate-limit defect** (found in the voice test, section 6A): separate post-release
  fix. Not fixed in v1.2.0.
- [ ] **Phase 2 security checks not yet performed manually** (section 5: seated administrator, private room,
  Moderator refusal, cards cleared on reconnect or role removal, audit records).
- [ ] **Security (real Clerk)**: section 2 (`fva` claim, re-verification with and without a second factor,
  privileged sessions ended on role changes) and the staff-role change with re-verification (section 4).
- [ ] **Production rollback guards** (section 3) before `ADMIN_CANCEL_ENABLED`, `MATCH_PAUSE_ENABLED` or
  maintenance is used there.
- [x] Real-MongoDB suites on the final release candidate, and the 20-run check of the intermittent race test
  (section 1): `test_admin_cancel_mongo`, `test_settlement_mongo`, `test_bidding_mongo`,
  `test_match_pause_mongo`, `test_restart_recovery_mongo` **34 passed, 1 skipped** (the opt-in primary
  step-down test, `SETTLEMENT_TEST_STEP_DOWN=1`), 25 min 50 s; race test **20 of 20 passed** (2026-12-03, MongoDB 8.0.38, local three-member replica set, results in `dehla-pakad-test-results/mongodb-8.0.38-2026-12-03-phase2b/rc-2026-12-03/`).
  The voice correction (10/2) was made during the campaign and touches no code these suites exercise.
- [ ] Manual coin refund verification on the final release candidate (section 4).
- [x] **Phase 2B manual verification** (section 5B): pause/resume, the maintenance overlap and restart steps
  4a, 4b and 4c passed (owner, 2026-12-03). The remaining manual pause scenarios are **deferred, not passed**
  (owner decision 2026-12-03); they rely on automated coverage.
- [ ] **`MATCH_PAUSE_ENABLED`** stays off in production until the guards (section 3 and 5B) are verified.
- [ ] Paused matches are not deployment-safe: confirm the deployment runbook waits for them.
- [x] Re-run `tests/test_match_pause_mongo.py` on the real replica set with the review fixes (startup hold,
  pause requests) as part of the final release-candidate run (section 1): passed in the RC campaign.
- [ ] `match_pause_requests` indexes created on production (`ensure_indexes`, Admin > System health).
- [x] Restart recovery: manual step 4a repeated after the heartbeat and reconnection-hold fixes (section 5B;
  owner, 2026-12-03, passed).
- [x] The real-MongoDB heartbeat suite (`tests/test_restart_recovery_mongo.py`) in the final
  release-candidate run: passed in the RC campaign (2026-12-03).
- [ ] Production note: the first restart after deploying the heartbeat counts its downtime once (no previous
  heartbeat yet); schedule it when no match is running, or accept it.

## 6A. Ten-participant voice test results (2026-12-03)

**Setup.**
- An isolated local harness on the owner's PC:
  - its own backend on 127.0.0.1:8001 with a local replica-set database (`voicetest_*`);
  - frontend ports 3001/3002;
  - a test-only Clerk stand-in that cannot authenticate against the normal or production backend.
- The real frontend and the unchanged WebRTC code.
- Participants:
  - one real Android phone (Chrome, Wi-Fi, signed in to the harness);
  - nine headless Chrome participants on the PC, each playing a speech recording as its microphone;
  - the two administrators joined muted, as designed.
- WebRTC statistics from `getStats()` every 5 s. Phone battery, temperature, thermal status and Chrome
  CPU over adb every 30 s. PC CPU and memory every 5 s.
- All harness files and results stayed outside the repository. No production system, no Clerk account and
  no repository code were changed.

**Results (measured).**

| | Baseline: 4 in voice, phone as a player | Dehla Pakad full: 10 in voice (4 players, 4 spectators, 2 administrators) |
|---|---|---|
| Duration | 10 min | **6.4 min** (planned 30 min; stopped early at the owner's request) |
| Connected | all; phone 3/3 peers | all 10; phone 9/9, each automated participant 9/9 |
| Packet loss | phone 0.0 %, automated 0.02 % | 0.0 % for every listener |
| Jitter mean / p95 | phone 1.7 / 3 ms, automated 3.8 / 12 ms | phone 5.4 / 12 ms, automated 1.5–2.6 / 10 ms |
| Concealed audio | phone 0.0 %, automated 0.11 % | phone 0.09 %, automated ≤ 0.01 % |
| Round-trip time | phone 11 ms | phone 12.4 ms, automated 1–4 ms |
| Real audio received | yes, everywhere; the owner heard all three voices | yes, everywhere; owner: "working fine" |
| Voice disconnections | none | none (at most one non-connected sample per participant, during joining) |
| Phone Chrome CPU (% of one core) | mean 166, max 274 | mean 177, max 230 |
| Phone battery temperature | 24.4 → 27.8 °C | 27.9 → 29.6 °C, still rising slowly at the stop |
| Phone thermal status (Android) | 0 (none) | 0 (none) |
| PC CPU (the nine participants' host) | mean 14 % | mean 29 %, max 38 % |
| PC free memory, minimum | 703 MB | 927 MB; no overload |

**Unverified: not performed or not measurable, not passed. Moved to post-release monitoring by the owner's
decision (2026-12-03).**

- [ ] Battery drain: the phone was at 8–9 % and charging over USB, so the figures are invalid.
- [ ] Long-session heat: the 30-minute run was cut to 6.4 minutes, and the temperature had not levelled
  off.
- [ ] Bidding at full capacity (6 players + 2 spectators + 2 administrators), 15 minutes.
- [ ] Brief disconnect/reconnect during a full channel.
- [ ] iPhone / Safari (no device).
- [ ] Mobile data and the production TURN relay (Wi-Fi only; the separate production TURN connectivity
  check stays open).
- [ ] An administrator's voice checked by hand on a real phone (administrators were automated only).

**Defect found: voice signalling rate limit (not fixed in v1.2.0; separate post-release fix).**
- `backend/voice.py` allows 100 signalling messages per user per 10 s.
- A desktop participant with many network adapters (VPN, WSL, Hyper-V, Docker) joining a full channel
  sent about 12–15 ICE candidates per peer to nine peers. The server dropped candidates and once a
  `voice_answer` (`"rejection_reason":"rate_limit_exceeded"`).
- That pair never connected and did not recover: there is no ICE restart or renegotiation.
- Phones stayed under the limit (0 rejections). The harness avoided it for later runs by passing only
  Wi-Fi candidates to its automated participants.
- v1.1.0 has the same limit at 6 participants.
- Details and fix options: `docs/release-readiness-v1.2.0.md`, section 3A.

### Reconciliation of the outstanding manual financial and security checks (2026-12-03)

None of these was performed manually on the release candidate, and none is marked passed. Each has
automated coverage. v1.2.0 is deployed with the related controls switched off, so each check gates the
**enabling** of its control (a separate approval), not the deploy itself.

| Check | Area | Status | Required before |
|---|---|---|---|
| Coin refund on the release candidate: cancel a coin table in Dehla Pakad and in Bidding, each entry refunded once, no fee, "Refunded" only after verification (section 4) | Financial | **Open, not performed on the RC.** An administrative cancellation with refund was confirmed by the owner locally on 2026-12-03 during Phase 1 (section 4) | `ADMIN_CANCEL_ENABLED=true` |
| Cancel a paused coin match: refunded once (section 5B) | Financial | **Deferred, not passed** | `ADMIN_CANCEL_ENABLED=true` together with `MATCH_PAUSE_ENABLED=true` |
| Production Clerk tokens carry `fva` (section 2) | Security | **Open**; a read-only preflight in `docs/deployment-plan-v1.2.0.md` | The deploy, for role changes and admin voice even in legacy mode (readiness report section 3B); `SUPER_ADMIN_USER_ID` |
| Real-Clerk re-verification for a role change, with and without a second factor; cancelling changes nothing (sections 2, 4) | Security | **Open** (re-verification itself passed manually for a match cancellation, section 4) | `SUPER_ADMIN_USER_ID` |
| Role changes end the target's privileged sessions (section 2) | Security | **Open** | `SUPER_ADMIN_USER_ID` |
| Seated administrator cannot inspect, spectate or show cards for their own match (section 5) | Security | **Open** (the pause refusal was observed in passing, section 5B) | Recommended before relying on administrative supervision in production |
| Private room with spectators off: administrators can watch, ordinary spectators cannot (section 5) | Security | **Open** | Same |
| Moderator: no Show private cards, direct request refused 403 (section 5) | Security | **Open** | Same |
| Cards cleared on reconnect, another match, leaving, match end or role removal (section 5) | Security | **Open** | Same |
| Supervision and pause audit records, no card in any record (sections 5, 5B) | Security | **Open / deferred, not passed** | Same; pause records before `MATCH_PAUSE_ENABLED=true` |
| Pause refusals for other roles and the seated administrator (section 5B) | Security | **Deferred, not passed** | `MATCH_PAUSE_ENABLED=true` |
| Rollback guards installed and verified on production (sections 3, 5B) | Deployment safety | **Open** (production step) | Persistent maintenance, `ADMIN_CANCEL_ENABLED`, `MATCH_PAUSE_ENABLED` |

Skipped automated test: `test_settlement_mongo.py` primary step-down (opt-in, `SETTLEMENT_TEST_STEP_DOWN=1`)
was skipped in every real-MongoDB run, including the RC campaign; it is not counted as passed.

