# Deploying Dehla Pakad to the Hostinger VPS

Nginx serves the React build and proxies `/api` to a single Uvicorn process; Clerk handles sign-in; MongoDB
Atlas holds the data; coturn relays voice. Nothing here runs automatically. Deploy only after explicit
approval and a successful local test run (see `AGENTS.md`).

**Do not assume the VPS is empty.** Every command below either only reads, or skips itself when the thing
it would create already exists, or keeps a copy before replacing a file. When a check prints `STOP`, stop
and review before continuing.

| File | Goes to |
|---|---|
| `systemd/dehla-pakad.service` | `/etc/systemd/system/dehla-pakad.service` |
| `nginx/dehlapakad.tech.http-only.conf` | `/etc/nginx/sites-available/dehlapakad.tech` — until the certificate exists |
| `nginx/dehlapakad.tech.conf` | `/etc/nginx/sites-available/dehlapakad.tech` — the real site |
| `coturn/turnserver.conf.example` | `/etc/turnserver.conf` (fill in) |
| `coturn/certbot-deploy-hook.sh` | `/etc/letsencrypt/renewal-hooks/deploy/coturn.sh` |
| `scripts/deploy.sh`, `rollback.sh`, `backup.sh`, `active_matches.py` | run from `/opt/dehla-pakad/repo/deploy/scripts/` |

See also `docs/admin-security-deployment.md` (database scoping, old global indexes, proxy trust).

## 0. Confirm before the first deploy (read-only)

```bash
lsb_release -a; nproc; free -h; df -h /              # Ubuntu 24.04? RAM (the frontend build needs ~2 GB incl. swap), disk
ss -tlnp; ss -ulnp                                     # who listens on 22/80/443/3478/5349/8000
systemctl list-units --type=service --state=running   # nginx/apache/openlitespeed/docker/coturn/panels
ls -la /opt /etc/nginx/sites-enabled /etc/nginx/conf.d 2>/dev/null
grep -Rn "dehlapakad\|connection_upgrade" /etc/nginx 2>/dev/null
id dehla; ls -la /opt/dehla-pakad 2>/dev/null; systemctl status dehla-pakad 2>/dev/null | head -3
ls /etc/letsencrypt/live 2>/dev/null; ls -la /etc/turnserver.conf 2>/dev/null
node -v; corepack --version; yarn -v; python3.12 --version; git --version; mongodump --version 2>/dev/null
sudo ufw status verbose; sudo grep -E "^\s*Port " /etc/ssh/sshd_config /etc/ssh/sshd_config.d/* 2>/dev/null
```

Also confirm: the Hostinger template / control panel (some own ports 80/443) and Hostinger's panel firewall;
the VPS public IPv4 (and IPv6, if any) and the SSH port; whether an older deployment of dehlapakad.tech (or
its data) exists and what happens to it; DNS `dehlapakad.tech` and `www` A (AAAA only if IPv6 works)
records; MongoDB Atlas cluster, tier, backups, IP access list and a production `DB_NAME` separate from
development (and whether it already holds data — see the old-indexes note in
`docs/admin-security-deployment.md`); a Clerk **production** instance (section 7); where TURN runs.

## 1. Code on GitHub

The server deploys tags from GitHub, so the deployment files must be on the branch and tag it fetches.
Today they exist only on `feature/private-lobby-chat` (not on `main`). With approval: push the branch,
merge it into `main` (or deploy from the branch), then tag the tested commit, e.g. `v1.0.0`, and push
the tag.

## 2. One-time server setup (only what is missing)

Do **not** run `apt upgrade -y` on a shared box (it can restart other services); upgrade in a planned
maintenance window instead.

```bash
sudo apt update
sudo apt install -y nginx certbot python3.12 python3.12-venv git curl ufw   # apt skips installed ones
# MongoDB Database Tools (mongodump, mongorestore): install the Ubuntu package from mongodb.com
```

The service user and folders. Each line skips itself if the thing already exists, and prints STOP:

```bash
if id dehla >/dev/null 2>&1; then echo "STOP: user dehla already exists"; else
  sudo adduser --system --group --home /opt/dehla-pakad --shell /bin/bash dehla && sudo chmod 755 /opt/dehla-pakad; fi
# releases must be readable by Nginx (www-data serves the build); shared holds secrets and backups
for spec in "releases 755" "shared 750" "shared/backups 700"; do set -- $spec; d="/opt/dehla-pakad/$1"
  if [ -e "$d" ]; then echo "STOP: $d already exists"; else sudo install -d -o dehla -g dehla -m "$2" "$d"; fi
done
sudo test -d /var/www/certbot || sudo install -d -m 755 /var/www/certbot
if [ -e /opt/dehla-pakad/repo ]; then echo "STOP: /opt/dehla-pakad/repo already exists"; else
  sudo -u dehla git clone <github repo url> /opt/dehla-pakad/repo; fi     # private repo: a read-only deploy key
```

Node.js and Yarn 1. If `node -v` already shows 18, 20 or 22, keep it (other apps may depend on it):

