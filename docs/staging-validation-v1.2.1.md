# v1.2.1 staging validation procedure

> **Status (2026-12-04): not used.** The owner skipped staging. v1.2.1 was deployed directly to production on
> 2026-12-04, with persistent maintenance in drain mode during the switch. Live validation on production is
> **pending**.
>
> Still in force from this document:
> - section 6.2, the production rollback triggers;
> - section 7, the `ws-limits.conf` drop-in, installed on production;
> - section 7.4, rolling back the drop-in alone.
>
> Correction to section 7.1: check with `grep -l '^ExecStart='`, with the `=`. Without it, the pattern also
> matches the `ExecStartPre=` line in `release-guard.conf`.
>
> The guardrails below that mention the v1.2.0 Stage B pause are historical: v1.2.0 went live on 2026-12-03.

Release under validation: branch `perf/ws-concurrency-audit`, commits
`e0db9477959a1dcb5a723ad4c368c3e68103918b` (outboxes, lanes, voice cache, metrics) and
`55aad54fcb5ecbfa89fdbb19968ea584ff5fe584` (reconnect backoff, voice race, protocol limits), plus the lobby
reconnect fix committed after this document's first version (section 5), on top of v1.2.0
(`f93e119`). Background: [performance-audit-ws-concurrency.md](performance-audit-ws-concurrency.md).

**Release commit.** Below, `$RELEASE` is the full hash of the approved tip of `perf/ws-concurrency-audit`
(`git rev-parse perf/ws-concurrency-audit` on the development machine), recorded in the staging approval. Its
history must contain `55aad54`, `e0db947` and `f93e119`.

**Guardrails for everything below**

- Production (`dehlapakad.tech`, its VPS, its Atlas cluster, its Clerk live instance, its TURN server) is never
  touched: no command in this document runs on the production VPS except section 7, and section 7 is only run
  at the approved v1.2.1 production deployment.
- The v1.2.0 Stage B pause stays in effect. v1.2.1 goes to production only after v1.2.0 is live and verified
  and this validation has passed, each with its own approval.
- Nothing is pushed, merged or tagged by this procedure unless the owner approves that step (section 3.2
  offers a way to get the code to staging without pushing).
- Destructive tests (primary step-down, killed processes, forced restarts) run only against the throw-away
  replica set (section 1) and the staging server, never against production data.

---

## 1. Isolated MongoDB replica set for the real-MongoDB suites

Suites: `backend/tests/test_settlement_mongo.py`, `test_restart_recovery_mongo.py`, `test_match_pause_mongo.py`.
They refuse any replica-set member that is not on the machine running the tests, create a new database per test
and delete only that database. So the tests run **on the same machine** as the replica set. Use one of the two
options. Either way the replica set exists only for these tests and is deleted afterwards.

### Option A: Ubuntu 24.04 VM, native MongoDB, three members (recommended: also covers the step-down test)

Prerequisites: an Ubuntu 24.04 VM (local Hyper-V/VirtualBox/WSL2 Ubuntu, or a throw-away cloud VM) with 2 vCPU,
4 GB RAM, 10 GB disk; no production credentials on it; outbound internet for packages and the repository.

```bash
# 1. MongoDB 7.0 server and shell from MongoDB's own repository
sudo apt-get update && sudo apt-get install -y gnupg curl git python3.12-venv
curl -fsSL https://www.mongodb.org/static/pgp/server-7.0.asc | sudo gpg --dearmor -o /usr/share/keyrings/mongodb-server-7.0.gpg
echo "deb [ arch=amd64,arm64 signed-by=/usr/share/keyrings/mongodb-server-7.0.gpg ] https://repo.mongodb.org/apt/ubuntu jammy/mongodb-org/7.0 multiverse" \
  | sudo tee /etc/apt/sources.list.d/mongodb-org-7.0.list
sudo apt-get update && sudo apt-get install -y mongodb-org
sudo systemctl disable --now mongod      # the packaged service is not used; the test members run by hand

# 2. Three members on loopback only, each with its own data folder
mkdir -p ~/rs-test/{a,b,c}
for p in a:27017 b:27018 c:27019; do
  d=${p%%:*}; port=${p##*:}
  mongod --replSet rs0 --dbpath ~/rs-test/$d --port $port --bind_ip 127.0.0.1 \
         --fork --logpath ~/rs-test/$d.log
done
mongosh --port 27017 --quiet --eval '
  rs.initiate({_id: "rs0", members: [
    {_id: 0, host: "127.0.0.1:27017"}, {_id: 1, host: "127.0.0.1:27018"}, {_id: 2, host: "127.0.0.1:27019"}]})'
sleep 10 && mongosh --port 27017 --quiet --eval 'rs.status().members.map(m => m.name + " " + m.stateStr)'
# expect one PRIMARY and two SECONDARY

# 3. The code under test: copy the bundle made in section 3.2 to ~/ on this VM with scp (or use the pushed
#    branch if the owner approved a push)
git clone <repository URL> ~/dehla && cd ~/dehla
git fetch ~/dehla-v1.2.1.bundle perf/ws-concurrency-audit:refs/heads/perf/ws-concurrency-audit   # bundle route
RELEASE=<full hash>   # see the top of this document
git checkout --detach "$RELEASE"
cd backend && python3.12 -m venv venv && ./venv/bin/pip install -r requirements.txt

# 4. Run (serially; the suites manage their own processes)
export SETTLEMENT_TEST_MONGO_URL="mongodb://127.0.0.1:27017,127.0.0.1:27018,127.0.0.1:27019/?replicaSet=rs0"
export SETTLEMENT_TEST_STEP_DOWN=1
./venv/bin/python -m pytest tests/test_settlement_mongo.py tests/test_restart_recovery_mongo.py \
    tests/test_match_pause_mongo.py -n 0 -v 2>&1 | tee ~/rs-test/result.txt
# Acceptance: 0 failed, 0 errors, 0 skipped (with SETTLEMENT_TEST_STEP_DOWN=1 nothing should skip)

# 5. Cleanup
for port in 27017 27018 27019; do mongosh --port $port --quiet --eval 'db.adminCommand({shutdown: 1, force: true})' || true; done
rm -rf ~/rs-test ~/dehla ~/dehla-v1.2.1.bundle
# Throw-away cloud VM: delete the VM itself.
```

