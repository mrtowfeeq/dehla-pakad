# Multiplayer performance and WebSocket concurrency audit (2026-12-03)

Status (2026-12-04): released as **v1.2.1** (commits e0db947, 55aad54 and 9a8f468) and deployed to production on
2026-12-04. Live validation on production is pending. Built with voice authorization option (b). Sections 1–4
are the original analysis and plan; section 5 records what was implemented, the benchmarks and the test results.

## 1. Summary

Real multiplayer matches freeze because **one slow or vanished connection blocks everyone else**:

- every outbound WebSocket write on the gameplay path is awaited with no time bound;
- some of those writes happen while the per-match lock is held;
- all inbound messages from a client, pings included, are processed one at a time in one loop.

A bot match has only one human connection, so there is nobody else to block. That is why bot matches run
smoothly. CPU and RAM stay low because the process is waiting on network I/O, not computing.

The frequent disconnects follow from the same blocking (inferred, see 3.6). While a player's receive loop is
stuck behind a slow send, the protocol stops reading that client's frames. The keepalive pong is not read,
and Uvicorn closes a healthy connection.

### Environment facts

| Fact | Where |
| --- | --- |
| Uvicorn 0.25.0, websockets 17.4 (legacy protocol), one worker | `backend/requirements.txt`, `deploy/systemd/dehla-pakad.service:24` |
| Keepalive defaults apply: ping every 20 s, 20 s timeout, inbound queue 32 frames, write buffer high-water mark 64 KiB | `uvicorn/config.py:198-201`, `websockets/legacy/protocol.py:169-171` |
| `send()` waits in `drain()` while the write buffer is above 64 KiB | `websockets/legacy/protocol.py:1176` |
| When 32 messages are waiting, the reader stops reading frames, pong frames included | `websockets/legacy/protocol.py:953-957` |
| The client sends an application `ping` every 25 s and has no pong watchdog | `frontend/src/context/AppContext.jsx:194` |
| Nginx timeouts are 3600 s; they are not a factor | `deploy/nginx/dehlapakad.tech.conf:102-104` |
| A player's `game_state` is about 1.9 KB and a spectator view about 1.6 KB. A dead or half-open socket therefore absorbs roughly 40–75 updates before `send_json` blocks; voice presence traffic fills it faster. | measured locally |

## 2. Game action lifecycle (traced)

`server.py:4272` receive loop → `games.handle` (`game_service.py:1112`) → `_handle` (`:1119`):

1. **Lock wait**: `async with self._locked(gid)` (`:1129`). This is a per-match `asyncio.Lock` (`:365`). If the match is marked unsynced, it first re-reads the game from the database under the lock (`:445-446`).
2. **Turn timing**, under the lock: `_ensure_turn_deadline`, then `_persist_turn_timing` (a database write, `:1340`), then `_advance_turn_timer_locked` (`:1399`). That last step may apply timeouts, which means more database writes and event logs.
3. **Rules**: `rules.apply` runs in memory (`:1146`).
4. **Persistence**, under the lock:
   - `_log` inserts into `game_events` (`:2349`);
   - `_after_change` (`:2165`) updates `games` (`:2195`);
   - at round end, `_apply_results` (`:2219`) writes round effects and **awards medals, which sends WebSocket messages** (see 3.2);
   - at match end, `_persist_completed_game` (`:2235`) commits the end, then `settlements.settle` (`:2251`), which writes to the wallet and progression and **sends WebSocket messages**.
5. **Lock released.**
6. **Broadcast**: `await self.broadcast(game)` (`:1173`). `asyncio.gather` runs `hub.send` for every player, plus `broadcast_spectators` (`:816-820`). This is awaited before `handle` returns, so the sender's receive loop waits for it.
7. **Bots**: `kick_bots` (`:1174`).
8. **Reply**: `ws.send_json(reply)` in `server.py:4341`, which is unbounded.

The other entry points follow the same shape: turn timer (`_timeout_turn`, `:1387-1397`), bot loop (`_run_bots`, `:2126-2163`, broadcast at `:2161`), next round (`_next_round_later`, `:2317-2340`), deal confirmation (`:1239-1272`), exit/cancel (`:1462-1505`) and administrator cancellation (`:1513-1550`).

**Database round trips under the per-match lock** on every move: at least 2 (event insert and game update), sometimes 3 (turn timing). At round end there are several more per player (round effects and medals). These keep the lock busy for multiple Atlas round trips, but they wait on the database, not on clients.

## 3. Root causes (evidence)

### 3.1 Unbounded player sends; every caller waits for the slowest socket (primary)