```bash
command -v node >/dev/null || { curl -fsSL https://deb.nodesource.com/setup_22.x | sudo -E bash - && sudo apt install -y nodejs; }
# Yarn 1 for the dehla user: corepack if this Node has it, otherwise a global yarn 1
if command -v corepack >/dev/null; then sudo corepack enable && sudo -u dehla corepack prepare yarn@1.22.22 --activate
else sudo npm install -g yarn@1.22.22; fi
sudo -u dehla yarn -v    # must print 1.22.x
```

Let `dehla` run exactly these root commands without a password (real Ubuntu 24.04 paths). Create with
`sudo visudo -f /etc/sudoers.d/dehla`:

```
dehla ALL=(root) NOPASSWD: /usr/bin/systemctl restart dehla-pakad, /usr/bin/systemctl reset-failed dehla-pakad, /usr/bin/systemctl stop dehla-pakad, /usr/bin/systemctl reload nginx, /usr/sbin/nginx -t
```

Check: `sudo -u dehla sudo -n -l /usr/bin/systemctl restart dehla-pakad` prints the command. `reset-failed` lets a deploy or rollback restart the
service after systemd's start limit stopped it (otherwise the recovery restart would be refused too);
deploy.sh and rollback.sh check every entry before switching anything, so an older sudoers file without it
stops them safely at the pre-flight.

## 3. Secrets (server only, never in git)

```bash
sudo test -e /opt/dehla-pakad/shared/backend.env && echo "STOP: backend.env already exists" || \
  sudo install -o dehla -g dehla -m 600 /dev/null /opt/dehla-pakad/shared/backend.env
sudo -u dehla nano /opt/dehla-pakad/shared/backend.env      # fill in from backend/.env.example
```

Keep every line plain `NAME=value` (systemd does not allow comments after a value).

| Variable | Production value |
|---|---|
| `MONGO_URL` | Atlas connection string for the production cluster |
| `DB_NAME` | the production database name (letters, digits, `_`, `-`; not the development one) |
| `CLERK_PUBLISHABLE_KEY` / `CLERK_SECRET_KEY` | **live** keys (`pk_live_…`, `sk_live_…`); live keys put the app in the `live` data scope |
| `ADMIN_EMAIL` | verified email(s) that become admin on first sign-in |
| `CORS_ORIGINS` | leave empty (site and API share one domain) or `https://dehlapakad.tech` |
| `TRUSTED_PROXY_CIDRS` | `127.0.0.1/32` (Nginx connects over loopback) |
| `VOICE_TURN_URLS`, `VOICE_TURN_SHARED_SECRET`, `VOICE_TURN_CREDENTIAL_TTL_SECONDS` | written by section 8.10 (never typed) |
| `API_DOCS` | leave unset (API docs are off for live keys) |

Optional `/opt/dehla-pakad/shared/frontend.env` (same `install -m 600` way): only if the API is on a
different domain (`REACT_APP_BACKEND_URL=https://…`). Without it the site calls `/api` on its own domain.

## 4. Firewall (before the certificate, which needs port 80)

Look at what is allowed and what other services need **first**, and allow the real SSH port before
anything else (a wrong SSH rule locks you out). TURN ports are opened later, in section 8.

```bash
sudo ufw status verbose
SSH_PORT=22            # the port found in section 0
sudo ufw allow "$SSH_PORT/tcp"
sudo ufw allow 80/tcp && sudo ufw allow 443/tcp
# keep any rules other services on this box need; then, only if ufw was inactive:
sudo ufw status | grep -q "Status: active" || { sudo ufw default deny incoming && sudo ufw default allow outgoing && sudo ufw enable; }
```

Open the same ports in Hostinger's panel firewall if it is used. Port 8000 stays closed (Uvicorn listens
on 127.0.0.1 only). In Atlas, add the VPS public IP to the access list and remove `0.0.0.0/0`; use a
database user limited to the production database.

## 5. Backend service

```bash
if [ -e /etc/systemd/system/dehla-pakad.service ]; then echo "STOP: a dehla-pakad.service already exists"; else
  sudo cp /opt/dehla-pakad/repo/deploy/systemd/dehla-pakad.service /etc/systemd/system/ && sudo systemctl daemon-reload && sudo systemctl enable dehla-pakad; fi
```

It starts with the first deploy. Always exactly **one** worker: games, turn timers, matchmaking queues,
voice rooms and rate limits live in that process; never add `--workers 2` or run two copies. Port 8000
must be free (deploy.sh refuses to continue if something else listens there).

## 6. Nginx and SSL (two steps)

Neither step touches other sites. After each `nginx -t`, also check its output for **warnings**: a
"conflicting server name" is only a warning, `nginx -t` still passes, and Nginx would silently use the
other site.

```bash
NGX=/etc/nginx/sites-available/dehlapakad.tech; NGE=/etc/nginx/sites-enabled/dehlapakad.tech
# keep copies of anything already there (including a plain file in sites-enabled)
for f in "$NGX" "$NGE"; do [ -e "$f" ] && sudo cp -a "$f" "/root/$(basename "$(dirname "$f")")-dehlapakad.tech.bak"; done

# Step 1: port 80 only (no certificate files referenced)
sudo cp /opt/dehla-pakad/repo/deploy/nginx/dehlapakad.tech.http-only.conf "$NGX"
sudo ln -sfn "$NGX" "$NGE"
sudo nginx -t 2>&1 | tee /tmp/nginx-t.txt; grep -qi "conflicting server name" /tmp/nginx-t.txt && echo "STOP: another site uses this name"
sudo nginx -t && sudo systemctl reload nginx

# Certificate by webroot (edits no Nginx file); Nginx reloads automatically on every renewal
sudo certbot certonly --webroot -w /var/www/certbot -d dehlapakad.tech -d www.dehlapakad.tech \
  --deploy-hook "systemctl reload nginx"

# Step 2: the real site
sudo cp /opt/dehla-pakad/repo/deploy/nginx/dehlapakad.tech.conf "$NGX"
sudo nginx -t 2>&1 | tee /tmp/nginx-t.txt; grep -qi "conflicting server name" /tmp/nginx-t.txt && echo "STOP: another site uses this name"
sudo nginx -t && sudo systemctl reload nginx
sudo certbot renew --dry-run
```