### Option B: Docker (on the Windows development machine with Docker Desktop, or any Linux host)

A single member is enough for everything except the step-down test (leave `SETTLEMENT_TEST_STEP_DOWN` unset;
that one test then skips; run Option A for it).

```powershell
docker run -d --name dehla-rs-test -p 127.0.0.1:27017:27017 mongo:7.0 --replSet rs0 --bind_ip_all
Start-Sleep -Seconds 5
docker exec dehla-rs-test mongosh --quiet --eval "rs.initiate({_id:'rs0',members:[{_id:0,host:'127.0.0.1:27017'}]})"
docker exec dehla-rs-test mongosh --quiet --eval "rs.status().members[0].stateStr"   # PRIMARY
```

From `backend\` of a checkout at `$RELEASE`:

```powershell
$env:SETTLEMENT_TEST_MONGO_URL = "mongodb://127.0.0.1:27017/?replicaSet=rs0&directConnection=true"
.\venv\Scripts\python.exe -m pytest tests/test_settlement_mongo.py tests/test_restart_recovery_mongo.py tests/test_match_pause_mongo.py -n 0 -v
```

Cleanup: `docker rm -f dehla-rs-test` (the data lives only in the container), then
`Remove-Item Env:SETTLEMENT_TEST_MONGO_URL`.

Never point `SETTLEMENT_TEST_MONGO_URL` at Atlas, the development database or production.

---

## 2. Staging environment requirements

Staging is a **separate server**, not the production VPS: the production VPS's port 8000, Nginx, coturn ports,
`/opt/dehla-pakad`, deploy lock and CPU must not be shared with a test system.

| Component | Requirement |
| --- | --- |
| Server | A separate Ubuntu 24.04 VPS (same plan size as production if possible, so timings compare), with its own public IPv4. Same layout as production (`/opt/dehla-pakad/{repo,releases,current,shared}`, user `dehla`), set up with `deploy/README.md` sections 2-6 and 8, using the substitutions below. |
| Domain and TLS | `staging.dehlapakad.tech`: one new DNS `A` record to the staging IP (no change to the existing records). Let's Encrypt certificate for that name only. |
| Nginx | A copy of `deploy/nginx/dehlapakad.tech.conf` with `server_name staging.dehlapakad.tech`, its own certificate paths, and the `www` redirect blocks removed. Same `/api/`, WebSocket upgrade, `/api/internal/` (loopback-only) and timeouts as production. Add HTTP basic auth or an IP allow-list on the site to keep it private. |
| Database | A **separate Atlas project/cluster** (or at minimum a separate cluster), e.g. `dehla-staging`, same region and tier class as production. Database `DB_NAME=dehla_staging`. A database user whose role is limited to `dehla_staging`. Network access: the staging IP only. Never the production cluster, and not the development database (test keys use the same `preview` data scope as development, so sharing a database would mix the data). |
| Clerk | **A dedicated Clerk application for staging** (e.g. `dehla-staging`), using its development instance: its own `pk_test_…` / `sk_test_…` (gives the `preview` data scope), its own signing keys, users and settings. Not the application used for local development, and never the live keys. Allowed origins/redirects: `https://staging.dehlapakad.tech` only. Same sign-in methods as production. Test users (section 4.1) created in that application. See 2.2. |
| Backend env (`/opt/dehla-pakad/shared/backend.env`, chmod 600) | `MONGO_URL` = staging cluster; `DB_NAME=dehla_staging`; `CLERK_PUBLISHABLE_KEY` / `CLERK_SECRET_KEY` = test instance; `ADMIN_EMAIL` = the owner's test account email; `SUPER_ADMIN_USER_ID` = the owner's **test-instance** user id (only after that account is an admin, see `docs/admin-roles.md`); `CORS_ORIGINS` empty; `TRUSTED_PROXY_CIDRS=127.0.0.1/32`; `ADMIN_CANCEL_ENABLED` and `MATCH_PAUSE_ENABLED` = the values planned for production (so staging tests what production will run); `VOICE_MAX_PARTICIPANTS=10`, `VOICE_ADMIN_PLACES=2`; `VOICE_TURN_URLS`, `VOICE_TURN_SHARED_SECRET` (staging TURN, below), `VOICE_TURN_CREDENTIAL_TTL_SECONDS=600`; `API_DOCS` unset; `BIDDING_ENABLED` = the value planned for production; `BIDDING_DEV_ROOMS` / `BIDDING_DEV_COMPETITIVE` unset. Leave `VOICE_STUN_URLS` at its default unless production sets it. |
| Frontend | Built by `deploy.sh` from the same commit; no `frontend.env` (site and `/api` share the staging domain). The publishable key comes from the backend. |
| Uvicorn | The production unit file unchanged, plus the section 7 drop-in (staging validates exactly what production will run): one worker, `--ws-max-size 65536 --ws-max-queue 32`. |
| Voice relay (TURN) | Its own coturn on the staging server (`deploy/README.md` section 8): `realm=staging.dehlapakad.tech`, `external-ip` = staging IP, the staging certificate, a **new** `static-auth-secret` (never the production one), `denied-peer-ip` including the staging IP, ports 3478 (UDP/TCP), 5349/tcp, 49160-49200/udp open on the staging firewall only. |
| Backups | `deploy.sh` takes a verified backup of the staging database before each deploy; keep it. |
| Access | Only the test team. Owner keeps the staging secrets; they never go into git or chat. |