- `Hub.send` (`game_service.py:160-165`) awaits `ws.send_json` for each of the user's sockets **sequentially and without a timeout**.
- `GameService.broadcast` (`:816-820`) gathers these sends. `gather` waits for **all** of them, so the slowest connection sets the time.
- Spectators already have a 5-second bound (`send_within`, `:174-183`). Players do not.
- The callers wait:
  - the acting player's receive loop (`_handle`, `:1173`);
  - the turn-timer task (`:1394`);
  - the bot loop (`:2161`);
  - the next-round timer (`:2339`).

Reproduced by:
- `test_a_stalled_player_socket_does_not_hold_up_another_players_action`: the action never returns;
- `test_a_stalled_player_socket_does_not_hold_up_the_turn_timer`.

### 3.2 WebSocket sends while the per-match lock is held (freezes the whole match)

`_after_change` → `_apply_results` (`game_service.py:2229-2231`) → `medals.award_all` → `hub.send`. The
sends are at `medals.py:288` (medal change) and `medals.py:319` (progression event). All of this runs inside
`async with self._locked(gid)`.

At match end the same happens through `settlements.settle` under the lock (`game_service.py:2251`):
- `settlement.py:543` and `:580` (`level_up`);
- `wallet.py:265` (coin change).

If one player's connection is stalled, the lock is held until that send completes. Every action, timer,
bot turn and the next round of that match waits for it.

Reproduced by `test_no_websocket_send_happens_while_the_match_lock_is_held`: medals are sent to all four
players while the lock is held.

### 3.3 One receive loop for gameplay, voice and heartbeat (amplifier)

`server.py:4272-4347` handles each message to completion before reading the next. That includes:
- voice (`:4281-4287`);
- `ping` (`:4296-4298`), which awaits `voice_service.heartbeat()` before it replies `pong`;
- game actions, with their broadcast;
- spectator joins, with their database writes and audit.

A voice burst or a slow broadcast therefore delays that client's game actions and pings.

### 3.4 Voice: unbounded sends while holding the voice room lock, and database reads per signal

- `_send` (`voice.py:209-214`) is unbounded.
- `_signal` takes the room lock (`:668`) and forwards with `_send` while holding it (`:766`).
- `_broadcast_presence` (`:393-398`), called on every mute and speaking change, gathers sends to all members, also under the room lock.

So one stalled member freezes all signalling and presence in that room. Because voice runs inside each
sender's receive loop, it also freezes those senders' game traffic and pings.

`_authorize_existing` (`voice.py:354-381`) runs for both sender and recipient **for every ICE candidate**.
Each run loads the user and the room from the database, and the game when it is not in memory. In
production, `load_user` (`server.py:420-430`) is a database read plus a restriction check.

Measured: **180 database reads for 45 candidates**. A joining desktop sends about 12–15 candidates to each
of 9 peers (about 135 signals), which is about 540 sequential Atlas round trips. All of them run under the
room lock and in that sender's receive loop.

Reproduced by:
- `test_a_stalled_voice_recipient_does_not_block_other_voice_traffic_in_the_room`;
- `test_a_signaling_burst_is_not_serialized_behind_database_round_trips`.

### 3.5 Heartbeat depends on the voice room lock

`voice_service.heartbeat` (`voice.py:935-948`) sweeps every room for stale members and removes them through
`_remove_member_safely`, which takes each room's lock and sends to members. The `pong` in `server.py:4298`
waits for all of it.

Reproduced by `test_the_heartbeat_reply_does_not_wait_for_a_stalled_voice_room`.

### 3.6 How this becomes disconnects (inferred; needs log confirmation)

1. A client's receive loop is blocked by 3.1, 3.3 or 3.4.
2. The client keeps sending messages: speaking changes, ICE candidates, pings.
3. Once 32 messages are waiting, websockets stops reading that connection (`protocol.py:953-957`).
4. The keepalive pong is never read, so after 20 s the server closes the connection with **1011 "keepalive ping timeout"**.
5. The client reconnects, voice must be rejoined, and the burst starts again.

To confirm in production (read-only):
```
journalctl -u dehla-pakad --since "24 hours ago" --no-pager | grep -ciE "keepalive ping timeout|1011"
```

### 3.7 Reconnection and stale sockets

- **The half-open old socket blocks the new one.** After a network switch, the old socket stays in `Hub.sockets` until the keepalive closes it, which takes up to about 40 s. `Hub.send` writes to a user's sockets one after another, so the new, healthy socket waits behind the old one.
  - Reproduced by `test_a_reconnected_player_gets_updates_while_the_old_socket_is_still_half_open`.