Remove the `[::]` listen lines if the VPS has no IPv6. The site sends a report-only Content-Security-
Policy: after the first smoke test, open the browser console; when it shows no CSP reports (the inline
error-filter script in `index.html` will report until it is moved to a file), switch the header name to
`Content-Security-Policy`. `/api/` carries REST, the game/voice WebSocket (`/api/ws`, 1-hour read timeout)
and the Clerk relay (`/api/__clerk`). Text assets are gzip-compressed by this site's server block.

## 7. Clerk production instance

In the Clerk dashboard, create/confirm the production instance for `dehlapakad.tech`:

- Domain `dehlapakad.tech`; **proxy URL `https://dehlapakad.tech/api/__clerk`** (the backend relays Clerk's
  Frontend API there automatically when it has `pk_live_` keys, so no `clerk.` DNS record is needed). Add
  the email DNS records (SPF/DKIM) Clerk lists for sending mail from the domain.
- Allowed origins / redirect URLs for `https://dehlapakad.tech`.
- Email + password sign-in and verification as in development; email delivery verified.
- Copy the live keys into `backend.env` only. A production instance has its own users and the app keeps
  `live` data separate from `preview`, so production starts with no players from development.

## 8. Voice relay (TURN)

Voice is peer to peer (WebRTC mesh). STUN alone cannot connect every pair of networks: when both players
sit behind restrictive NATs (carrier-grade NAT on mobile data, many offices and schools), their direct
connection fails and that pair hears nothing. coturn on this VPS relays those pairs. Players that can
connect directly keep doing so; only failed pairs use the relay.

Nothing here runs automatically. Every step is run by hand, in order, by someone with sudo. Steps 8.1–8.9
do not touch the running game; only 8.10 restarts the backend, at zero activity.

**Prerequisite:** `/opt/dehla-pakad/repo` must be checked out at a release that contains this version of
`deploy/coturn/` (the commands below copy files from it).

| Port | Protocol | Purpose |
|---|---|---|
| 3478 | UDP and TCP | TURN (`turn:` URLs) |
| 5349 | TCP | TURN over TLS (`turns:`); uses the site's Let's Encrypt certificate |
| 61000–65535 | UDP | relay ports: one per allocation (`min-port` / `max-port`), above the kernel's ephemeral range |

Nothing listens on 5349/udp (`no-dtls`). Port 443 stays Nginx's.

### 8.1 Check first (read-only)

```bash
ip -brief addr                          # eth0's public IPv4/IPv6 must match external-ip / denied-peer-ip in the example
getent ahostsv4 dehlapakad.tech         # the same IPv4: TURN needs the VPS itself, not a CDN or proxy
sudo ss -lntup | grep -E ':(3478|5349) ' || echo "3478 and 5349 are free"
cat /proc/sys/net/ipv4/ip_local_port_range   # must end below 61000 (32768 60999 by default): no overlap with the relay range
sudo ufw status verbose                 # only look: this section never enables UFW
sudo openssl x509 -in /etc/letsencrypt/live/dehlapakad.tech/fullchain.pem -noout -subject -ext subjectAltName -enddate
systemctl list-timers certbot.timer --no-pager   # certificate renewal is scheduled
curl -s http://127.0.0.1:8000/api/internal/activity   # 8.10 restarts the backend: only at zero activity
```

In Hostinger's hPanel, open the VPS's firewall settings and note whether a firewall is active and which
rules it has (8.7 needs it). If the public addresses differ from those in
`deploy/coturn/turnserver.conf.example`, stop and correct the example in git first.

### 8.2 Install coturn without starting it

The package starts coturn as soon as it is installed, with its stock configuration. Mask the service first
so it cannot run until it is configured:

```bash
[ -e /etc/turnserver.conf ] && sudo cp -a /etc/turnserver.conf /root/turnserver.conf.pre-dehla
sudo systemctl mask coturn
sudo apt-get update
sudo apt-get install -y coturn
systemctl is-active coturn              # must print "inactive" (a "masked" notice from the package is expected)
id turnserver                           # the package created this user and group
systemctl cat coturn                    # read ExecStart and User; note any --log-file / -l option
```

A `--log-file` (`-l`) option in `ExecStart` overrides `log-file` in the configuration: coturn then logs to
that target (for `stdout`, the journal: `journalctl -u coturn`). Use that place in 8.6 and 8.11.

### 8.3 Generate the shared secret

The secret is created on the server and only ever read from this root-only file; it is never typed,
printed, put on a command line or committed:

