# Phase 2B: persistent match pause and resume (approved plan, implemented locally)

Status (2026-12-04): committed in v1.2.0 (`afeecdd`), live since the v1.2.0 deployment on 2026-12-03, with
`MATCH_PAUSE_ENABLED=true` in production; carried forward unchanged in v1.2.1. The operating
guide is `docs/admin-maintenance.md`, "Pausing matches". Nothing here changes either game's rules: the engines
(`engine.py`, `game_types/bidding/engine.py`) are not touched. A pause only stops the clock and the
server-side drivers around them.

## 1. What exists today (inspected)

| Area | Where | Relevant facts |
| --- | --- | --- |
| Live matches | `GameService.games` (memory) + `games` collection | Every change is stored under the per-match lock (`_locked`); `status: "active"` until a final result is stored with its settlement plan (`_commit_end`). |
| Clocks | `game_service.py` | Four wall-clock deadlines, all stored on the game: `turn_deadline`, `turn_grace_deadline`, `deal_deadline` (waiting for the deal animation), `next_round_at` (pause between rounds). The engines hold no clock. |
| Drivers that move a match without a player | `_wait_for_turn_deadline` / `_timeout_turn_locked` (auto-play, default trump, Koth/Grand Slam decline, bidding defaults), `_run_bots`, `_next_round_later`, `confirm_deal` → `_start_first_turn` | Each one takes the per-match lock and checks a token, so they never run twice. |
| Repairs that would silently restart a clock | `_ensure_turn_deadline` (called from `get()`, `_handle`, `_run_bots`, `_load`, `_resync`) | If a deadline is missing it **assigns a fresh one**. A paused match must be excluded, or the first reconnect would resume it. |
| Restart | `load_active` → `_load` | Loads `status: "active"`, repairs deadlines, schedules timers, kicks bots, re-applies stored results (idempotent). |
| Ending a match | `cancel` (player exit), `admin_cancel` (admin void), `_persist_completed_game` | Conditional on `status: "active"` and the saved `state.seq`; settlement runs from the stored plan. |
| Maintenance | `maintenance.py`, `server.py` `change_maintenance`, `maintenance_worker` | One `admin_state` document, compare-and-set on `rev`; states operational / scheduled / active; never stops a running match ("drain"). |
| Rollback guards | `deploy/scripts/release_compat.py`, `backend/release_guards/*.txt`, systemd `release-guard.conf` | An older release without a guard file is refused while the database holds something it would mishandle (exit 6). |
| Deploy check | `deploy/scripts/active_matches.py` | Counts `status: "active"` games as in progress: deploy waits for them. |
| Admin cancellation | `POST /admin/matches/{id}/cancel` | Permission `admin:matches:cancel`, reason, room-code confirmation, `require_recent_auth`, audit first, flag `ADMIN_CANCEL_ENABLED` + guard file. Phase 2B copies this pattern. |

## 2. Data model (MongoDB, the `games` document)

`status` stays `"active"` (every existing query, settlement condition, busy check, voice and spectator check keeps
working). One new field:

```js
pause: {
  holds: {                       // the match is paused while at least one hold exists
    admin:       { reason, by: {user_id, username}, at, request_id },   // individual pause
    maintenance: { reason, at, maintenance_rev }                        // global pause (maintenance)
  },
  paused_at: "<iso>",            // when the first hold was placed
  frozen: {                      // remaining time, in milliseconds, captured once when the clock stopped
    phase: "normal" | "grace" | "dealing" | "round_over" | null,
    turn_ms, grace_ms, deal_ms, next_round_ms
  },
  rev: <int>                     // compare-and-set for pause changes (never state.seq: see 4.3)
}
```

While paused, `turn_deadline`, `turn_grace_deadline`, `deal_deadline` and `next_round_at` are stored as `null`
(the remaining time lives only in `pause.frozen`). `turn_id` is kept, so the same turn continues afterwards.

Two kinds of hold make the distinction you asked for: reopening maintenance removes only `holds.maintenance`;
a match that also has `holds.admin` stays paused until it is resumed individually. Resuming individually during a
maintenance pause removes only `holds.admin`; the match stays paused by maintenance.

## 3. Behaviour while paused (server-side)

- `_handle` (every `game_action`): refused under the lock with `{"type": "error", "code": "match_paused"}`.
  Nothing is applied, nothing is logged as a move.
- `_ensure_turn_deadline`, `_schedule_turn_timeout`, `_timeout_turn_locked`, `_advance_turn_timer_locked`:
  return at once for a paused match (no repair, no timer, no auto-play, no default decision).
- `_run_bots`: re-checks under the lock and stops; `kick_bots` does nothing. Resume kicks them again.
- `_next_round_later`: does not deal the next round (its token no longer matches; it also checks the pause).
- `confirm_deal`: confirmations are recorded (memory, as today) but the first turn never starts while paused;
  on resume, if every human seat has confirmed, the turn starts at once, otherwise the frozen safety limit runs.