- **Disconnect cleanup order.** On disconnect, the `finally` block (`server.py:4350-4362`) first awaits `voice_service.leave_socket`, which takes the voice room lock and sends. Only after that does it remove the socket from the hub. Meanwhile:
  - the dead socket stays registered;
  - the player is shown as online;
  - broadcasts keep targeting it.
- **Session replacement.** `_close_replaced_socket` / `close_replaced_sessions` (`server.py:460-471`) awaits `send_json` with no bound. A stalled old session delays its own replacement.
- **Spectator revocation.** These send with no bound:
  - `SpectatorHub.revoke` (`:292-296`);
  - `revoke_invited` (`:307-311`);
  - `revoke_admin_user` (`:328-331`);
  - `_end_privileged` (`:1065`), the private-cards "cleared" message.
- **State recovery is authoritative and correct.** `sync_game` returns `view_for` from memory (`server.py:4299-4301`), and `hello` comes first. Every `game_state` is a full snapshot, so a skipped update is repaired by the next one. This makes it safe to merge queued `game_state` messages into the latest one (section 4).

### 3.8 Checked and not a cause

- **Matches do not delay each other.** Locks are per match and nothing blocks the event loop. `test_one_stalled_match_never_delays_another_match` passes.
- **Per-socket ordering is kept today.** Sends to one socket are awaited in turn, so they arrive in order. `test_messages_to_one_socket_keep_their_order_under_concurrent_broadcasts` passes. The fix must keep this property.
- **Nginx, CPU and memory are not the bottleneck.** Bot matches run smoothly on the same server.

## 4. Proposed implementation plan

Exactly one Uvicorn worker. No game-rule, projection or authorization changes. No timeout is reduced.

1. **Per-connection outbox** (new `backend/ws_outbox.py`).
   - One bounded queue and **one writer task per WebSocket**. The task is created at accept and cancelled in the `finally` block, so the number of tasks is bounded by the number of open sockets.
   - Writes to a socket are serialized, so per-socket order is kept.
   - `enqueue()` never waits on the network.
   - Message classes:
     - **state** (`game_state` and the spectator view, by `game_id`): a newer full snapshot replaces an older queued one. Nothing is lost, because each snapshot carries the full authoritative state.
     - **critical**, never dropped:
       - `match_cancelled`, `session_replaced`, `spectator_access_revoked`, `voice_left`, private-cards cleared;
       - medals, wallet, `level_up` and progression events;
       - replies.
     - **voice signal**: kept in order and bounded.
   - **Slow-consumer policy**: if a socket's queue exceeds its limit, or one write does not finish within a per-frame bound, the socket is **closed**. Critical messages are never silently dropped. The client reconnects (it already does for any close except 4409) and `sync_game` returns the authoritative state. The bound is chosen below the current 20 + 20 s keepalive, so a dead socket is cut sooner.
2. **`Hub.send` / `send_many` / `SpectatorHub` / voice `_send` enqueue instead of awaiting the network.**
   - This also removes all WebSocket I/O from the per-match and voice room locks (3.2, 3.4). Medals, wallet and settlement code stay as they are.
   - Private-card and per-seat projections are still built per recipient before they are queued, so visibility is unchanged.
   - `broadcast` returns after enqueueing, so callers (the actor, timers, bots) no longer wait for clients.
3. **Inbound lanes per socket** (`server.py` receive loop). The reader only reads, rate-limits and dispatches into three ordered, bounded lanes:
   - **control**: `ping` replies `pong` at once. The voice `last_seen` update becomes synchronous. Stale-member sweeping moves to one global periodic task.
   - **voice**: `voice_offer`, `voice_answer`, `voice_ice_candidate`, mute and speaking, handled in order.
   - **session/game**: everything else in arrival order, including `voice_join` / `voice_leave` and `spectator_join` / `spectator_leave`, because join depends on spectator membership.

   Each lane is one worker per socket, so there are no unbounded tasks. A lane that is full answers "Slow down", as now.
4. **Voice authorization cost** (needs your decision).
   - Option (a): re-check a member's authorization at most once every few seconds per member, instead of on every candidate. The existing revocation hooks (room close, spectator revoke, account restriction, admin grant end) still remove members immediately.
   - Option (b): keep the per-signal check but cache only the user and room reads, for one second.

   Either option removes about 4 sequential Atlas reads per candidate. Option (a) is the bigger gain; option (b) keeps today's guarantee more closely.
5. **Disconnect cleanup and reconnection.**
   - Remove the socket from the hub (and close its outbox) **before** the voice and spectator cleanup.
   - Make the session-replacement close and spectator revocation go through the outbox, with a bounded close.
   - A new socket of the same user never waits for an old one, because each socket has its own writer.
