# Maintenance, live matches and administrative cancellation (v1.2.0)

Code: `backend/maintenance.py` (state), `backend/server.py` (entry points, endpoints, worker),
`backend/game_service.py` (`admin_cancel`), `backend/settlement.py` (`admin_void`),
`backend/maintenance_recovery.py` (server console), `deploy/scripts/release_compat.py` (rollback guard),
`backend/match_pause.py` (pausing matches).
Admin pages: Admin > Maintenance, Admin > Live matches.

## Maintenance and the restart drain are separate

| | Persistent maintenance | Restart drain |
|---|---|---|
| Set by | an administrator (or the server console) | `deploy.sh` / `rollback.sh` |
| Stored | MongoDB, `admin_state` `<env>:maintenance` | backend memory only |
| Ends | only when reopened | by itself (at most 10 minutes) or at the restart |
| Players see | "New matches are paused for maintenance: <reason>" | "The server is restarting for an update…" |

Neither changes the other: reopening maintenance leaves a drain running, and a drain ending never reopens
maintenance (the re-matching it runs checks maintenance first). While either is in force no new match can
begin; maintenance's reason is shown first.

## States

- **Operational**: everything open.
- **Scheduled**: players see a countdown. From `starts_at` it counts as active everywhere at once, whether
  or not the background task (every 2 seconds) has stored that yet.
- **Active**: no new room, join, bot, matchmaking queue, public table or match start. When it begins, the
  queues are emptied and unstarted public lobbies closed (no coins are held there), and every player is told.

In the default `drain` mode, matches already in progress continue to their normal end: moves, timers,
reconnection, spectating, voice and settlement are not touched. In `pause` mode they are frozen instead
("Pausing matches" below). Admin > Maintenance also shows **Draining** (active, matches still running) and
**Ready** (active, and no active or starting match, queued player or pending settlement: safe to deploy).

The expected end is shown to players only; nothing reopens by itself.

Every change is a compare-and-set on a revision number (two administrators cannot overwrite each other) and
is audited first (`maintenance_change_requested`, then `maintenance_scheduled` / `_activated` / `_updated`
/ `_reopened` / `_schedule_cancelled`; `maintenance_started` when a schedule begins). If the audit record
cannot be written, nothing changes. Changing it needs `admin:maintenance:manage` (Super Admin, Platform
Admin); every staff role can view it.

### Races and failures

- A start first stores its room claim, then checks: the activation flag in this process (set before an
  activation is written) and the stored document itself. A start that passes had stored its claim before
  the activation began, so it is one of the matches in progress. Entries are taken only after this check.
- Until the state has been read once after startup, or whenever a start cannot read it, new matches are
  refused (fail closed). Running matches are never affected.
- A change whose write cannot be confirmed is read back before new matches are let through again.

## Server-console recovery

For when nobody can use Admin > Maintenance. It talks to MongoDB directly (the backend picks the change up
within 2 seconds, and starts read it themselves), so it works with the backend stopped too.

```bash
cd /opt/dehla-pakad/current/backend
sudo -u dehla ../venv/bin/python maintenance_recovery.py /opt/dehla-pakad/shared/backend.env status
sudo -u dehla ../venv/bin/python maintenance_recovery.py /opt/dehla-pakad/shared/backend.env reopen            # dry run
sudo -u dehla ../venv/bin/python maintenance_recovery.py /opt/dehla-pakad/shared/backend.env reopen --apply    # asks for the environment name
sudo -u dehla ../venv/bin/python maintenance_recovery.py /opt/dehla-pakad/shared/backend.env activate --reason "Emergency fix" --apply
```

Authorization does not come from being on the server's network. The tool refuses unless the environment file
is private (`chmod 600`), it runs as that file's owner (the service user) or root, and a person types the
confirmation at a terminal. Records are audited first with `source: server_console` and the operating-system
account (`operator`). Nothing secret is printed.

## Live matches

Admin > Live matches lists every match in progress in both games (players and their connection, score,
round, phase, whose turn, running time, time since the last action, spectators, stake). Hidden cards are
never sent to this page. Filters: game, coin tables, no action for 5 minutes or more. A Cancellations tab
lists every administrative cancellation with its refund status.

## Pausing matches (v1.2.0 Phase 2B)

Code: `backend/match_pause.py` (pause data and views), `backend/game_service.py` (`pause_hold`,
`release_hold`, the resume countdown), `backend/server.py` (endpoints and the maintenance pause pass).