- Trump selection, bidding, Koth, Grand Slam and Hath Band: all are `game_action`s or timer defaults, so they are
  covered by the two points above; no engine change.
- Reconnection: `sync_game` / `get()` return the paused view (no repair). Voice and spectating are unchanged
  (they check `status: "active"` and seats, which a pause does not change).
- Administrative cancellation of a paused match: allowed. `admin_cancel` works on the state as it is;
  `_commit_end` also clears `pause`. Settlement and refunds are exactly as today.
- Player Exit Match during a pause: **open decision** (section 10, question 2).

## 4. Pause and resume (individual)

### 4.1 Endpoints (feature flag + guard, like cancellation)

- `POST /admin/matches/{id}/pause` and `POST /admin/matches/{id}/resume`, body `{reason, confirm_code}`.
- Permission `admin:matches:pause` (new, added to `ALL_STAFF_PERMISSIONS`, so Super Admin and Platform Admin
  only; see question 1). Reason 10–500 characters, the room code typed to confirm, `require_recent_auth` (Clerk),
  a seated administrator is refused (same rule as supervision).
- Enabled only when `MATCH_PAUSE_ENABLED=true` **and** `release_guards/paused_matches.txt` exists.
- Audit first (`match_pause_requested` / `match_resume_requested`); if that record cannot be written nothing
  changes (503). Then `match_paused` / `match_resumed`, or `match_pause_not_applied` with the reason.

### 4.2 Pause, under the per-match lock

1. Not active, or already holding `admin` → `not_active` / `already_paused` (idempotent, nothing written).
2. Process anything already due first (`_advance_turn_timer_locked`), so a deadline that expired before the
   pause is applied normally and remaining time is never negative.
3. If this is the first hold: capture `frozen` = each deadline minus now (milliseconds, ≥ 0).
4. One conditional update: `{id, status: "active", settlement: absent, state.seq: saved_seq, pause.rev: <read>}`
   → `$set pause…, deadlines: null`. No match → `SaveConflict` path (reload, report `conflict`).
5. Only after it is stored: cancel the timer task, bot task and next-round task in memory; broadcast.

### 4.3 Why `state.seq` is not changed

`turn_id` is built from `state.seq`; bumping it would make the resumed turn a "new" turn and restart its full
time. The pause has its own `pause.rev` for compare-and-set.

### 4.4 Resume, under the per-match lock

1. No such hold → `not_paused` (idempotent). Other hold still present → remove this one only, stay paused.
2. Last hold removed: new deadlines = now + frozen time, exactly (downtime and pause time are never counted).
   For grace: `turn_grace_deadline = now + grace_ms`, `turn_deadline = turn_grace_deadline − TURN_GRACE_SECONDS`
   (keeps the existing repair rule consistent). Dealing: `deal_deadline = now + deal_ms`. Round over:
   `next_round_at = now + next_round_ms`.
3. Conditional update as in 4.2, `$unset pause`; then schedule the timer / next round, kick bots, broadcast.
   Players continue without refreshing (the broadcast carries the new deadlines).

## 5. Maintenance: drain or pause