6. **Metrics.** Structured log lines, with one summary every 60 s rather than per event, plus fields in Admin > System health:
   - event-loop lag: a 0.5 s ticker that measures drift;
   - action processing time and lock wait time (instrumented in `_locked` and `handle`);
   - database latency (a pymongo `CommandListener`: duration per command name);
   - outbound queue depth (current and maximum per socket, top N);
   - enqueue-to-written broadcast latency (p50 / p95 / max);
   - WebSocket close reasons by code: `slow_consumer`, `send_timeout`, `replaced`, keepalive, client.

   No tokens, card data or IP addresses are logged.
7. **Tests.**
   - The 10 tests in `test_ws_concurrency.py`, which must all pass after the fix.
   - New tests:
     - packet loss, simulated with random send delays and occasional stalls;
     - simultaneous reconnection of the same user;
     - finally-cleanup races;
     - a voice burst of 135 signals with realistic database latency;
     - several concurrent matches with one stalled table;
     - critical messages are never dropped, and a slow consumer is closed;
     - private cards never reach a non-recipient's queue.
   - The full existing backend suite.
8. **Not changed**: production configuration, Nginx, Uvicorn flags, the worker count, game rules, settlement logic, client code. The client needs no change, because it already reconnects and resyncs.

### Regressions to watch

- Closing slow consumers changes behaviour for very poor connections. They reconnect instead of lagging silently.
- `broadcast` returning before delivery: tests that assumed messages were already written must await the outbox first. A test helper `drain()` will be added; no assertion will be weakened.
- Lane split ordering: kept within each lane and across join/leave (section 4, item 3).

## 5. Implementation (2026-12-04, branch `perf/ws-concurrency-audit`, for v1.2.1; not merged or deployed)

### 5.1 Architecture

| Piece | What it does |
| --- | --- |
| `backend/ws_outbox.py` (new) | One outbox per WebSocket: a bounded queue (256 messages, 2 MiB) and **at most one writer task**, alive only while messages wait. `enqueue()` serializes the message at once (a queued snapshot can never change) and never waits for the network. A newer `game_state` / `spectator_state` / `admin_private_cards` of the same match replaces a queued older one, at the end of the queue. Beyond the bounds, or when one write takes longer than 15 s, the connection is declared dead and closed with 1013 (never a silent drop while it lives on). All queues together are capped at 64 MiB: beyond it the largest backlogs are closed first (1013, `memory_pressure`). Revoked spectator or private-card access withdraws that match's waiting snapshots. `aclose` runs once per connection and always stops the writer before the close frame. Registry is weak; `discard` ends the outbox for good, so a late send from a handler still in flight is refused instead of creating a new writer. |
| `backend/ws_connection.py` (new) | Inbound side of a connection: the reader answers `ping` itself; a **game lane** (64) and a **voice lane** (256), each one worker in arrival order. `voice_join` / `voice_leave` first wait for game-lane messages received before them. A replaced session is re-checked before each message. A message over 64 KiB (the largest legitimate one, a voice offer, is capped at 16 KiB) ends the connection with 1009 before it is parsed or queued. On close, handlers are never interrupted half-way; queued messages are finished for at most 10 s. |
| `backend/perf_metrics.py` (new) | Thread-safe latency series (p50/p95/p99/max), counters and high-water marks; event-loop lag monitor (0.5 s); database command timings by command name (pymongo `CommandListener`); one JSON summary line a minute (`dehla.perf`) and the same in Admin > System health (`performance`, `websocket.outbox_depths`). Fixed metric names only: no message contents, cards, tokens, IPs or SDP/ICE. |
| `backend/game_service.py` | `Hub.send` / `send_many` / `enqueue` queue instead of awaiting the socket; `broadcast` builds and queues every player's own view in one step, then spectators; `SpectatorHub` broadcast and revocations, private-card pushes and the "cleared" message go through the outbox. Lock wait/hold and action latency measured. No rule, projection or settlement change. |
| `backend/voice.py` | `_send` queues (no network wait under the room lock). Option (b): signal forwarding may reuse the user and room reads for at most 1 s (real monotonic clock), invalidated by account restriction (`leave_user`), role changes, seat changes (`leave_room_user`), spectator revocations, admin revocation and room close; failures are never cached; a read that was in flight while any invalidation happened is used for its own signal only and never cached (generation counter); presence changes and joins always read. `touch()` (synchronous) + `sweep_stale()`. Voice lock wait/hold measured. |
| `backend/server.py` | The endpoint uses the outbox for everything after authentication and `Connection` for the receive side; cleanup order: stop targeting (hub, session map) → voice → spectator → presence → bounded close → registry. Session replacement and restriction closes are bounded and concurrent. A periodic voice sweep (15 s), the lag monitor and the metrics log run as single background tasks, cancelled at shutdown. Database timings listener on the Motor client. |
| `frontend/src/context/AppContext.jsx` | After a reconnect (second and later `hello`), the profile (coins, medals) is read again, so a balance update lost with a closed connection is recovered. |