```bash
sudo sh -c 'umask 077; test -s /root/turn_secret || openssl rand -hex 32 > /root/turn_secret'
sudo stat -c '%U:%G %a %s bytes' /root/turn_secret     # root:root 600 65 bytes
```

### 8.4 Install the configuration

```bash
sudo install -o root -g turnserver -m 640 /opt/dehla-pakad/repo/deploy/coturn/turnserver.conf.example /etc/turnserver.conf
sudo python3 - <<'EOF'
import pathlib, re
secret = pathlib.Path("/root/turn_secret").read_text().strip()
assert re.fullmatch(r"[0-9a-f]{64}", secret), "unexpected secret format"
conf = pathlib.Path("/etc/turnserver.conf")
text, count = re.subn(r"(?m)^static-auth-secret=REPLACE_WITH_A_LONG_RANDOM_SECRET$",
                      "static-auth-secret=" + secret, conf.read_text())
assert count == 1, "placeholder not found exactly once"
conf.write_text(text)
print("secret written")
EOF
sudo grep -c '^static-auth-secret=REPLACE' /etc/turnserver.conf    # must print 0
sudo stat -c '%U:%G %a' /etc/turnserver.conf                       # root:turnserver 640
sudo grep -E '^(external-ip|denied-peer-ip)=(189|2a02)' /etc/turnserver.conf   # compare with ip -brief addr
```

The file holds the secret: keep it `root:turnserver` mode 640. coturn reads it once at start; after any
change, `sudo systemctl restart coturn` (this drops calls that are being relayed; players rejoin voice).

### 8.5 TLS certificate and renewal

coturn runs as `turnserver`, which cannot read `/etc/letsencrypt`. The deploy hook gives it its own copy of
the site's certificate and is run by certbot after every renewal of **this** certificate:

```bash
sudo install -o root -g root -m 755 /opt/dehla-pakad/repo/deploy/coturn/certbot-deploy-hook.sh /etc/letsencrypt/renewal-hooks/deploy/coturn.sh
sudo RENEWED_LINEAGE=/etc/letsencrypt/live/dehlapakad.tech /etc/letsencrypt/renewal-hooks/deploy/coturn.sh   # first copy
sudo ls -l /etc/turnserver/certs/       # fullchain.pem 644 and privkey.pem 600, owned by turnserver
sudo openssl x509 -in /etc/turnserver/certs/fullchain.pem -noout -enddate
```

On renewal (certbot.timer, about every 60 days) the hook replaces both files atomically and restarts
coturn only if it is running; that restart drops calls being relayed at that moment. `certbot renew
--dry-run` checks renewal but does not run deploy hooks; the manual run above is the hook's test.

### 8.6 Log file and rotation

The log holds client IP addresses: rotate daily, keep 14 days, never copy it off the server. First check
that no installed rotation already covers this folder (a second entry for the same file is an error):

```bash
sudo install -d -o turnserver -g turnserver -m 750 /var/log/turnserver
grep -rls /var/log/turnserver /etc/logrotate.d/ || echo "no rotation yet"
```

Only if that printed `no rotation yet`:

```bash
sudo tee /etc/logrotate.d/coturn-dehla >/dev/null <<'EOF'
/var/log/turnserver/turn.log {
    daily
    rotate 14
    compress
    delaycompress
    missingok
    notifempty
    copytruncate
    su turnserver turnserver
}
EOF
sudo logrotate --debug /etc/logrotate.d/coturn-dehla      # dry run: must report no errors
```

(If a file was listed instead, read it and make sure it rotates `turn.log` and keeps at most 14 days.)

### 8.7 Firewall

Open exactly these ports, **in every firewall in front of the VPS**:

- **Hostinger hPanel firewall** (if active): accept incoming UDP 3478, TCP 3478, TCP 5349 and
  UDP 61000–65535 from any source. Keep the existing SSH, 80 and 443 rules.
- **UFW**: this section never runs `ufw enable` or changes UFW's defaults. Adding rules is safe whether
  UFW is active or not; while it is inactive they have no effect. Enabling UFW is section 4's job (SSH
  first) and is a separate change.

```bash
sudo ufw allow 3478/udp comment 'coturn'
sudo ufw allow 3478/tcp comment 'coturn'
sudo ufw allow 5349/tcp comment 'coturn TLS'
sudo ufw allow 61000:65535/udp comment 'coturn relay'
sudo ufw status verbose                 # Status must be what it was in 8.1
```

### 8.8 Start coturn and check it on the server

```bash
sudo systemctl unmask coturn
sudo systemctl enable --now coturn
systemctl is-active coturn              # active
sudo ss -lntup | grep turnserver        # tcp+udp 3478 and tcp 5349 (IPv4 and IPv6); nothing on udp 5349
sudo journalctl -u coturn -n 50 --no-pager | grep -iE 'error|cannot|failed' || echo "no errors at start"
sudo tail -n 20 /var/log/turnserver/turn.log
turnutils_stunclient -p 3478 189.72.179.172   # STUN answers with this client's mapped address
```

A short-lived test credential (5 minutes) for 8.9. It prints a username and a password derived from the
secret, never the secret itself:

```bash
sudo python3 - <<'EOF'
import base64, hashlib, hmac, pathlib, time
secret = pathlib.Path("/root/turn_secret").read_text().strip()
user = f"{int(time.time()) + 300}:selftest"
print("username:", user)
print("password:", base64.b64encode(hmac.new(secret.encode(), user.encode(), hashlib.sha1).digest()).decode())
EOF
```

(A relay test run on the VPS itself cannot pass: the configuration forbids relaying to the VPS's own
addresses, as intended. Test from outside.)

### 8.9 Test from outside, before players get TURN

On a device on **mobile data** (not the VPS, not the same network), open
https://webrtc.github.io/samples/src/content/peerconnection/trickle-ice/. Remove the default server, then
for each URL in turn add it with the test username and password from 8.8 (make a new pair if 5 minutes
have passed) and click **Gather candidates**:

| URL | Expected |
|---|---|
| `turn:dehlapakad.tech:3478?transport=udp` | a candidate of type `relay`, address 189.72.179.172, port 61000–65535 |
| `turn:dehlapakad.tech:3478?transport=tcp` | the same |
| `turns:dehlapakad.tech:5349?transport=tcp` | the same (TLS with the site certificate) |

No `relay` line, or a `701` error: check the firewall (8.7), the certificate (8.5) and the log
(`sudo tail -f /var/log/turnserver/turn.log` shows `401` for credential problems). Repeat from a network
that blocks UDP if one is available: only the TCP and TLS URLs should then produce a relay.

### 8.10 Give the backend the TURN settings

Only at zero activity (the backend restart drops every connection for a few seconds):

```bash
curl -s http://127.0.0.1:8000/api/internal/activity   # active_games 0, queued_players 0, not draining
sudo cp -a /opt/dehla-pakad/shared/backend.env /root/backend.env.pre-turn
sudo python3 - <<'EOF'
import pathlib
secret = pathlib.Path("/root/turn_secret").read_text().strip()
env = pathlib.Path("/opt/dehla-pakad/shared/backend.env")
keys = ("VOICE_TURN_URLS=", "VOICE_TURN_SHARED_SECRET=", "VOICE_TURN_CREDENTIAL_TTL_SECONDS=")
lines = env.read_text().splitlines()
replaced = sorted({line.split("=", 1)[0] for line in lines if line.startswith(keys)})
lines = [line for line in lines if not line.startswith(keys)] + [
    "VOICE_TURN_URLS=turn:dehlapakad.tech:3478?transport=udp,turn:dehlapakad.tech:3478?transport=tcp,turns:dehlapakad.tech:5349?transport=tcp",
    "VOICE_TURN_SHARED_SECRET=" + secret,
    "VOICE_TURN_CREDENTIAL_TTL_SECONDS=3600",
]
env.write_text("\n".join(lines) + "\n")
print("replaced existing:", replaced or "none")
EOF
sudo stat -c '%U:%G %a' /opt/dehla-pakad/shared/backend.env              # dehla:dehla 600
sudo grep -oE '^VOICE_TURN_[A-Z_]+=' /opt/dehla-pakad/shared/backend.env  # names only, three lines
sudo systemctl restart dehla-pakad
sleep 3; systemctl is-active dehla-pakad; curl -s http://127.0.0.1:8000/api/internal/activity
```

Players get TURN the next time they join voice. Keep `VOICE_TURN_CREDENTIAL_TTL_SECONDS` at 3600 (never below
600 in production; see 8.14).

### 8.11 Check that the relay is used in a real call

On two devices that could not hear each other before (ideally both on mobile data), open
`chrome://webrtc-internals` before joining voice, join, talk, and look at the connection to the other
player:

- `iceConnectionState` reaches `connected` or `completed` (before: `checking` → `failed`).
- In the stats, the `candidate-pair` that is selected/nominated and `succeeded` has a local candidate with
  `candidateType: relay`; its `relayProtocol` (`udp`, `tcp` or `tls`) and `url` show which TURN URL is used.
- `inbound-rtp` (kind audio): `packetsReceived` and `bytesReceived` keep rising on both sides, and
  `audioLevel` / `totalAudioEnergy` rise while the other person speaks.
- Players on good networks keep a `host` or `srflx` selected pair: TURN is only a fallback.

The app's own "Speaking" indicator measures the local microphone only; it does not prove the other side
hears anything.

### 8.12 Monitoring

- Voice uses about 40–50 kbit/s per direction. A relayed pair passes through the VPS in and out, both ways:
  about 200 kbit/s, roughly 90 MB per hour. Compare with the Hostinger plan's monthly allowance.
- Allocations and per-session byte counts: `sudo grep -cE 'ALLOCATE|closed' /var/log/turnserver/turn.log`,
  `sudo grep 'usage:' /var/log/turnserver/turn.log | tail`.
- Relay sockets in use now: `sudo ss -uanp | grep -c turnserver` (well below the 4,536 relay ports).
- Credential and quota refusals: `sudo grep -E ' 401 | 486 |expired' /var/log/turnserver/turn.log | tail`.
- Health: `systemctl status coturn --no-pager | head -12` (memory, CPU),
  `journalctl -u coturn --since -1h -p warning`, interface totals `ip -s link show eth0`.

### 8.13 Rollback

Each step stands alone; undo from the top:

```bash
# 1. Players stop getting TURN (next voice join); at zero activity:
sudo cp -a /root/backend.env.pre-turn /opt/dehla-pakad/shared/backend.env
sudo systemctl restart dehla-pakad
# 2. Stop the relay and keep it from starting:
sudo systemctl disable --now coturn && sudo systemctl mask coturn
# 3. Close the ports (and remove the same rules in hPanel):
sudo ufw delete allow 3478/udp; sudo ufw delete allow 3478/tcp; sudo ufw delete allow 5349/tcp; sudo ufw delete allow 61000:65535/udp
# 4. Optional, remove coturn entirely:
sudo apt-get purge -y coturn && sudo rm -f /etc/letsencrypt/renewal-hooks/deploy/coturn.sh /etc/logrotate.d/coturn-dehla
```

None of these touch game code, the database or Nginx. Keep `/root/turn_secret` until coturn is removed.

### 8.14 TURN credential lifetime and refresh

Each voice member gets a time-limited TURN credential (`VoiceService._ice_servers` in `backend/voice.py`),
valid for `VOICE_TURN_CREDENTIAL_TTL_SECONDS` (clamped to 60–3600 s; 8.10 sets 3600). **In production use at
least 600** (3600 recommended): shorter lifetimes leave less room for a delayed ping (a hidden tab's timers can
be slowed to one per minute). It is replaced before it expires:

- **When:** the refresh is due `margin` seconds before expiry, `margin = min(TTL / 2, max(TTL × 0.2, 60))`:
  720 s before expiry for 3600 (at 48 min), 120 s for 600, 30 s for 60.
- **How it is sent:** on that member's own WebSocket ping (the client pings every 25 s), the server sends
  `voice_ice_servers` with a new credential once the refresh is due. A client that is no longer connected
  sends no pings and is sent nothing; a ping after a sleeping tab wakes gets a fresh credential at once.
  A client can also ask (`voice_ice_refresh`) when its credential expires within 60 s, before it needs new
  relays (a new peer connection, a failed connection, the network coming back); the browser asks at most
  every 15 s, the server issues at most one credential per 10 s per member, and the normal message rate limit
  applies.
- **Clock independence:** `voice_joined` and `voice_ice_servers` carry `ice_expires_in` (remaining seconds).
  The browser turns it into a deadline on its own monotonic clock (`performance.now()`) when the message
  arrives, and every "is the credential stale?" decision uses that deadline, never `Date.now()`. A device
  whose clock is hours or days wrong therefore neither floods the server with requests nor misses the
  refresh. The absolute `ice_expires_at` (server time) is only used to tell which credential is newer.
- **What the browser does:** only a newer credential for the current voice session is accepted (duplicates,
  older ones and messages for an earlier session are ignored). Every open peer connection gets it through
  `setConfiguration()`, which is passed only the new `iceServers` and the current values of
  `iceTransportPolicy`, `bundlePolicy`, `rtcpMuxPolicy` and `iceCandidatePoolSize` (never `certificates` or
  `peerIdentity`); connections created later start with it.
  No connection is closed, recreated or renegotiated because of a refresh.
- **ICE restart:** a healthy connection is never restarted. `setConfiguration()` only affects candidates
  gathered from then on, so only the peer that makes offers restarts, and only connections that need it:
  - A connection that fails, or is found failed/disconnected when the network comes back, while the
    credential is **stale** does not restart with it. It asks for a new credential and waits; when the new
    one arrives it restarts with it (even if its state has meanwhile moved to `checking`; not if it has
    recovered to `connected`). No credential after 5 s: it asks once more; after another 5 s it restarts with
    the servers it has (direct paths may still work). Each failure waits at most once.
  - With a fresh credential, a failure restarts at once, once, as before.
  - A connection still `failed` when a newer credential arrives is restarted once per credential.
  - A restart requested while an offer/answer is in progress runs as soon as the signaling state is
    `stable` again.
- **Restart budget:** credential-related restarts (the three cases above that use a credential) are capped
  at **2 per peer connection in any hour**. A pair that cannot connect (TURN unreachable, both sides
  blocked) therefore stops retrying instead of looping; a new peer connection (rejoin, late joiner) starts
  with a full budget, and the budget refills an hour after each restart.
- **Existing relays:** coturn checks a credential's expiry when an allocation is created. Reading the coturn
  4.6.1 source, an existing allocation keeps its session key and is renewed after the credential expires, so
  a working relayed call needs no new credential and is left alone. This has **not** been verified against a
  running coturn here.
- **Without TURN** (`VOICE_TURN_URLS` or `VOICE_TURN_SHARED_SECRET` empty): nothing is refreshed, neither
  `ice_expires_at` nor `ice_expires_in` is sent, nothing is deferred or budgeted, and voice behaves exactly as
  before (STUN and direct connections).

Must be verified once coturn runs (8.9–8.11), before relying on it:

1. A relayed call kept open for longer than the TTL (more than 70 minutes with 3600) keeps its audio, and
   `chrome://webrtc-internals` shows no ICE restart for it.
2. A player who joins voice after the first refresh connects through the relay to members who were in
   voice before it (their new connection uses the refreshed credential).
3. A relayed connection forced to fail after the refresh (for example by switching networks) recovers
   through the relay after its ICE restart.
4. Firefox and Safari accept `setConfiguration()` with new ICE servers (Chrome does). If a browser rejects
   it, its existing calls are unaffected and its new connections still use the latest credential; only an
   ICE restart of an existing connection would then use the old one.