A paused match stays `active`; it gains a `pause` field holding who paused it (**holds**: `admin` and/or
`maintenance`), when, and the time each clock had left (`frozen`). While it is paused (and during the
resume countdown) the server refuses every game action (`match_paused`), and no turn timer, grace period,
deal confirmation wait, bot or next round moves. Cards, scores, rewards and settlement are not touched;
reconnection, spectating, chat and voice keep working. Players see the reason, whether an administrator
or maintenance paused it (never a name) and the turn time left. They cannot use Exit Match or Forfeit
while paused (disconnecting and reconnecting still work).

- **Holds are independent.** Pause by an administrator and pause for maintenance are separate holds.
  Removing one never resumes a match while the other remains.
- **The remaining time is captured once**, when the first hold is placed. A repeated pause, or a second
  hold, never changes it. Anything already due when the pause arrives (an expired turn) is applied first.
- **Resume**: removing the last hold starts a server-controlled 3-second countdown (`resume_at`, a server
  time every device shows with its clock offset). Then every clock restarts with exactly the time it had
  left. A repeated resume never restarts or extends the countdown or the clocks.
- **Stored first.** A pause is stored with a compare-and-set on the match (its sequence number and the
  pause revision). If it cannot be stored, the match is frozen on this server anyway (fail closed) and the
  write is retried every 2 seconds. A resume that cannot be stored leaves the match paused.
- **Restarts.** After a backend restart a paused match loads paused; one that was counting down starts a
  fresh 3-second countdown with the same remaining time. Moves and match ends stored by any other copy of
  the match require `pause: null` in the database, so a stale copy can never move or end a paused match.
- **Held at startup until the maintenance state is known.** Every match loaded when the backend starts is
  held in memory (never stored) with the clock it had when the previous backend stopped (see "Restart
  recovery" below): no action, timer, bot, deal wait, next round or resume countdown runs. Players see "Held while the server starts up". Only after the stored maintenance
  state has been read and applied does it continue: in drain mode with exactly the time it had at load (the
  restored clock is stored first; if that write fails it stays held and is retried), in pause mode once its
  maintenance hold is placed. A stored administrator's pause is never removed by this; a stored countdown
  starts again. If the maintenance state cannot be read, the matches stay held until it can be (read every
  2 seconds). Admin > Maintenance shows "Starting up: N matches are held…". After startup, a failed read
  keeps the last state read (it was established), as before.

### Restart recovery: downtime never counts against a timer (server heartbeat)

Stored deadlines are wall-clock times, so without this a restart's downtime was taken from the player's turn
(found in manual step 4a: after a restart the table went straight to the "Auto" grace period). Now:

- **One shared heartbeat document** per environment in `admin_state` (`_id: "<env>:heartbeat"`), never one
  per match: `boot_id`, `started_at`, `alive_at`, `stopped_at`, `carry`, `interval`. The running backend
  stores `alive_at` every 2 seconds, only while it owns the document (conditional on its `boot_id`).
- **Graceful shutdown**: every match is held first (no move, timer or bot after that point), then
  `stopped_at` is stored.
- **Startup**: the previous document is read **before** this backend writes its own. The previous backend
  stopped at `stopped_at` (graceful, exact) or, after a crash, at its last `alive_at` plus one interval (the
  latest it could have stopped). Each match held at startup has its remaining time measured from that moment
  (or from its own later stored activity, `updated_at` / `clock_at`), not from now. Matches stay held until
  the previous document has been read (retried every 2 seconds).
- **Idempotent**: while matches are still held after a restart, the new document carries, for each of them,
  the moment it is measured from, so a crash during recovery measures it from the same moment again. A match
  whose restored clock was stored gets `clock_at`; a carried moment never applies to a match stored after
  it, and a later restart never measures from before `clock_at`. Repeated restarts never extend a timer.
- **Bounds**: every recovered clock is between 0 and its full length (turn: the match's turn time; grace
  5 s; deal confirmation 12 s; next round 11.5 s). Covers normal turns, grace periods, bidding, trump
  selection, the deal, Koth and Grand Slam decisions and the pause between rounds, in both games.
- **Pauses are kept**: a stored administrator's or maintenance pause keeps its own frozen time; a resume
  countdown starts again with the same time (and `clock_at` is stored when it ends).
- **Shutdown freeze cannot be undone**: the shutdown handler first marks the service as halting, then
  cancels and awaits the maintenance worker, any running pause pass and the heartbeat worker, and only then
  holds every match and stores `stopped_at`. A shutdown hold is never released (not by a pause pass, a
  player reconnecting or a resume countdown ending), and its clock is measured at the freeze itself, never
  from an earlier restart's reference. (Found in manual step 4a: a pause pass 38 ms after `stopped_at`
  released the hold and stored a full turn: 8 s extra.)