### 5.2 Before and after benchmarks

`backend/perf/ws_benchmark.py` runs the real `GameService`, `Hub`, `SpectatorHub` and `VoiceService` in one
process (8 concurrent matches, simulated database latency 5 ms per game read/write and 20 ms per voice
authorization read, deterministic seed, a 5 s cap on any single wait). The same script was run back to back on
the same machine against a detached checkout of `f93e119` (before) and against this working tree (after).
Latencies are in milliseconds; "timeouts" are waits that hit the 5 s cap.

| Scenario | Before (`f93e119`) | After |
| --- | --- | --- |
| Healthy: action latency p50 / p95 / max | 15.9 / 25.2 / 47.4 | 15.9 / 25.8 / 42.7 (unchanged) |
| One client that takes 1.5 s per write: action latency p50 / max | 1522.6 / 3083.9 | 15.9 / 47.8 |
| — wall time for 8 rounds | 59.6 s | 0.83 s |
| One half-open client (never reads): rounds completed | 0 of 8 (8 timeouts) | 8 of 8 (0 timeouts) |
| — action latency p95 | 4978 (cap) | 30.8 |
| Voice burst (135 signals): burst time / database reads | 19.96 s / 560 | 0.61 s / 31 |
| — another member's presence change p50 | 157 | 64 |
| Voice burst with one stalled member: burst time / timeouts | 135.9 s / 34 | 0.60 s / 0 |
| — another member's presence change p50 | 5009 (cap) | 64 |
| Event-loop lag p95 (healthy) | 13 | 0 |

Windows timer granularity is about 12–13 ms, so event-loop lag values at that level are resolution, not
blocking. The in-process benchmark has no real network; it measures who waits for whom, which is the defect.
Production numbers will come from the `dehla.perf` summaries and Admin > System health after deployment.

### 5.3 Test results

- Backend, full suite (`pytest tests`, 2 xdist workers): **2124 passed, 6 skipped, 0 failed** (55.0 s).
  - `tests/test_ws_concurrency.py`: the 10 reproduction tests from section 4 — all pass (all failed or hung
    on `f93e119`).
  - `tests/test_ws_outbox.py` (28): ordering and snapshot replacement, frozen snapshots, queue overflow and write
    timeout (closed with 1013), one writer and no idle task, packet loss, simultaneous reconnections (action
    applied exactly once), match completion with settlement, medals and wallet while a player is stalled, 4
    matches with voice and spectators, the voice authorization cache (reuse within 1 s, revocation while an
    entry is cached, every invalidation hook, fail closed, failures never cached, presence always read), and
    the inbound lanes (ping during a burst, join after spectator join, bounds, replaced sessions, dead
    connections). Added by the final review (section 5.7): replaced snapshots release their memory, the
    all-connections byte cap, release of the total when a connection is collected, withdrawal of waiting views
    on spectator revocation and on the end of a private-card grant, close-once with a cancelled caller, an
    invalidation racing an in-flight voice read, the 64 KiB inbound limit, and no revival after the endpoint
    ended.
  - `tests/test_single_session.py` (+3, endpoint level): ping answered during a voice burst from the same
    client; a client that stops reading is closed with 1013 and removed from the hub and session map, its
    outbox ended and a late send refused; a new login is not delayed by a stalled old connection.
- Frontend, full suite (`craco test`): **48 suites, 629 tests passed** (+1: profile re-read after reconnect).
- Frontend production build (`CI=true craco build`): compiled successfully, main bundle +22 B gzip.

Disclosed test change: the reproduction test originally named
`test_no_websocket_send_happens_while_the_match_lock_is_held` asserted that no socket write happens anywhere
while the lock is held. With an outbox, writer tasks legitimately write while another coroutine holds the lock,
so it now asserts the real invariant, which is stricter about what matters:
`test_the_match_lock_holder_never_writes_to_or_waits_for_a_websocket` — the task holding the lock never calls a
socket write, a player stalled for the whole round does not delay it (the round must complete within 10 s), and
the other three players still receive the medals push. No other pre-existing test was changed. (One of this
branch's own new endpoint tests was tightened by the final review: it now expects the closed connection's outbox
to stay ended and refuse late sends, instead of being removed from the registry.)

