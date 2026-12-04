# v1.2.1 WebSocket hardening: configuration change and outstanding integration tests

Status: prepared on branch `perf/ws-concurrency-audit`, not deployed. Nothing in this document has been applied to
production. The v1.2.0 Stage B pause is unaffected. Background and results:
[performance-audit-ws-concurrency.md](performance-audit-ws-concurrency.md).

## 1. Required deployment configuration change: WebSocket protocol limits

### What and why

| Uvicorn option | Today (default) | v1.2.1 | Why |
| --- | --- | --- | --- |
| `--ws-max-size` | 16777216 (16 MiB) | **65536** | The largest legitimate client message is a voice offer, refused by `voice.py` above 16 KiB; chat is limited to 300 characters; the authentication message carries one session token (a few KiB). A 16 MiB frame per message lets one client make the server buffer and parse up to 16 MiB at a time. With 64 KiB the protocol layer refuses an oversized message itself (close 1009) before the application sees it. The application refuses messages over 64 KiB as well (`ws_connection.MAX_INBOUND_MESSAGE_CHARS`), so the code is safe without this change; the change stops the bytes earlier. |
| `--ws-max-queue` | 32 | **32 (explicit)** | Frames the protocol buffers before the application reads them. The new reader reads continuously (handling happens in the lanes), so this queue only fills when a client floods; when full, the server stops reading that socket (TCP back-pressure) and nothing is lost or reordered. With 64 KiB frames it holds at most 2 MiB per connection (16 MiB per connection with the current default size). Written explicitly so a future Uvicorn default cannot change it silently. |
| `--ws-ping-interval` / `--ws-ping-timeout` | 20 / 20 | unchanged | Keepalive is answered promptly now (the reader never waits for handlers). |
| `--workers` | 1 | **1 (unchanged)** | All in-process state (hub, outboxes, voice) assumes exactly one worker. |

Tested locally with a real Uvicorn server and real client (`backend/tests/test_ws_protocol_limits.py`): every
legitimate message type at its maximum size is accepted (largest voice offer, 300 four-byte emoji in chat, an
8 KiB token); a message just under 64 KiB is accepted; anything over 65536 bytes (ASCII or multi-byte) is closed
with 1009; a burst of 192 messages against a busy server (6 x the queue) arrives complete and in order.

### How to apply (owner, on the server, during the v1.2.1 deployment)

Do not edit the installed unit file. Add a drop-in, the same way as the existing `release-guard.conf`:

```
sudo systemctl edit dehla-pakad
```

with exactly this content (the empty `ExecStart=` clears the original line; the second line is the current
`ExecStart` from `deploy/systemd/dehla-pakad.service` plus the two options):

```
[Service]
ExecStart=
ExecStart=/opt/dehla-pakad/current/venv/bin/uvicorn server:app --host 127.0.0.1 --port 8000 --workers 1 --no-proxy-headers --timeout-graceful-shutdown 5 --log-level info --ws-max-size 65536 --ws-max-queue 32
```

Before saving, compare the second line with the installed unit (`systemctl cat dehla-pakad`): if the installed
`ExecStart` differs from the repository copy, start from the installed line and only append the two options.

Then, at the deployment's planned restart (not separately):

```
sudo systemctl daemon-reload
systemctl cat dehla-pakad          # the drop-in is listed and the ExecStart contains --ws-max-size 65536
```

Order: deploy the v1.2.1 code first, then the drop-in, then the one planned restart. The drop-in works with the
v1.2.0 code too (no legitimate message is near 64 KiB), so the order is not critical.

Check after the restart: a match with voice (desktop and phone), a spectator, lobby chat with a long message;
Admin > System health `performance`; the backend log has no unexpected `1009` closes (they would appear as
`ws.closed.client.1009` / `ws.inbound_too_large` counters).

Rollback of this change alone: `sudo systemctl revert dehla-pakad` (removes the drop-in), `daemon-reload`, and
restart at a planned moment. Code rollback (`rollback.sh`) does not need it reverted.

## 2. Outstanding test: settlement on a real MongoDB replica set

`backend/tests/test_settlement_mongo.py` (and, through the same gate, `test_restart_recovery_mongo.py` and
`test_match_pause_mongo.py`) proves what the in-memory tests cannot (real indexes, write concerns,
unique upserts, killed processes, a primary change). It refuses any host that is not on the same computer, uses
a new database per test and deletes only that database. It never touches Atlas, development or production.
v1.2.1 does not change settlement code, but `docs/settlement.md` requires this suite to pass before a release.

### Option A: MongoDB Community server on the Windows development machine