- `maintenance` document gets `mode: "drain" | "pause"` (missing = `drain`, today's behaviour, unchanged).
- Admin > Maintenance: Start / Schedule choose the mode. While active, **Pause all matches** switches the mode
  to `pause`, **Resume all matches** switches it back to `drain` (new matches stay blocked). Reopen = operational
  and resumes maintenance-paused matches. All are compare-and-set on `rev`, permission
  `admin:maintenance:manage`, reason, confirmation, `require_recent_auth`.
- Applying the mode is a reconcile loop (in `maintenance_worker`, every few seconds, and right after a change):
  while the effective state is active + pause, every loaded active match must hold `maintenance`; otherwise none
  may. Each match is changed under its own lock with the steps of section 4 (so it is idempotent and safe to
  repeat after a crash or a restart). Matches that cannot be changed are retried and reported.
- Audit: `maintenance_pause_all_requested`, then one summary record `maintenance_matches_paused` /
  `_resumed` with the affected match ids, counts and failures (no cards, no player data beyond ids).
- Not atomic across matches (each match is its own document). The admin page shows "Pausing… 7 of 9" until the
  loop has reached every match.

## 6. Player and admin experience (frontend)

- `view_for` / `spectator_view` add `paused: {reason, source: "administrator" | "maintenance", since,
  frozen_seconds}`; deadlines are `null`, so the existing timers disappear; the frozen time is shown instead.
- New `PausedOverlay` (shared by `GameTable`, `BiddingTable`, `SpectatorView`): "Match paused", the reason,
  "by an administrator" or "for maintenance" (never a name), cards and scores stay visible behind it; all play,
  bid, trump, Koth / Grand Slam controls disabled; voice panel stays usable.
- Admin > Live matches: a Paused badge (individual / maintenance, since, reason), Pause / Resume buttons with
  the reason + room-code dialog and Clerk re-verification (`useVerifiedRequest`, as for cancellation); Cancel
  stays available on paused matches. Inspection page shows the pause.
- Admin > Maintenance: the mode choice and the Pause all / Resume all controls with progress.

## 7. Restart, deployment and rollback safety

- **Restart**: `_load` keeps a paused match paused: no deadline repair, no timer, no bots, no next round;
  `_apply_results` still runs (idempotent). Remaining time is in `pause.frozen`, so downtime is never counted.
- **Rollback**: an older release does not know `pause`; with deadlines `null` its repair would give the turn a
  full new clock and silently resume. So:
  - new guard file `backend/release_guards/paused_matches.txt`;
  - `release_compat.py` refuses a release without it (exit 6) while any active match has `pause` **or**
    maintenance `mode` is `pause`; a release with every guard file is still always allowed;
  - the systemd `ExecStartPre` already runs that check, so reboots and hand-made switches are covered once the
    production guards of checklist section 3 are installed. `MATCH_PAUSE_ENABLED` stays off in production
    until then (checklist item).
- **Deployment**: `active_matches.py` keeps counting paused matches as in progress (deploy still waits), and
  prints them separately. Paused matches are **not** treated as deployment-safe in v1.2.0. A later, separately
  approved change could allow a deploy when every remaining match is paused and the new release carries the
  guard, after a restart rehearsal on the local replica set passes.

## 8. Races (all decided by the per-match lock and conditional updates)

| Race | Outcome |
| --- | --- |
| Pause vs card play / bid / decision | Whichever takes the lock first. A move after the pause is refused (`match_paused`). |
| Pause vs timer expiry | The pause applies anything already due first; a timer task that wakes afterwards finds the match paused and does nothing. |
| Pause vs bot action | Bot re-checks under the lock and stops. |
| Pause vs match / round completion | A finished match → `not_active`; a round result already stored is kept and its next round waits. |
| Pause vs admin cancel / settlement | Cancel wins whenever it runs; settlement is untouched by pause. |
| Double click, two admins, retry | Holds are idempotent; `pause.rev` compare-and-set; the second request gets `already_paused` / `not_paused`. |
| Resume vs maintenance reconcile | Both under the same lock; holds are independent, so the result is the same in any order. |
| Crash between audit and update | Nothing changed (the update is one document write); the audit shows `requested` without `paused`. |

## 9. Tests (focused; both games)

Backend (`tests/test_match_pause.py`, plus real-MongoDB `tests/test_match_pause_mongo.py`):
- pause/resume in every phase: Dehla Pakad trump selection, dealing wait, playing (normal and grace), Koth
  decision, Grand Slam decision, round over; Bidding bidding, trump choice, playing, Hath Band;
- actions refused while paused; no auto-play, default decision, bot move or next round, with the fake clock
  advanced far past every deadline; resumed remaining time exact (to the millisecond with the fake clock);
- restart while paused (new `GameService` over the same database) stays paused, then resumes with the same
  remaining time; restart after resume;
- idempotency and the two hold kinds (maintenance reopen leaves an individual pause);
- races with `asyncio` interleavings (pause vs play, timer, bot, completion, admin cancel);
- endpoints: permission, flag, guard file, reason, room code, recent auth, seated administrator, audit-first;
- settlement and stakes: a paused then cancelled stake match refunds once; a paused then resumed match settles
  once, no duplicate round effects or medals;
- `release_compat.py`: refused with a paused match or pause mode for a release without the guard, allowed with it;
- `active_matches.py`: paused matches counted and reported.
Frontend: `PausedOverlay`, disabled controls and timers in both tables and the spectator view, resume without
refresh, Live matches and Maintenance controls.

## 10. Decisions needed before coding

1. **Permission**: pause/resume for Super Admin and Platform Admin only (recommended), or Moderators too?
2. **Player Exit Match while paused**: refuse (recommended: an exit forfeits the team and would decide a frozen
   match), or allow as today?
3. **Remaining time on resume**: exactly as frozen (your requirement), or a short minimum (for example 5 s) so a
   turn paused with 0.3 s left is not auto-played the instant play resumes? Recommended: exact, plus a 3-second
   "Resuming…" countdown shown to everyone before the clock restarts.
4. **Pause all**: only as the maintenance pause mode (recommended, new matches are blocked at the same time), or
   also a separate global pause that leaves matchmaking open?
5. **Reason visibility**: players see the administrator's reason text (as with cancellation) — confirm.