### 2.1 Isolation checklist

| Resource | Production | Staging | How isolation is checked |
| --- | --- | --- | --- |
| MongoDB | production Atlas cluster, production `DB_NAME` | separate Atlas project/cluster, `DB_NAME=dehla_staging`, user limited to it, staging IP only | staging `MONGO_URL` host differs from production; the staging DB user cannot list the production database |
| Clerk keys | production application, live instance (`pk_live_`), data scope `live` | dedicated staging application (`pk_test_`), data scope `preview` | `ENV` is derived from the key prefix (`server.py`: `pk_live_` gives `live`, anything else `preview`) |
| Session tokens | signed by the live instance | signed by the development instance | the backend verifies tokens with the JWKS of its own `CLERK_SECRET_KEY`'s instance (`clerk_auth.verify_session_token`), so a production token is refused on staging (4401) and a staging token on production; with the dedicated staging application, a local-development token is refused on staging too |
| TURN | production coturn, production `static-auth-secret`, `realm=dehlapakad.tech` | staging coturn on the staging server, new secret, `realm=staging.dehlapakad.tech` | staging credentials (HMAC of the staging secret) are refused by the production relay and vice versa; `VOICE_TURN_URLS` points at the staging host |
| Allowed origins | `CORS_ORIGINS` empty (same origin) | `CORS_ORIGINS` empty (same origin: `https://staging.dehlapakad.tech`) | no cross-origin API access in either; the staging origin is added only to the staging Clerk application. `/api/ws` has no origin check yet (section 8) |
| WebSocket endpoint | `wss://dehlapakad.tech/api/ws` | `wss://staging.dehlapakad.tech/api/ws` | the frontend builds the address from its own page origin (no `REACT_APP_BACKEND_URL` on either); after the deploy, DevTools on staging shows the socket on the staging host only |
| Cookies | Clerk cookies of the live instance for `dehlapakad.tech` | Clerk development-instance cookies for `staging.dehlapakad.tech` | the backend never reads cookies (it authenticates with `Authorization: Bearer` and the WebSocket `auth` message only), so a production cookie sent to the staging host is ignored. Testers still use a **separate browser profile** for staging, because Clerk can set some cookies (e.g. `__client_uat`) on the parent domain `dehlapakad.tech`, which the browser also sends to `staging.`; mixing them can cause sign-in loops on either site |
| Server, Nginx, systemd, backups | production VPS | staging VPS | different IP and hostname; nothing installed on the production VPS |

Note on the WebSocket endpoint: the backend has no `Origin` check on `/api/ws` (CORS does not apply to
WebSockets). Isolation therefore rests on the token check above, which is instance-specific. This is the current
production behaviour too and is not changed by v1.2.1.

### 2.2 Clerk: a dedicated staging application (recommended), and what sharing would mean

Use a **separate Clerk application** for staging, not the application whose development instance local
development (`localhost`) uses. Nothing in the code changes: staging simply gets that application's
`pk_test_…`/`sk_test_…`. With it, staging shares nothing with production or local development:

| Resource | Production | Local development | Staging (dedicated app) |
| --- | --- | --- | --- |
| Users and user IDs | own | own | own (`SUPER_ADMIN_USER_ID` = the owner's ID in the staging app) |
| Token signing keys (JWKS) | own | own | own: tokens from either other system are refused (4401) |
| Sessions / single-session revocation | own | own | own |
| Allowed origins, sign-in methods, email templates, limits | own | own | own |
| Clerk cookies | live-instance cookies on `dehlapakad.tech` | development cookies on `localhost` | development cookies on `staging.dehlapakad.tech` (and Clerk's development domain) |

Cookies are the one place the browser itself mixes sites: Clerk can set cookies such as `__client_uat` on the
parent domain `dehlapakad.tech`, which the browser also sends to `staging.dehlapakad.tech`. The backend never
reads cookies (only `Authorization: Bearer` and the WebSocket `auth` message), so they cannot authenticate
anyone on the other site; they can only confuse the Clerk scripts in the browser (sign-in loops). Testers use a
separate browser profile for staging. If that is not acceptable, use a staging domain outside `dehlapakad.tech`.

If the development application were shared instead (not recommended): the same users and signing keys would
serve local development and staging, so a token issued on `localhost` would be accepted by the staging backend
(no authorized-party check, section 8.3), each backend could revoke in Clerk a session it saw used against it,
and settings and the development user cap would be common to both.

**Token audience requirement (not yet implemented, section 8.3).** The backend verifies the token's signature,
expiry and `sub`, but not its authorized party (`azp`, the origin that obtained it). Isolation between
production, staging and development therefore rests on each using its **own Clerk application** (own signing
keys); never point two environments at the same Clerk application with different databases.

---

## 3. Staging deployment procedure (production untouched)

### 3.1 One-time server setup

1. Create the staging VPS and DNS record (section 2). Confirm in the Hostinger panel that the new server is not
   the production one (different IP, hostname `dehla-staging`).
2. On the **staging** server, follow `deploy/README.md` sections 2, 3 (staging values from section 2 above), 4,
   5 (install the unit file), 6 (Nginx with the staging copy; certificate for `staging.dehlapakad.tech`), 8
   (coturn with staging values). Skip section 7 (Clerk production instance).
3. Install the existing guards as in production (`release-guard.conf`, and `admin-void-guard.conf` if
   `ADMIN_CANCEL_ENABLED=true`), so staging behaves as production.
4. Install the section 7 drop-in now (before the first deploy, so the deploy's own start uses it).

### 3.2 Getting the code to staging

Either (needs approval) push the branch `perf/ws-concurrency-audit` to GitHub (no merge, no tag), or without
pushing, on the development machine:

```powershell
git -C "D:\All Data\Website\dehla-pakad" bundle create "$env:USERPROFILE\dehla-v1.2.1.bundle" perf/ws-concurrency-audit
git -C "D:\All Data\Website\dehla-pakad" bundle verify "$env:USERPROFILE\dehla-v1.2.1.bundle"
scp "$env:USERPROFILE\dehla-v1.2.1.bundle" <you>@staging.dehlapakad.tech:/tmp/
```

On the staging server:

```bash
sudo install -o dehla -g dehla -m 644 /tmp/dehla-v1.2.1.bundle /opt/dehla-pakad/shared/dehla-v1.2.1.bundle
sudo -u dehla git -C /opt/dehla-pakad/repo fetch --tags origin
sudo -u dehla git -C /opt/dehla-pakad/repo fetch /opt/dehla-pakad/shared/dehla-v1.2.1.bundle \
     perf/ws-concurrency-audit:refs/heads/staging/v1.2.1
RELEASE=<full hash>   # see the top of this document
sudo -u dehla git -C /opt/dehla-pakad/repo checkout --detach "$RELEASE"
sudo -u dehla git -C /opt/dehla-pakad/repo log --oneline -5   # $RELEASE first, then ee8d921, 55aad54, e0db947, f93e119
```

### 3.3 Deploy (staging)

```bash
# First time: deploy v1.2.0 so the upgrade path v1.2.0 -> v1.2.1 is what gets tested
# v1.2.0 is tag v1.2.0 = f93e1190864d0dd61b1e9d4c3308b3fa0b13aae8 (also contained in the bundle; use the hash if
# the tag is not on GitHub)
sudo -u dehla git -C /opt/dehla-pakad/repo checkout --detach v1.2.0
sudo -u dehla /opt/dehla-pakad/repo/deploy/scripts/deploy.sh v1.2.0 --first-deploy
# create test data (section 4.1), play one match on v1.2.0, leave one private room open, then:
sudo -u dehla git -C /opt/dehla-pakad/repo checkout --detach "$RELEASE"
sudo -u dehla /opt/dehla-pakad/repo/deploy/scripts/deploy.sh "$RELEASE"
```

`deploy.sh` accepts a commit as well as a tag; it checks that the checkout is clean and exactly at it, backs up
the staging database, drains, switches, restarts and health-checks.

### 3.4 Verify the deployment

```bash
systemctl is-active dehla-pakad
readlink -f /opt/dehla-pakad/current                     # the new release folder
pgrep -af "uvicorn server:app" | grep -c -- "--ws-max-size 65536"   # 1
curl -fsS https://staging.dehlapakad.tech/api/ | head -c 200
sudo journalctl -u dehla-pakad --since "-5 min" --no-pager | grep -E "dehla.perf|ERROR|Traceback" | tail -20
```

Then section 7.3's protocol checks, and Admin > System health on staging shows `performance` and
`websocket.outbox_depths`.

### 3.5 Staging rollback rehearsal (required once)

```bash
sudo -u dehla /opt/dehla-pakad/repo/deploy/scripts/rollback.sh --list
sudo -u dehla /opt/dehla-pakad/repo/deploy/scripts/rollback.sh          # back to the v1.2.0 release
python3 /opt/dehla-pakad/current/backend/settlement_audit.py /opt/dehla-pakad/shared/backend.env; echo "exit $?"
```

Expect: v1.2.0 healthy, users and matches intact, the audit exit code 0. Then deploy `$RELEASE` again (3.3).

---

## 4. Real multiplayer acceptance test (staging)

### 4.1 People, devices and data

| Role | Account (Clerk test instance) | Device |
| --- | --- | --- |
| P1 | player1 | Desktop Chrome (Windows), wired or Wi-Fi |
| P2 | player2 | Android phone, Chrome, Wi-Fi + mobile data |
| P3 | player3 | iPhone, Safari, Wi-Fi + mobile data |
| P4 | player4 | Desktop/laptop Firefox (keeps the Firefox voice path covered) |
| S1 | watcher1 | Phone (spectator of a public match) |
| S2 | watcher2 | Desktop (invited spectator of a private room) |
| A1 | admin1 (Admin) | Desktop: supervision, private cards, admin voice |
| O | owner (Super Admin) | Desktop: role changes, restrictions, System health |

Data: each player starts with a known coin balance (write it down from the profile), known medals, XP/level.
Record before every scenario: balances, medals, XP (profile page) and `settlement_audit.py` output.

For every scenario record: time, devices, expected vs observed, a screenshot of the end state, and the System
health `performance` block right after (it covers the last minute).

### 4.2 Scenarios

| # | Scenario | Steps | Pass when |
| --- | --- | --- | --- |
| 1 | Baseline match, voice on | Private room, host P1, target 5, all four join voice; S2 invited, joins voice as spectator. Play to the end. | Match completes; all four hear each other (desktop↔phone both ways); S2 hears and is heard; no freeze > 2 s; result screen identical on all devices. |
| 2 | Voice off and mixed | Same, no one in voice; then a match with only P1 and P3 in voice; P2 joins voice mid-round and leaves again. | Gameplay identical with and without voice; joining/leaving voice never delays a card play. |
| 3 | Spectators and supervision | Public match with S1 watching; A1 opens Admin > Live matches, supervises, enables private cards, joins voice as admin. | S1 never sees any hand; A1 sees all hands with the cards view; players are not told; A1's voice place is separate (max 2 admins). |
| 4 | Slow mobile connection | P2 on a throttled connection (Android: Developer options → network speed, or a hotspot limited to ~256 kbit/s; desktop alternative: DevTools "Slow 3G") for a full round. | The other three never freeze (each play appears ≤ 1 s for them); P2 may be reconnected (1013) and comes back to the current state; turn timer behaves as specified. |
| 5 | Wi-Fi ↔ mobile data | During a trick, P3 turns Wi-Fi off (switches to mobile data), plays, then back to Wi-Fi. | P3 reconnects without reloading; plays from the current state; voice re-establishes (rejoin allowed); no action applied twice. |
| 6 | Temporary disconnection | P2 airplane mode 5 s during its own turn, then off. | Back within ~3 s of network return; the turn continues if within the timer; no forfeit. |
| 7 | Prolonged disconnection | P4 airplane mode 3 minutes during the match. | Server auto-plays P4's turns after timer + grace (rules section "Turn timeouts"); no forfeit; P4 returns to the current state; others never blocked. Browser reconnect attempts (DevTools network on P4) spread 0.4-0.6, 0.75-1.25, 1.5-2.5, 3-5, then every 6-10 s, never two at once. |
| 8 | Simultaneous reconnections | All four airplane mode at the same moment for 20 s, then off together. Second run: owner restarts the **staging** backend (`deploy.sh` of the same commit, or `systemctl restart` on staging) during a trick. | All four back within 15 s of network/server return; the match resumes after the restart hold; no duplicate play, no lost play; voice can be rejoined. |
| 9 | Completion while disconnected | Coin table (stake), target reached on the last trick while P3 is in airplane mode. P3 comes back after 1 minute. | Match settles once; winners' coins, medals, XP correct for all four, including P3 (profile after reconnect shows the new values without a manual reload); `settlement_audit.py` exit 0; match history entry for each. |
| 10 | Wallet/medal recovery after a closed connection | Repeat 9 with P2 throttled so the server closes its connection (1013) during settlement. | P2's balance and medals correct after its reconnect (profile re-read), no double payment. |
| 11 | Revocation in active voice: spectator | Private room with S2 in voice; host disables spectators / revokes the invite. | S2 removed from voice and from the match view immediately; no further audio or signals to/from S2. |
| 12 | Revocation in active voice: account | O applies a temporary suspension to P4 while P4 is in voice. | P4's connection closed (4423), removed from voice at once; P4 reconnects automatically only after expiry; the match follows the timeout rules for P4. |
| 13 | Revocation in active voice: staff role | A1 supervising with private cards and in admin voice; O removes A1's admin role. | A1 loses cards view and admin voice at once; nothing more is shown to A1. |
| 14 | Session replaced | P1 signs in on a second device during a match. | First device signed out with the notice; never reconnects; second device continues the match. |
| 15 | Long message limits | 300-character chat message (emoji included) in lobby and table chat; voice from a phone with many ICE candidates. | Accepted; no 1009 close anywhere (System health `ws.inbound_too_large` = 0). |
| 16 | Soak | 2 hours: two tables of four (fill with test accounts and bots where needed), voice on one, one spectator each; normal play. | Criteria in section 6.1; working-set memory flat after the first 15 minutes. |

---

## 5. Verification: the reconnect backoff reset

### 5.1 Rule (after the lobby fix)

`frontend/src/context/AppContext.jsx`. The backoff starts again (`retry = 0`) only when **both** hold for the
current connection:

1. it has stayed authenticated (`hello` received) for `STABLE_CONNECTION_MS` = 10 s without a break; and
2. with an active match (`hello.active_game_id`), that match's `game_state` has arrived on this connection.

`hello` alone no longer resets anything, in the lobby or in a match. The 10-second timer is started by `hello`,
belongs to that connection only (`forgetConnection()` cancels it and clears its state on close, on a new
`hello`, on a restriction, on session replacement, on logout and on unmount), and when it fires it acts only if
its connection is still `wsRef.current`. Nothing carries over from one connection to the next. Unchanged:
exponential delays from 0.5 s, +/-25 % spread, 10 s maximum (6-10 s at the cap), one attempt and one timer at a
time, terminal stops (4409, 4428, a second 4401, a permanent restriction).

The browser's `online` event (device back from offline) still resets the backoff and connects at once, as
before; it fires only on an offline-to-online transition of the device.

### 5.2 What this closes

Before the fix, a `hello` without an active match reset the backoff at once, so a server closing authenticated
lobby connections again and again (1013 under overload) made a browser retry every 0.4-0.6 s instead of backing
off. Likewise a match's `game_state` reset it at once. Now each such short connection counts as a failed attempt:
the delays grow to the cap exactly as for refused connections.

Worst case per browser: a connection that stays up just under 10 s each time, then is closed: about 10 s
connected plus a growing delay per cycle. Exactly 10 s connected then closed: at least 10 s + 0.375 s per cycle,
at most about 5.8 attempts per minute. Closed at once: the capped backoff, at most one attempt per 6 s.

### 5.3 Regression tests (`AppContext.test.jsx`)

| Test | Proves |
| --- | --- |
| "the backoff starts again only after 10 s of stable authenticated connection, and with a match its state" | lobby: hello alone and 9.999 s do not reset, 10 s does; match: state without 10 s, 10 s without state (or with another match's state) do not reset; both together (in either order) do |
| "repeated short-lived authenticated lobby connections keep the backoff growing" | 375, 750, 1500, 3000, then 6000 at the cap with the shortest spread; 9 s plus 1 s on two connections is not stable |
| "repeated 1013 closes right after authentication back off to the cap, in the lobby and in a match" | 1013 50 ms after hello (lobby, and match with its state) grows to the cap; a stable connection starts the next series from the start |
| "simultaneous reconnect signals give one attempt, and the new connection must earn its own stability" | two closes and two `online` events at once: one attempt, one token; the new connection does not inherit stability |
| "a successful connection clears an earlier refusal" (adjusted) | hello still clears the 4401 count (a later refusal is retried once); the delay now keeps growing because the connection was not stable |
| existing tests | delay formula and bounds, outage behaviour, terminal closes, cancellation on logout/unmount |

### 5.4 Staging check

Scenario 4 also with the throttled phone in the **lobby** (no match), DevTools network open: after repeated
1013 closes the attempts spread out to one per 6-10 s. Acceptance in 6.1.

---

## 6. Acceptance criteria and rollback triggers

### 6.1 Staging acceptance (all must hold)

Metrics are read from Admin > System health `performance` (the current minute) and the `dehla.perf` log line
each minute (`journalctl -u dehla-pakad | grep dehla.perf`). Values in milliseconds.

| Area | Criterion |
| --- | --- |
| Event loop | `event_loop.lag` p95 < 50, max < 250 in every minute; `event_loop.lag_over_250ms` = 0 |
| Game actions | `game.action` p95 < 150, max < 1000 (record the staging Atlas `db.*` p95 as the baseline; `game.action` p95 ≤ 3 × `db.update` p95) |
| Locks | `match_lock.hold` p95 < 100, max < 1000; `match_lock.wait` p95 < 100; `voice_lock.hold` p95 < 100 |
| Queues | `ws.outbox_depth_max` < 64 except during scenarios 4/10; `ws.memory_pressure` = 0; `ws.lane_overflow.*` = 0; `ws.inbound_too_large` = 0 |
| Slow clients | `ws.closed.slow_consumer` + `ws.closed.send_timeout` > 0 only during scenarios 4/10 (the throttled device) |
| Reconnection | Scenario 8: all devices reconnected within 15 s; no device more than one connection attempt per 6 s once at the cap (DevTools); section 5.4: repeated 1013 closes reach the 6-10 s spacing; no user above 10 attempts per minute |
| Correctness | 16/16 scenarios pass; every match completes; no duplicate action, payout, medal or XP award; `settlement_audit.py` exit 0 after every scenario; coin balances = start + ledger entries; no hidden card visible to a spectator or opponent |
| Voice | 10/10 desktop↔phone joins succeed (audio both ways within 10 s); every revocation (11-13) removes access within 2 s |
| Resources | Scenario 16: working-set memory growth < 50 MiB after the first 15 minutes; CPU of the service < 50 % of one core on average; no unhandled exception in the journal |
| Rollback | 3.5 rehearsed successfully |
| Real MongoDB | Section 1 suites: 0 failed, 0 errors, 0 skipped (step-down included) |

### 6.2 Production rollback triggers (after the approved v1.2.1 deployment)

Roll back the code with `rollback.sh` (to the v1.2.0 release) if any of these happens:

- any settlement in `pending`/`review` for more than 5 minutes, a duplicate payout, or a coin balance that does
  not match the ledger (`settlement_audit.py` exit ≠ 0 and not explained by a match in progress);
- any hidden card shown to a spectator or opponent, or a revoked user keeping access (game, spectator, admin or
  voice);
- a match frozen for all players for more than 30 s, or `event_loop.lag` max > 2000 in two consecutive minutes,
  or `event_loop.lag_over_250ms` > 10 in a minute;
- `ws.closed.slow_consumer` + `ws.closed.send_timeout` > 5 % of `ws.opened` over 15 minutes while networks are
  normal, or any user reconnecting more than 6 times a minute;
- voice join failures clearly above the v1.2.0 baseline (more than 1 in 5 attempts in the first hour);
- the service restarting on its own, or unhandled exceptions in the WebSocket path.

Revert only the protocol-limit drop-in (section 7.4) if legitimate clients are closed with 1009
(`ws.closed.client.1009` or `ws.inbound_too_large` > 0 with no abuse) and nothing else is wrong.

Watch closely for the first 2 hours after deployment (System health every 15 minutes), then daily for a week.

---

## 7. WebSocket protocol limits: systemd drop-in, verification, rollback

This replaces the `systemctl edit` variant in `release-v1.2.1-ws-hardening.md` section 1 (same content, exact
commands). The existing drop-ins (`release-guard.conf`, `admin-void-guard.conf`) do not touch `ExecStart`, so
this one combines with them.

### 7.1 Pre-check (read-only)

```bash
grep '^ExecStart=' /etc/systemd/system/dehla-pakad.service
# must be exactly:
# ExecStart=/opt/dehla-pakad/current/venv/bin/uvicorn server:app --host 127.0.0.1 --port 8000 --workers 1 --no-proxy-headers --timeout-graceful-shutdown 5 --log-level info
ls /etc/systemd/system/dehla-pakad.service.d/ 2>/dev/null
grep -l '^ExecStart' /etc/systemd/system/dehla-pakad.service.d/*.conf 2>/dev/null   # must print nothing
```

If the installed `ExecStart` differs, stop: build the drop-in line from the installed one plus the two options.

### 7.2 Install (staging now; production only at the approved v1.2.1 deployment, before `deploy.sh`)

```bash
sudo install -d -o root -g root -m 755 /etc/systemd/system/dehla-pakad.service.d
sudo tee /etc/systemd/system/dehla-pakad.service.d/ws-limits.conf > /dev/null <<'EOF'
# v1.2.1 WebSocket protocol limits (docs/staging-validation-v1.2.1.md, section 7).
# Largest legitimate client message: a 16 KiB voice offer. One Uvicorn worker, always.
[Service]
ExecStart=
ExecStart=/opt/dehla-pakad/current/venv/bin/uvicorn server:app --host 127.0.0.1 --port 8000 --workers 1 --no-proxy-headers --timeout-graceful-shutdown 5 --log-level info --ws-max-size 65536 --ws-max-queue 32
EOF
sudo chmod 644 /etc/systemd/system/dehla-pakad.service.d/ws-limits.conf
sudo systemd-analyze verify /etc/systemd/system/dehla-pakad.service   # no errors about ExecStart
sudo systemctl daemon-reload
```

No separate restart: the drop-in takes effect at the next start, which is the restart `deploy.sh` performs (with
its drain and checks). The drop-in is compatible with the v1.2.0 code too, so a failed deploy that falls back to
v1.2.0 still starts.

### 7.3 Verify (after the deploy's restart)

```bash
systemctl cat dehla-pakad | grep -A3 'ws-limits.conf'
systemctl show dehla-pakad -p ExecStart --no-pager | grep -o -- '--ws-max-size 65536 --ws-max-queue 32'
pgrep -af "uvicorn server:app" | grep -c -- "--workers 1 .*--ws-max-size 65536"     # 1

# Protocol check on loopback (no account, no data): a 70 KB first frame is refused with 1009,
# a normal-size bad auth message is answered with 4401 as before.
sudo -u dehla /opt/dehla-pakad/current/venv/bin/python - <<'EOF'
import asyncio, json, websockets
async def check(payload):
    async with websockets.connect("ws://127.0.0.1:8000/api/ws", max_size=None) as ws:
        await ws.send(payload)
        try:
            await asyncio.wait_for(ws.recv(), 5)
        except websockets.ConnectionClosed as closed:
            return closed.rcvd.code if closed.rcvd else None
print("oversized ->", asyncio.run(check(json.dumps({"type": "auth", "token": "x" * 70000}))))   # 1009
print("bad auth  ->", asyncio.run(check(json.dumps({"type": "auth", "token": "not-a-token"}))))  # 4401
EOF
```

Then a normal sign-in and a voice call from a phone (scenario 15).

### 7.4 Rollback of the drop-in only

Removes exactly one file. Never use `systemctl revert dehla-pakad` (it deletes every drop-in of the unit,
including `release-guard.conf`, `admin-void-guard.conf` and any `override.conf`), and never delete the
`dehla-pakad.service.d` folder.

```bash
D=/etc/systemd/system/dehla-pakad.service.d
ls -1 "$D" | tee /tmp/dropins-before.txt                       # record what is installed
systemctl show dehla-pakad -p ExecStartPre -p AssertPathExists --no-pager | tee /tmp/guards-before.txt
sudo rm -- "$D/ws-limits.conf"
sudo systemctl daemon-reload
ls -1 "$D" | diff /tmp/dropins-before.txt - # expect exactly one line: "< ws-limits.conf"
systemctl show dehla-pakad -p ExecStartPre -p AssertPathExists --no-pager | diff /tmp/guards-before.txt - && echo "guards unchanged"
systemctl show dehla-pakad -p ExecStart --no-pager | grep -c -- '--ws-max-size'      # 0
systemctl cat dehla-pakad | grep '^# /etc/systemd/system/dehla-pakad.service.d/'      # the other drop-ins, still listed
```

It takes effect at the next start. On production, restart only with the owner's approval, outside match hours,
after `sudo -u dehla /opt/dehla-pakad/current/venv/bin/python /opt/dehla-pakad/repo/deploy/scripts/active_matches.py
/opt/dehla-pakad/shared/backend.env` shows nothing in progress, or through the next `deploy.sh`/`rollback.sh`
(both drain first). A code rollback (`rollback.sh`) does not require removing the drop-in.

---

## 8. WebSocket origin check on `/api/ws`: audit and proposal (not implemented)

### 8.1 Current behaviour

`server.py` `ws_endpoint` accepts every WebSocket upgrade without looking at the `Origin` header, then requires
an `auth` message with a Clerk session token within 10 s (else 4401), verifies it (signature against the
JWKS of its own Clerk instance, expiry), looks up the profile (4428), restrictions (4423) and the single-session
record (4409/4401/1013) before it sends `hello`. CORS (`CORS_ORIGINS`) applies only to HTTP requests; browsers do
not apply CORS to WebSockets. Nginx forwards `Host` but no origin check either.

### 8.2 Does token authentication mitigate cross-origin WebSockets?

| Risk | Mitigated today? | Why |
| --- | --- | --- |
| Cross-site WebSocket hijacking (a page on another site opens a socket in the victim's browser and acts as the victim) | **Yes** | The attack relies on the browser attaching ambient credentials (cookies) to the upgrade. This server ignores cookies; it needs the session token in the first message, which a page on another origin cannot read (Clerk keeps it in the site's own origin). |
| Reading another user's data over such a socket | **Yes** | Nothing is sent before a valid token; `hello` and all state follow authentication. |
| A stolen token used from anywhere | No, and an origin check would not help | Non-browser clients can send any `Origin`. Mitigated by short token lifetime, single-session revocation and restrictions. |
| Resource use: any website can make its visitors' browsers open unauthenticated sockets to the game server, each held up to 10 s | **Partly** | Bounded by the 10 s auth timeout, the 64 KiB limit and Nginx limits, but they reach the application and count as connections. An origin check would refuse them at the upgrade. |
| Tokens of another environment | Yes, with separate Clerk applications | Signature check against each environment's own keys (section 2.2); `azp` is not checked (8.3). |

Conclusion: token authentication fully covers impersonation and data exposure; an origin allowlist is
defence in depth against unwanted cross-site connections, not a fix for an exploitable hole.

### 8.3 Proposal (separate change, needs approval; nothing changed in v1.2.1)

1. **Origin allowlist on `/api/ws`, before `accept()`**: if the request carries an `Origin` header, it must be
   the site's own origin (`https://` + the `Host` header Nginx forwards, `http://` for loopback development) or
   one of the existing `CORS_ORIGINS` entries; otherwise refuse the upgrade (HTTP 403, counted as
   `ws.refused_origin`). No new setting: `CORS_ORIGINS` already lists the trusted cross-origin browser sites
   (`http://localhost:3000` in development, empty in production and staging).
   - Requests **without** `Origin` stay allowed: browsers always send it on WebSocket upgrades, so this only
     admits non-browser clients, which are documented and needed: `backend/tests/test_multiuser_api.py`, the
     `tests/e2e_*.py` scripts, `backend/perf` tools and the section 7.3 check (Python `websockets`, no `Origin`).
     They still need a valid token.
   - Compatibility: production and staging browsers are same-origin (allowed); development with the React dev
     server on `localhost:3000` and the backend on `localhost:8000` is allowed through `CORS_ORIGINS`. No
     authentication change, no client change. Risk: a reverse-proxy setup that rewrites `Host` would refuse
     every browser; covered by a test with the Nginx headers and a staging check.
2. **Authorized-party check on session tokens** (`clerk_auth.verify_session_token`): Clerk puts the origin that
   obtained a browser session token in `azp`. Proposed: if `azp` is present, it must be the site's origin or a
   `CORS_ORIGINS` entry, else 401. Tokens without `azp` (minted by the Clerk Backend API, as the e2e scripts do)
   stay accepted. Compatibility impact: this affects HTTP and WebSocket authentication alike, so a misconfigured
   origin list would sign everyone out; it needs its own tests, a staging run and a release note. Until then,
   environment isolation relies on separate Clerk applications (2.2).

Both are listed as release follow-ups, not blockers for v1.2.1.