1. Install MongoDB Community Server (7.x) and `mongosh`; do not install it as a service.
2. Start a throw-away single-member replica set in a scratch folder (PowerShell):

   ```
   New-Item -ItemType Directory -Force C:\mongo-test\rs0
   & "C:\Program Files\MongoDB\Server\7.0\bin\mongod.exe" --replSet rs0 --dbpath C:\mongo-test\rs0 --port 27017 --bind_ip 127.0.0.1
   ```

3. In a second terminal, once: `mongosh --port 27017 --eval "rs.initiate({_id:'rs0',members:[{_id:0,host:'127.0.0.1:27017'}]})"`
4. Run the suite from `backend/` (serially):

   ```
   $env:SETTLEMENT_TEST_MONGO_URL = "mongodb://127.0.0.1:27017/?replicaSet=rs0"
   .\venv\Scripts\python.exe -m pytest tests/test_settlement_mongo.py tests/test_restart_recovery_mongo.py tests/test_match_pause_mongo.py -n 0 -v
   ```

5. The primary step-down test needs a replica set that exists only for these tests and
   `$env:SETTLEMENT_TEST_STEP_DOWN = "1"`; for a real step-down use three members (ports 27017-27019, each with
   its own `--dbpath`, all `--bind_ip 127.0.0.1`, initiated with all three hosts).
6. Afterwards stop `mongod` (Ctrl+C) and delete `C:\mongo-test`.

### Option B: Docker

```
docker run -d --name dehla-settlement-test -p 127.0.0.1:27017:27017 mongo:7 --replSet rs0 --bind_ip_all
docker exec dehla-settlement-test mongosh --eval "rs.initiate({_id:'rs0',members:[{_id:0,host:'127.0.0.1:27017'}]})"
```

then step 4 above, and `docker rm -f dehla-settlement-test` afterwards.

Never set `SETTLEMENT_TEST_MONGO_URL` to an Atlas, development or production address (the suite refuses
non-local hosts, and it must stay that way).

## 3. Outstanding test: live integration on staging

The live suites (`tests/test_bots_api.py`, `test_exit_match.py`, `test_matchmaking_fixes.py`,
`test_multiuser_api.py`, gated by `tests/live_env.py`) and the scripts `tests/e2e_match.py`, `e2e_bots.py`,
`e2e_exit.py` sign in real Clerk **test** users and write to the database of the backend they target.

### Requirements (none of them production)

- A staging backend running the v1.2.1 commit with the section 1 options, exactly one worker, behind TLS like
  production (`wss://`), with its **own** database (a separate Atlas database/cluster or a different `env`
  scope) - never the production database.
- The Clerk **development/test** instance (`CLERK_SECRET_KEY` of that instance only) and its test users.
- A staging frontend build pointing at the staging backend (`REACT_APP_BACKEND_URL`).
- TURN configured for staging if voice is tested across networks (`deploy/coturn`).

### Automated live suites (from `backend/` on the development machine)

```
$env:RUN_LIVE_TESTS = "1"
$env:E2E_BASE = "https://<staging host>"
$env:BACKEND_ENV_FILE = "<path to a staging-only env file holding the Clerk test CLERK_SECRET_KEY>"
.\venv\Scripts\python.exe -m pytest tests/test_bots_api.py tests/test_exit_match.py tests/test_matchmaking_fixes.py tests/test_multiuser_api.py -n 0 -v
.\venv\Scripts\python.exe tests/e2e_match.py
```

Before running, confirm `E2E_BASE` is the staging host (never `dehlapakad.tech`), and that the env file contains
no production secret.

### Manual checks for v1.2.1 on staging

1. Four browsers (two phones) play a full match to the target with voice on and one spectator; coins, medals
   and match history correct afterwards.
2. Slow network: one player on DevTools "Slow 3G" for a full round; the other three never freeze; the slow
   player may be reconnected (1013) and must come back to the current state.
3. Outage: stop the staging backend for 2 minutes with a match running. Browsers retry with growing, spread
   delays (DevTools network tab: about 0.4-0.6 s, 0.75-1.25 s, 1.5-2.5 s, 3-5 s, then every 6-10 s, never two
   attempts at once). Start the backend: every browser reconnects within about 10 s, the match resumes after the
   restart hold, voice can be rejoined.
4. Simultaneous reconnects: toggle airplane mode on two phones at the same moment; both return to the match;
   no action is applied twice.
5. Permissions: revoke a spectator's access, change a staff role and restrict a test account while they are in
   voice; each loses access immediately (no signal forwarded afterwards).
6. Limits: paste 300 characters into chat (accepted); voice still connects desktop-to-phone.
7. Admin > System health: `performance` shows event-loop lag, `game.action`, lock and queue metrics; no
   `ws.inbound_too_large`, few or no `ws.closed.slow_consumer`.

Do not run destructive tests (step-down, forced restarts, data deletion) against production data.