Two existing tests failed during development and were fixed in the code, not the tests: shutdown read the new
background tasks without checking that they had been started, and the outbox's scheduling yield went through
`asyncio.sleep`, which one test patches to measure timer delays (it now uses the same bare yield without that
function).

### 5.4 Security impact

- No new endpoint, message type or permission. Authentication, session replacement (4409), restriction (4423),
  spectator permissions and admin privileges are enforced in the same places as before.
- Voice option (b): signal forwarding may reuse the user and room documents it read for at most 1 s
  (monotonic clock, at most 5000 entries); the authorization decision itself is still made for every signal
  from them. Entries are dropped immediately on restriction, role change, seat change, spectator revocation,
  admin revocation and room close, so a revocation takes effect at once on those paths. A database error is
  never cached and forwards nothing (fail closed). Joins and presence changes always read the database.
- Residual window: a change that has no invalidation hook (for example a match starting) can be seen up to
  1 s late for signal forwarding only. A signal carries no game information.
- Metrics hold only fixed names, numbers and command names: no message contents, cards, tokens, user IDs,
  IPs or SDP/ICE. System health shows outbox depths as numbers only.
- Bounded resources replace unbounded ones: per-connection queue (256 messages / 2 MiB), all queues together
  (64 MiB), one writer per connection, inbound lanes (64 game, 256 voice) with messages of at most 64 KiB,
  cache size. A client can no longer pin server memory or stall other players by not reading.
- Revocation: views or private hands still waiting for a connection whose access was just revoked are
  withdrawn, so nothing built before a revocation is written after it.

### 5.5 Remaining risks and limitations

- Slow clients are now disconnected (close 1013 `slow_consumer`, or after a 15 s write) instead of freezing
  everyone. They reconnect and resynchronize automatically; on very poor networks that can mean more visible
  reconnects for that one player. Watch `ws.closed.slow_consumer` and `ws.closed.send_timeout`.
- Messages queued for a connection that is closed are not replayed; recovery relies on the authoritative
  resync (`hello` / `sync_game`) and the profile re-read for coins and medals. One-off notices (for example a
  `level_up` toast) sent to a dead connection are not shown again; the stored values are correct.
- The voice rate limit (100 signals per 10 s) and all turn timers and grace periods are unchanged.
- The benchmark is in-process; real-network behaviour (TLS, Nginx buffering) is confirmed only by production
  metrics after deployment.
- In tests the medals stub logs "needs review (medals_not_applied)"; this is expected test output, not a
  production path.
- Still exactly one Uvicorn worker; in-process state (hub, outboxes, cache) assumes it.
- Reconnect timing: changed in the second commit (section 5.9, approved 2026-12-04).
- Until the deployment configuration change in `docs/release-v1.2.1-ws-hardening.md` is applied, the protocol
  layer accepts frames up to Uvicorn's default 16 MiB before the application's 64 KiB check refuses them.
- Settlement on a real MongoDB replica set is covered by `test_settlement_mongo.py`, which needs a local
  replica set and was skipped here (section 5.7); settlement code is not changed by this branch.

### 5.6 Deployment and rollback

- No data migration, no index change, no new environment variable, no Nginx change. One systemd drop-in was
  added at deployment, `ws-limits.conf` (protocol limits; `release-v1.2.1-ws-hardening.md` section 1).
- Kept separate from v1.2.0 and released as **v1.2.1** after v1.2.0 went live (2026-12-03). v1.2.1 was deployed
  on 2026-12-04.
- Usual flow: commit on `perf/ws-concurrency-audit` → merge to `development` → test → `main` → release tag;
  the owner runs every production command. Deploy backend and frontend together (the frontend change is
  additive and safe with either backend).
- After deployment, check: Admin > System health `performance` (event-loop lag, `game.action`,
  `match_lock.hold`, `voice_lock.hold`) and `websocket.outbox_depths`; the `dehla.perf` log line each minute;
  a 4-player match with voice and a spectator.
- Rollback is code-only: redeploy the previous tag with the existing `rollback.sh`. Nothing stored changes
  format, so no data step is needed. Connected clients reconnect on the restart, as on any deploy.

### 5.7 Final review before commit (complete diff against `f93e119`)