5. With TURN made unreachable on purpose (block its ports for a test pair), a failing pair stops after at
   most two restarts in an hour (`chrome://webrtc-internals` and the coturn log show no further attempts).

## 9. Deploy

1. Locally: all tests pass; the tag is pushed (section 1).
2. On the VPS, put the checkout on the tag (so the scripts that run are that release's scripts), then deploy:

```bash
sudo -u dehla git -C /opt/dehla-pakad/repo fetch --tags origin
sudo -u dehla git -C /opt/dehla-pakad/repo checkout --detach v1.0.0
sudo -u dehla /opt/dehla-pakad/repo/deploy/scripts/deploy.sh v1.0.0
# the very first deploy on this server: add --first-deploy (see below)
```

`deploy.sh`: takes a lock (one deploy/rollback at a time); checks `backend.env`, that `current` is a
symlink, the tools, every sudo permission, that port 8000 is free or held by this service, and that the
checkout is clean and exactly at the tag; builds the release (marked `INCOMPLETE` until the build succeeds,
backend from `requirements-prod.txt`); checks that nothing is in progress (`active_matches.py`: active
matches, public lobbies and rooms that are starting from the database, plus players waiting in the
in-memory matchmaking queue (or moving between it and a public lobby) and live games from the running
backend's loopback-only `/api/internal/activity`, read before and after the database so nothing moving
between the two is missed; anything found in the database always counts, even when the queue cannot be
read; the database is always read from the primary, whatever `MONGO_URL` says, and without a reachable
primary the check fails; if the database cannot be checked, it refuses with no override); takes a verified backup; asks for
confirmation; **drains** the running backend (loopback-only `POST /api/internal/drain`: new matchmaking
joins and game starts get "The server is restarting for an update", and no public lobby is formed, until
the restart; private rooms can still be created, joined and edited, since they survive a restart). The
drain is a 5-minute lease that a background heartbeat renews every minute while the script runs, so it
cannot lapse during a typed confirmation; it is lifted at once if the script stops before restarting, and
if the script is killed outright the heartbeat stops within a second and the drain lapses within 5
minutes. The backend names each continuous drain (`drain_id`): the final check and a last renewal right
before switching must both see the drain this run started, so a lapse or a backend that restarted in
between stops the deploy with nothing switched (never overridden; run it again). Renewals carry that id
and can only extend that same drain: a late renewal (after a lift, a lapse or in a restarted backend) is
refused and never starts a new one. When a drain ends without a restart (an aborted run, or a lapse), the
backend re-runs matchmaking at once for players who were put back in the queue meanwhile. **checks again right
before switching** (the
backup and the prompt can take minutes, and the drain means nothing new can begin after this check);
switches `current`; restarts (clearing a systemd start-limit "failed" state first, with `reset-failed`);
and health-checks that the service is active, **runs from the new release
folder** and answers on `/api/`. Only then is the release marked `DEPLOYED`. If the restart fails or the
new release is unhealthy, it is marked `FAILED`, `current` is switched back **and the previous release is
started again** (on the very first deploy the service is stopped instead).

A backend that is not running at all counts as "no queue and nothing to drain" (no process holds one);
active matches and lobbies are still checked in the database. A running backend that cannot report its
queue or cannot be drained (for example the release before this kit, which has neither endpoint) is
refused unless `--queue-unknown` is given; that flag only accepts the case where the database shows
nothing in progress.

Overrides are command-line flags only, never environment variables (an inherited `ALLOW_ACTIVE` or
`SKIP_BACKUP` is ignored with a warning), each covers one case only, and each needs a typed confirmation.
Every confirmation, including the y/N before switching, is read from the terminal (`/dev/tty`), never from
stdin: piped input, here-documents, `yes` or environment variables cannot answer it, and without a terminal
(cron, CI, `ssh host cmd` without `-t`) deploy.sh and rollback.sh refuse before doing anything.

- `--allow-active`: restart even though matches, lobbies or queued players are in progress (type
  `RESTART DURING PLAY`).
- `--queue-unknown`: the database shows nothing in progress, but the running backend cannot report or
  drain its matchmaking queue (type `QUEUE UNKNOWN`). **That backend's in-memory matchmaking queue is
  lost**: everyone waiting in it is dropped by the restart and has to search again. A match could also
  still start in the last seconds before the restart (it resumes from the database afterwards). It never
  overrides matches, lobbies or starting rooms found in the database, and never a failed database check.
- `--skip-backup`: no backup before switching (type `NO BACKUP`).
- `--first-deploy`: required, and only accepted, while no release has ever been live on this server.
  After the build it has you stop the old backend, checks processes and recent database writes, and
  needs `OLD BACKEND STOPPED` typed (procedure below).
- A failed database check, and a drain that lapsed or was lost, are never overridden.

**First deploy over the existing production backend** (one that runs outside this layout and has none of
this kit's activity or drain endpoints): do it in an announced maintenance window.

1. Run `deploy.sh <tag> --first-deploy` while the old backend is still serving. The checks and the build
   run first (several minutes); the site stays up meanwhile.
2. When it says "first deploy: stop the old backend now", stop every older backend of the site (on this
   server and on any other host using this database). Its in-memory matchmaking queue is lost at that
   moment: everyone waiting has to search again. Matches it was running stay "active" in the database and
   **block the deploy** (only `--allow-active` with `RESTART DURING PLAY` overrides; the new backend then
   resumes them), so let them finish before you stop it. Press Enter.
3. The script lists processes that look like another backend (`uvicorn`, `gunicorn`, `hypercorn`,
   `server:app`, all users) and watches the database for 20 seconds: only a running backend stores games
   (every move and every turn timer), so any game written in that window stops the deploy ("a backend of
   this site is still running somewhere"). A database that cannot be checked also stops it.
4. Type `OLD BACKEND STOPPED`. Port 8000 must now be free. Then the usual checks, backup, confirmation and
   switch follow. With the old backend stopped nothing answers on port 8000, so `--queue-unknown` is not
   needed and the printed counts end in `backend_in_memory=0`.

Neither the process list nor the database watch can prove that nothing else exists (a backend idle with
no games writes nothing, and the list cannot see other hosts or, with `hidepid`, other users): the typed
confirmation is the safeguard, the checks catch the common mistakes. The watch compares the server's
clock with the timestamps the old backend stored; a backend on another host with a clock far off would be
missed.
3. Smoke test: open the site, sign in, confirm the green "Online" status (WebSocket), create a private
   room, add bots, finish a short bot match, check Admin > System health shows all indexes healthy, and
   `journalctl -u dehla-pakad -n 200` has no errors.

What a restart does (by design, safe to repeat): every WebSocket reconnects after a few seconds (the
service closes them within 5 s on stop); retired role names are rewritten; stake entries held for games
that never started are refunded; rooms stuck in "starting" return to the lobby; **public lobbies are
deleted** and players waiting in the matchmaking queue are dropped (the queue is in memory); active games
resume from the database, and a turn whose deadline passed during the restart is auto-played — which is why
deploys wait for an empty table.

## 10. Rollback

```bash
sudo -u dehla /opt/dehla-pakad/repo/deploy/scripts/rollback.sh --list   # releases with ok / FAILED / INCOMPLETE
sudo -u dehla /opt/dehla-pakad/repo/deploy/scripts/rollback.sh /opt/dehla-pakad/releases/<folder>
```

Only releases that were live before (`DEPLOYED`) can be rolled back to; a release that was built but never
switched to, or that failed, is refused (go forward with `deploy.sh` instead). Without a folder it picks
the newest earlier live release, shows it and asks. Like a deploy it waits for an empty table, drains the
running backend and checks again right before switching (overrides as for a deploy: `--allow-active` or
`--queue-unknown`, each with its typed confirmation). If the
target does not come up healthy, it is marked `FAILED` and the release that was running is restored. A
`FAILED` mark is permanent: if the cause was passing (for example a short database outage) and that release
is known to be good, remove its `FAILED` file by hand before trying it again.
Code-only: newer releases add fields, collections and indexes that older code ignores.
Database recovery (only for confirmed corruption): stop the backend; take a fresh dump of the current state
(`backup.sh`); restore the chosen archive into a scratch database and check it; then restore into
production with `--drop`, limited to the affected collections with `--nsInclude "<db>.<collection>"`, in a
maintenance window; start the backend and check Admin > System health.

## 11. Backups and restore drill

- `deploy.sh` takes a verified `mongodump` before every switch. Schedule a daily one in the quietest hour
  (crontab of `dehla`):
  `30 4 * * * /opt/dehla-pakad/repo/deploy/scripts/backup.sh daily 2>&1 | logger -t dehla-backup`
  (read it with `journalctl -t dehla-backup`). Daily and pre-deploy dumps are kept separately (newest 14
  and 10).
- Each dump is checked with `gzip -t` and `mongorestore --dryRun` before it counts. That proves the archive is
  intact and readable by mongorestore; it does **not** prove the documents insert, the indexes rebuild, or
  that nothing is missing — only the restore drill below proves that.
- A dump of one database is **not** point-in-time: writes during the dump can leave collections slightly
  out of step. **Atlas cluster snapshots are the primary, consistent backup** — turn them on (availability
  depends on the tier). The VPS dumps are a secondary copy.
- Copy the VPS dumps off the server (e.g. `rclone copy /opt/dehla-pakad/shared/backups remote:dehla-backups`
  from a daily cron); the VPS keeps only the newest 14.
- Restore drill before inviting users: restore the newest archive into a scratch database
  (`mongorestore … --nsInclude "<db>.*" --nsFrom "<db>.*" --nsTo "<scratch>.*"`), check it opens, then
  drop the scratch database.

## 12. Logs and monitoring

- Backend: `journalctl -u dehla-pakad -f`. Uvicorn's access log always shows `127.0.0.1` (Nginx is the
  client); real client addresses are in the Nginx log and are what the app's rate limits use.
- Nginx: `/var/log/nginx/access.log`, `error.log` (rotated by logrotate).
- coturn: `/var/log/turnserver/turn.log` (or the journal, `journalctl -u coturn`, if the packaged unit sets
  `--log-file`; see section 8.2). Monitoring: section 8.12.
- An external uptime check on `https://dehlapakad.tech/api/` (returns `{"message":"Dehla Pakad API"}`).
- Admin > System health: index status, process uptime, connections.