- **Reconnection hold** (both games): after a restart the match stays held, with its exact remaining time,
  until a human player whose clock is running has reconnected and received the match state (the server
  sent it a `game_state` in reply to `sync_game`). Then the usual synchronised 3-second resume countdown
  runs and the clock continues. Who is waited for: the player on turn (or selecting trump, bidding, calling
  trump); for Koth and Grand Slam decisions either teammate; during the deal confirmation every human
  player. A bot's turn and the pause between rounds do not wait. At the latest 30 seconds after the backend
  is ready (startup complete) the match continues anyway. Repeated connections, disconnections and
  duplicate acknowledgements never extend the wait; only a seated human's own connection counts (not a
  spectator, another match's player, a bot or a stranger). An administrator's or maintenance pause placed
  or stored meanwhile is kept and resumed as usual. While the maintenance state is not yet known, or is
  pause mode, nothing is released. A crash during the wait (the heartbeat still carries the match's
  reference) or during the countdown (the stored pause keeps the frozen time) changes nothing. The table
  says "The server restarted. Waiting for … to reconnect" during the wait. (Found in manual step 4a:
  the clock resumed 10 s before the browser had reconnected.)
- **Faster reconnection**: the browser reconnects after 0.5 s, 1 s, then every 2 s (was up to 8 s), one
  attempt at a time, with one sign-in token request per attempt. While disconnected the table shows
  "Reconnecting to server…", hides the countdown and accepts no move until the new match state arrives.
- **No change while the server runs**: timeouts and their defaults are exactly as before. An ordinary
  disconnection (the backend keeps running) never holds a match.

Database overhead: one small update of one document every 2 seconds (about 43,000 a day, a few hundred bytes
each, no new index); one read and one write at startup; one write at shutdown; a `clock_at` field written
with the match's restored clock (startup) and at the end of a resume (already a write).

Limitations:

- After a crash (no graceful shutdown) a player may lose up to 2 seconds (one interval); never gains.
- If heartbeat writes keep failing while play continues, the last stored beat is older than the real stop:
  a restart then credits more than the downtime, bounded by the match's own last stored activity
  (`updated_at` / `clock_at`) and by the clock's full length. Failures are logged (first and 30th).
- A missing, unreadable-as-time, future or stale (over 7 days) record gives no credit: the downtime counts,
  as before. In particular the **first** restart after deploying this change counts its downtime (no
  previous heartbeat exists yet); every restart after that is credited.
- The reconnection hold waits at most 30 seconds after startup: a player who reconnects later finds the
  clock running from the end of that wait (plus the 3-second countdown), exactly as before this change.
  Players whose clock is not running (not on turn) are not waited for.
- During a restart other players see the match held for up to 30 seconds plus the countdown.
- Only one backend process per environment (the existing single-worker architecture). A second process
  would replace the document; the first then stops owning it and logs a warning.

### One match (Admin > Live matches)

Pause and Resume need `admin:matches:pause` (Super Admin and Platform Admin only), a reason of 10 to 300
characters (players see a pause reason), the room code typed exactly, and a recent sign-in. An
administrator seated in the match cannot pause or resume it. Every request is audited first
(`match_pause_requested` / `match_resume_requested`; if that record cannot be written, nothing changes,
HTTP 503), then `match_paused` / `match_resumed` or `match_pause_not_applied` / `match_resume_not_applied`.

A pause is reported done only once it is stored on the match:

| Result | Meaning | Live matches badge |
|---|---|---|
| `paused` (200) | the hold is stored on the match | Paused · administrator |
| `pending` (202, audited `match_pause_pending`) | frozen on this server, the write is not confirmed; retried | Pause pending · not saved yet |
| (requested) | the stored request is not applied to the match yet; retried | Pause requested · not applied yet |
| `pause_failed` (409) | the match ended or changed first; nothing paused | (error message) |
| 503 | the request could not be stored; nothing changed | (error message) |

The request itself is stored before the match is paused (`match_pause_requests`, status `pending`). It is
applied again every 2 seconds and at every startup until the match's pause is stored (`applied`), so a pause
whose write was not confirmed and a crash before the retry never make it disappear: after the restart the
match is held (see above), the request pauses it again, and `match_paused` is audited with
`source: retry`. Resume first withdraws pending requests (`withdrawn`; if that cannot be stored, nothing
changes), so a request never pauses a match again after it was resumed. Requests for a match that ended
become `abandoned`.

A paused match can always be resumed or cancelled (`admin_void`, section below), whatever the feature flag.