| Question | Finding | Action |
| --- | --- | --- |
| Snapshot coalescing follows the authoritative order and cannot overwrite a newer state | Every snapshot (`broadcast`, `sync_game` reply, spectator views, private hands, admin view) is built and queued with no `await` in between, so queue order is the order of the match state. `state.seq` is not used for ordering because `_resync` can legitimately move a match back to its stored state after a failed save. A newer snapshot replaces a waiting older one and goes last; a written snapshot is never followed by an older one. | Replaced snapshots are now removed from the queue (their memory freed at once, previously retained until the writer passed them). |
| Terminal states, wallet, medals, settlements, revocations never silently lost | Settlement, medals, wallet and XP are stored by the server and never depend on delivery. A message is only lost with its connection; the connection is then closed (1013), the client reconnects, `sync_game` returns the stored final state (including `result_summary`) and `/me` is re-read. Revocation is enforced server-side before the notice is queued. | Waiting views/private hands are withdrawn on revocation (security hardening). |
| Writes and closes are serialized and cancellation-safe | One writer per connection; `aclose` stops and awaits the writer before the close frame. Two concurrent closes (session replacement while the reader also detects it) could each send a close frame (the second failed harmlessly). | `aclose` now runs once per connection, shielded: concurrent callers wait for the same close; a cancelled caller never interrupts it. |
| No orphan writers, stale registrations or leaks | The endpoint removes the connection from the hub, session map, voice, spectators and presence, then ends the outbox. Two weaknesses found by the soak and tests: a finished writer's frame kept the connection (and so its registry entry) alive; and a voice handler still in flight could send to a connection after `discard`, creating a new outbox and writer (ended only by the write timeout). | A finished writer is no longer retained; `discard` now ends the outbox for good and late sends are refused. The 5-minute soak ends with 0 tasks, 0 live outboxes and 0 queued bytes. |
| Lanes preserve causal ordering | Per lane, strict arrival order; `voice_join`/`voice_leave` wait for earlier game-lane messages (spectator join before voice join); `spectator_leave` bypasses the rate limit as before; ping is answered by the reader. Not ordered across lanes: a voice signal received after `spectator_leave` may be forwarded before the leave is processed (it was authorized at that moment); nothing in the game depends on that order. | None. |
| Voice cache invalidation is race-safe | A read in flight while a revocation landed could be cached afterwards and reused for up to 1 s. | Generation counter: such a read serves only its own signal and is never cached. Test added. |
| Authorization failures fail closed | Database errors propagate, nothing is forwarded or cached; a missing/restricted user or room removes the member. | None. |
| Aggregate memory | Per-connection limits only (2 MiB × connections), and inbound lanes buffered whole messages of up to 16 MiB. | 64 MiB cap over all queues (largest backlogs closed first); inbound messages over 64 KiB end the connection (1009) before parsing. |
| Reconnect storms | Client: one attempt at a time, 0.5 s / 1 s / then 2 s, no overlap, no jitter. Bounded (≤ 1 attempt per browser per 2 s) but synchronized after a restart. | Owner approved a change: see section 5.9. |

Skipped backend tests (6), none affected by this branch:

- `test_settlement_mongo.py` (1): settlement transactions against a real local MongoDB replica set
  (`SETTLEMENT_TEST_MONGO_URL`). No local MongoDB or Docker on this machine. Settlement code is unchanged; the
  in-memory settlement tests (including settlement while a player's connection is stalled) pass.
- `live_env.py` live suite (1): runs against a running backend and the Clerk test instance (`RUN_LIVE_TESTS=1`).
  Not run: it would use the owner's running servers and test credentials.
- `test_prune_releases.py` (4): the deploy release-pruning script, skipped because PowerShell finds the WSL
  `bash` stub. Run separately with GNU bash: **4 passed**.

The benchmark in section 5.2 was run again on the final code after these fixes, with the same results within
noise (healthy p50 15.9 ms; 1.5 s-per-write client p50 15.8 ms; half-open client 8 of 8 rounds; voice burst
0.60 s / 31 reads, also with a stalled member).

### 5.8 Sustained load test (`backend/perf/ws_soak.py`, 300 s)

In one process, for 5 minutes: 12 tables playing match after match (target 1, so every match runs settlement,
medals and wallet), 3 spectators per match, a 300 ms-per-write client on every third table, a half-open player
on every fourth and a half-open spectator on every second; a random player of each table reconnecting every
0.1–0.5 s (sometimes two at once) and spectators reconnecting; 4 voice rooms of 10 members with continuous ICE
signalling through the real inbound lanes, a member leaving and rejoining every 2 s, one stalled member per
room, and a ping every 250 ms. Simulated database latency 5 ms (game) and 20 ms (voice reads).

| Measure | Result |
| --- | --- |
| Work done | 4,914 matches completed, 189,797 game actions, 8,205 player reconnections (1,339 simultaneous pairs), 2,116 spectator reconnections, 106,391 voice signals, 588 voice rejoins; 0 errors, 0 actions over 5 s |
| Game action latency p50 / p95 / max | 13.0 / 28.3 / 384.9 ms |
| Ping answer p50 / p95 / max (during voice bursts) | 1.2 / 2.7 / 30.0 ms |
| Event-loop lag p50 / p95 / max | 0 / 0 / 29 ms |
| CPU | 99 % of one core (the harness has no idle time by design: it measures latency under saturation) |
| Memory (working set) | 60.8 MiB at start, 78.7 MiB peak, 74.6 MiB after cleanup (Python keeps freed memory for reuse) |
| Outboxes | max depth 256 (a stalled client at its limit, then closed), at most 370 KiB queued in total across up to 329 connections; 11 closed `slow_consumer`, 16 `send_timeout`, 0 `memory_pressure`; 196,461 snapshots replaced in place |
| Voice authorization cache | 392,709 reads served from the 1 s cache |
| Tasks | 148 at most during the run (bounded: writers exist only while messages wait) |
| After cleanup | **0 tasks, 0 registered outboxes, 0 live outboxes, 0 queued bytes** |

The frequent reconnections replaced most half-open players before their 15 s write timeout, so the
"half-open client returns after 1013" path was exercised by the voice rooms' stalled members (16 write
timeouts) and by the tests rather than by the tables. The run is in-process (no TLS, network or real
database); production confirmation comes from the `dehla.perf` metrics after deployment.

### 5.9 Final hardening (second commit, approved 2026-12-04)

| Change | Detail | Tests |
| --- | --- | --- |
| Reconnection strategy (`frontend/src/context/AppContext.jsx`) | Exponential backoff from 0.5 s (0.5, 1, 2, 4, 8 s) with ±25 % random spread; the base stops at 8 s so the actual delay stays within 6–10 s at the cap (never above 10 s, spread kept). Still one attempt and one timer at a time. The backoff starts again only after a stable, synchronized connection: 10 s authenticated without a break and, with an active match, that match's `game_state` on the same connection (changed after review: `hello` alone used to reset it in the lobby, so repeated 1013 closes could retry every 0.4-0.6 s; see `staging-validation-v1.2.1.md` section 5). Pending retries are cancelled on logout, unmount, session replacement, permanent restriction, a missing profile (4428) and a second consecutive authentication refusal (4401; the first is retried once with a fresh token). A missing token now backs off too (was a fixed 2 s). | `AppContext.test.jsx`: the previous fixed-schedule test was replaced (the schedule itself changed, as approved) by deterministic-randomness tests: exact delays for a fixed random sequence, bounds over 60 attempts, reset only after synchronization, a 10-minute outage (one socket at a time, spread kept at the cap, recovery), terminal closes, cancellation on logout/unmount, simultaneous drop signals. |
| Voice authorization race (`backend/voice.py`) | A user or room read during which any invalidation happened is now discarded and read again; it is never used, not even for the signal in hand. If permissions change during every attempt (2), the signal is refused (`voice_error`, nothing forwarded, nobody removed, nothing cached). At the forwarding boundary, if any invalidation happened after the signal's authorization began (including while cached reads were used), both members are re-checked against fresh reads; from that check to queuing the signal there is no `await`. | `test_ws_outbox.py`: raced read not used for its own signal; sender revoked between authorization and forwarding (cached path); recipient revoked during authorization; permissions changing throughout; 60 concurrent signals with a revocation mid-way (none forwarded after the revocation). |
| Protocol limits | Proposed `--ws-max-size 65536` and explicit `--ws-max-queue 32`; not applied to production. Procedure in `docs/release-v1.2.1-ws-hardening.md`. | `test_ws_protocol_limits.py` with a real Uvicorn server: every legitimate message at its maximum size accepted; just under 64 KiB accepted; over 65536 bytes closed 1009; a 192-message burst against a busy server arrives complete and in order. |
| Outstanding integration tests | Real-MongoDB settlement procedure (local throw-away replica set) and staging live procedure, never production. | Documented in `docs/release-v1.2.1-ws-hardening.md`. |

Final validation of the second commit (2026-12-04): backend **2135 passed, 2 skipped** (the four deploy-script
tests now run with GNU bash on `PATH`; the two skips are the real-MongoDB gate and the live gate, see
`docs/release-v1.2.1-ws-hardening.md`); frontend **48 suites, 637 tests passed**; production build compiled
(+157 B gzip). By area: recovery and pause 117 passed; wallet and settlement 650; medals and XP 29; voice 35;
spectators and administrator supervision 57; connections (session, concurrency, outbox, protocol limits) 64.
A 60 s soak repeat: 999 matches, 1,649 reconnections (286 simultaneous), 0 errors, action p95 27.2 ms, ping p95
2.2 ms, peak 70.5 MiB, nothing left after cleanup.