### Every match (maintenance in pause mode)

Maintenance has a **mode**: `drain` (default; running matches finish) or `pause` (running matches are
frozen). Choose it when scheduling or starting maintenance, or use **Pause all matches** while maintenance
is active. New matches are blocked before the first match is paused, and a match that was already
starting is paused as soon as it is created. **Resume all matches** removes the maintenance holds only
(matches an administrator paused stay paused) and sets the mode back to drain; matchmaking stays closed
until reopened. Reopening also removes the maintenance holds, and only those: a match an administrator
paused stays paused. A maintenance hold that cannot be removed stays (the match stays paused, reported as
failed) and is removed by the next pass, every 2 seconds, so no maintenance hold is left behind; a backend
that was down while maintenance was reopened removes them when it starts.

The desired mode is stored in the maintenance document, so a pass interrupted by a restart continues. The
page shows the progress (paused, pending, failed) and reports "all paused" only once every running match
is confirmed stored as paused; failed ones are retried. A pass started for an older state never applies
once the mode has changed. An unknown stored mode counts as pause, and while the maintenance state cannot
be read no hold is placed or removed.

### Feature flag

`MATCH_PAUSE_ENABLED=true` and the release guard file `backend/release_guards/paused_matches.txt` are both
needed to place a **new** pause (one match, Pause all, or pause mode). Resume, Resume all and cancellation
never depend on them. Switching the flag off does **not** resume anything. Keep it off in production until
the rollback guards are installed and verified (`docs/release-checklist-v1.2.0.md`, section 3).

### Deployment

A paused match still counts as active: `deployment_readiness` and `deploy/scripts/active_matches.py` report
it (`paused_matches=` separately) and a deployment waits for it like any running match. Being paused never
makes a match safe to deploy over; resume it (and let it finish) or cancel it first.

## Administrative cancellation (`admin_void`)

Who: `admin:matches:cancel` (Super Admin, Platform Admin), with a sign-in confirmed in the last 10 minutes,
a reason of at least 10 characters (players see it) and the room code typed exactly. Off unless
`ADMIN_CANCEL_ENABLED=true` **and** the release has `backend/release_guards/admin_void_settlement.txt`.

What happens, in both games:

1. `match_cancel_requested` is audited. If that fails, nothing changes. A crash after it changes nothing
   either: the match is only cancelled by step 2.
2. Under the match's lock (after any move, timeout, bot turn, exit or deal confirmation in progress), the
   final state (`status: cancelled`, `cancel_kind: admin`, the administrator, the reason, the time) and the
   settlement plan are stored in **one update**, only while the stored match is still active and unchanged.
   If it ended another way first (last card, exit, timeout, another process), the administrator gets 409 and
   nothing else changes. Nothing changes in memory before this update succeeds.
3. The match is retired (timers and bot tasks stopped, players free), voice is closed, spectators get the
   final view, and players get `match_cancelled` with the reason.
4. The settlement runs now and, after any crash, again until verified:
   - **Coins**: first the whole table is checked: every player's entry deduction must be proven for this
     match and nobody may have another outcome. Otherwise the settlement goes to **needs review** and no
     refund starts. Then each person gets exactly their entry back (no fee, no forfeit); each refund is
     idempotent, so a retry never pays twice.
   - **Rewards**: round wins and medals of rounds completed before the cancellation are kept (applied again
     idempotently); the unfinished round counts for nothing.
   - **Nothing counted**: no competitive history row, no wins, losses, games played, XP, streaks,
     achievements, rankings or new medals.
   - **Cancellation history**: one informational row per match in `cancelled_matches` (unique per match),
     shown in each human player's own History as "Cancelled by Administrator" with the reason, date, game,
     entry and refund status. It is never read by statistics, rankings or achievements.
   - The room is closed (`cancelled`).
   - Everything is read back; only then is the settlement `complete`.
5. `match_cancelled` is audited with the refund summary.

Refund status shown to players and administrators: **Refund pending** until the settlement is verified
complete, **Refunded** only then, **Under review** when it needs a person.

## Rollback

See `deploy/README.md`, section 10. In short: no rollback to a release older than v1.2.0 while maintenance
is active or scheduled, nor while any match is paused (or maintenance is in pause mode), nor once any
administrative cancellation exists; the service guards
(`deploy/systemd/release-guard.conf`, `admin-void-guard.conf`) must be installed and verified before
`ADMIN_CANCEL_ENABLED=true` or `MATCH_PAUSE_ENABLED=true` is set in production and before persistent
maintenance is used there
(`docs/release-checklist-v1.2.0.md`, section 3).
