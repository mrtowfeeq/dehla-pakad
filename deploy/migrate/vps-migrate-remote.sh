#!/usr/bin/env bash
# Remote half of the VPS migration toolkit (deploy/migrate/migrate-vps.ps1 uploads and runs it as root).
#
#   bash vps-migrate-remote.sh <command> [--dry-run] [--name value ...]
#
# One file for both servers. Commands for the old server end in -source, for the new one in -dest.
# Lines starting with "@@" are facts for migrate-vps.ps1 (@@KEY=value); everything else is for the operator.
# Never prints secrets: backend.env is only checksummed and its key NAMES listed.
#
# It reuses the deploy kit: deploy.sh (--first-deploy) builds, backs up, checks that no other backend writes
# to the database and switches; backup.sh takes and verifies dumps; active_matches.py, settlement_audit.py
# and maintenance_recovery.py report activity, settlements and maintenance. Nothing here edits application
# code or the database (maintenance changes go through maintenance_recovery.py and need a typed confirmation).
set -euo pipefail
umask 077
cd /   # the ssh user's home is not readable by the dehla user (corepack, git and python look at the cwd)

BASE=/opt/dehla-pakad
SHARED="$BASE/shared"
REPO="$BASE/repo"
SERVICE=dehla-pakad
UNIT=/etc/systemd/system/dehla-pakad.service
DROPINS=/etc/systemd/system/dehla-pakad.service.d
WORK=/root/dehla-migrate
VALIDATE="$BASE/migrate-validate"   # destination only: the pre-cutover build (never served, never started)
PORT=8000

CMD="${1:-}"; shift || true
DRY=0; DOMAIN=dehlapakad.tech; OWNER=""; FILE=""; SHA=""; REVISION=""; REF=""
SRC_IP4=""; DST_IP4=""; SRC_IP6=""; DST_IP6=""; SSH_PORT=22; NODE_MAJOR=""; WITH_COTURN=0; TIMEOUT_MIN=60
while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run) DRY=1 ;;
    --domain) DOMAIN="$2"; shift ;;
    --owner) OWNER="$2"; shift ;;
    --file) FILE="$2"; shift ;;
    --sha256) SHA="$2"; shift ;;
    --revision) REVISION="$2"; shift ;;
    --ref) REF="$2"; shift ;;
    --src-ip4) SRC_IP4="$2"; shift ;;
    --dst-ip4) DST_IP4="$2"; shift ;;
    --src-ip6) SRC_IP6="$2"; shift ;;
    --dst-ip6) DST_IP6="$2"; shift ;;
    --ssh-port) SSH_PORT="$2"; shift ;;
    --node-major) NODE_MAJOR="$2"; shift ;;
    --with-coturn) WITH_COTURN="$2"; shift ;;
    --timeout-min) TIMEOUT_MIN="$2"; shift ;;
    *) echo "ERROR: unknown option $1" >&2; exit 2 ;;
  esac
  shift
done

fail() { echo "ERROR: $*" >&2; exit 1; }
warn() { echo "!!! WARNING: $*" >&2; }
fact() { echo "@@$1=$2"; }
say()  { echo "== $*"; }
# Every change goes through run: with --dry-run it is only printed.
run()  { if [[ $DRY -eq 1 ]]; then echo "[dry-run] $*"; else "$@"; fi; }
as_dehla() { run sudo -u dehla -H "$@"; }

[[ $EUID -eq 0 ]] || fail "run as root (migrate-vps.ps1 runs it with sudo)"
[[ "$DOMAIN" =~ ^[A-Za-z0-9.-]+$ ]] || fail "bad domain"
for v in "$SRC_IP4" "$DST_IP4"; do [[ -z "$v" || "$v" =~ ^[0-9.]+$ ]] || fail "bad IPv4 $v"; done
for v in "$SRC_IP6" "$DST_IP6"; do [[ -z "$v" || "$v" =~ ^[0-9a-fA-F:]+$ ]] || fail "bad IPv6 $v"; done
[[ "$SSH_PORT" =~ ^[0-9]+$ ]] || fail "bad ssh port"
[[ -z "$REVISION" || "$REVISION" =~ ^[0-9a-f]{40}$ ]] || fail "revision must be a full commit hash"
[[ -z "$REF" || "$REF" =~ ^[A-Za-z0-9._/-]+$ ]] || fail "bad ref"
[[ -z "$OWNER" || "$OWNER" =~ ^[a-z_][a-z0-9_-]*$ ]] || fail "bad owner"
[[ -z "$FILE" || "$FILE" =~ ^[A-Za-z0-9._/-]+$ ]] || fail "bad file name"

install -d -m 700 "$WORK"

owner_home() { getent passwd "$1" | cut -d: -f6; }
# The ssh user's private drop folder: scp -3 moves files between the two servers through it.
drop_dir() { local h; h="$(owner_home "$OWNER")"; [[ -n "$h" ]] || fail "unknown user $OWNER"; echo "$h/.dehla-migrate"; }

app_python() {  # a venv that has the backend's libraries (live release first, then the validation build)
  if [[ -x "$BASE/current/venv/bin/python" ]]; then echo "$BASE/current/venv/bin/python"
  elif [[ -x "$VALIDATE/venv/bin/python" ]]; then echo "$VALIDATE/venv/bin/python"
  else echo ""; fi
}
app_dir() { if [[ -d "$BASE/current/backend" ]]; then echo "$BASE/current"; else echo "$VALIDATE"; fi; }

names_in() {  # names_in <dir> [glob]: file names in a folder, one per line, sorted (none: nothing)
  local f; for f in "$1"/${2:-*}; do [[ -e "$f" ]] && basename "$f"; done | sort
  return 0
}
dropin_list() { names_in "$DROPINS"; }
comma_list() { paste -sd, -; }

# The site file is found by its server_name, not by its file name: production calls it "dehla-pakad".
serves_domain() {  # serves_domain <file>: a server_name directive in it lists exactly $DOMAIN
  [[ -f "$1" ]] || return 1
  sed -E 's/(^|[[:space:]])#.*//' "$1" | tr '\n' ' ' | tr ';{}' '\n' |
    awk -v d="$DOMAIN" '$1 == "server_name" { for (i = 2; i <= NF; i++) if ($i == d) found = 1 } END { exit !found }'
}
enabled_sites() {  # enabled_sites domain|other: names in sites-enabled that serve the domain / the rest
  local n
  while IFS= read -r n; do
    if serves_domain "/etc/nginx/sites-enabled/$n"; then [[ "$1" == domain ]] && echo "$n"
    else [[ "$1" == other && "$n" != default ]] && echo "$n"; fi
  done < <(names_in /etc/nginx/sites-enabled)
  return 0
}
plain_name() { [[ "$1" =~ ^[A-Za-z0-9_][A-Za-z0-9._-]*$ ]]; }

rewrite_addresses() {  # rewrite_addresses <file>: old public addresses -> new ones (no new IPv6: the line goes)
  local before; before="$(mktemp -p "$WORK")"; cp "$1" "$before"
  local old4="(^|[^0-9.])${SRC_IP4//./\\.}(\$|[^0-9.])"   # each replacement runs twice for "old/old"
  sed -i -E -e "s/$old4/\1$DST_IP4\2/g" -e "s/$old4/\1$DST_IP4\2/g" "$1"
  if [[ -n "$SRC_IP6" ]]; then
    local old6="(^|[^0-9A-Fa-f:])$SRC_IP6(\$|[^0-9A-Fa-f:])"
    if [[ -n "$DST_IP6" ]]; then sed -i -E -e "s/$old6/\1$DST_IP6\2/gI" -e "s/$old6/\1$DST_IP6\2/gI" "$1"; else sed -i -E "/$old6/Id" "$1"; fi
  fi
  diff -u "$before" "$1" | grep -E '^[-+][^-+]' | sed -E 's/(static-auth-secret=).*/\1<hidden>/' || true
  rm -f "$before"
  if grep -qF "$SRC_IP4" "$1"; then fail "the old public address is still in $(basename "$1")"; fi
}

unit_state() { systemctl "$1" "$2" 2>/dev/null || true; }   # unit_state is-active|is-enabled <unit>

guard_lines() { systemctl cat "$SERVICE" 2>/dev/null | grep -E '^(ExecStartPre|AssertPathExists|ExecStart)=' || true; }
emit_guards() {
  local i=0 line
  while IFS= read -r line; do i=$((i + 1)); fact "GUARD_$i" "$line"; done < <(guard_lines)
  fact GUARD_COUNT "$i"
  fact DROPINS "$(dropin_list | comma_list)"
}

env_facts() {
  if [[ -f "$SHARED/backend.env" ]]; then
    fact ENV_SHA256 "$(sha256sum "$SHARED/backend.env" | cut -d' ' -f1)"
    fact ENV_KEYS "$(grep -oE '^[A-Z0-9_]+=' "$SHARED/backend.env" | tr -d '=' | sort | tr '\n' ',' | sed 's/,$//')"
  else
    fact ENV_SHA256 none
  fi
}

maintenance_facts() {  # state and mode as stored in the database (read-only)
  local py; py="$(app_python)"
  [[ -n "$py" && -f "$SHARED/backend.env" ]] || { fact MAINT_STATE unknown; return 0; }
  sudo -u dehla "$py" - "$SHARED/backend.env" <<'EOF' || echo "@@MAINT_STATE=unknown"
import sys
from dotenv import dotenv_values
from pymongo import MongoClient
c = dotenv_values(sys.argv[1], interpolate=False)
env = "live" if str(c.get("CLERK_PUBLISHABLE_KEY", "")).startswith("pk_live_") else "preview"
client = MongoClient(c["MONGO_URL"], serverSelectionTimeoutMS=10000)
d = client[c["DB_NAME"]].admin_state.find_one({"_id": f"{env}:maintenance"}, {"state": 1, "mode": 1}) or {}
print(f"@@MAINT_ENV={env}")
print(f"@@MAINT_STATE={d.get('state', 'operational')}")
print(f"@@MAINT_MODE={d.get('mode', 'drain')}")
client.close()
EOF
}

activity_json() { curl -fsS --max-time 5 "http://127.0.0.1:$PORT/api/internal/activity" 2>/dev/null || echo "{}"; }

service_facts() {
  fact SERVICE_ACTIVE "$(systemctl is-active "$SERVICE" 2>/dev/null || true)"
  fact SERVICE_ENABLED "$(systemctl is-enabled "$SERVICE" 2>/dev/null || true)"
  fact UVICORN_PROCS "$(pgrep -fc 'uvicorn server:app' || true)"
  fact PORT_8000 "$(ss -Htln "sport = :$PORT" | wc -l)"
}

# ---------------------------------------------------------------------------------------------------- source
inspect_source() {
  say "old server (read-only)"
  # shellcheck source=/dev/null
  . /etc/os-release; fact OS "$ID $VERSION_ID"
  [[ -L "$BASE/current" ]] || fail "$BASE/current is not a symlink: this does not look like the production layout"
  fact RELEASE "$(readlink -f "$BASE/current")"
  fact REVISION "$(cat "$BASE/current/REVISION")"
  fact REPO_HEAD "$(git -c safe.directory="$REPO" -C "$REPO" rev-parse HEAD)"
  fact REPO_CLEAN "$([[ -z "$(git -c safe.directory="$REPO" -C "$REPO" status --porcelain)" ]] && echo yes || echo no)"
  fact TAG "$(git -c safe.directory="$REPO" -C "$REPO" describe --tags --exact-match "$(cat "$BASE/current/REVISION")" 2>/dev/null || echo none)"
  fact ORIGIN "$(git -c safe.directory="$REPO" -C "$REPO" remote get-url origin)"
  service_facts
  fact UVICORN_ARGS "$(pgrep -af 'uvicorn server:app' | head -1 | cut -d' ' -f2-)"
  emit_guards
  env_facts
  fact FRONTEND_ENV "$([[ -f "$SHARED/frontend.env" ]] && echo yes || echo no)"
  fact GUARD_COPY "$([[ -f "$SHARED/guards/release_compat.py" ]] && echo yes || echo no)"
  local site; site="$(enabled_sites domain | comma_list)"
  fact NGINX_SITE "$site"
  if [[ -n "$site" && "$site" != *,* ]]; then
    fact NGINX_FILE "$(readlink -f "/etc/nginx/sites-enabled/$site")"
    fact NGINX_LISTEN6 "$(grep -qE '^[[:space:]]*listen[[:space:]]+\[' "/etc/nginx/sites-enabled/$site" && echo yes || echo no)"
  fi
  if [[ -f "/etc/letsencrypt/live/$DOMAIN/fullchain.pem" ]]; then
    fact CERT_END "$(openssl x509 -noout -enddate -in "/etc/letsencrypt/live/$DOMAIN/fullchain.pem" | cut -d= -f2)"
  else fact CERT_END none; fi
  fact COTURN_ACTIVE "$(unit_state is-active coturn)"
  fact COTURN_ENABLED "$(unit_state is-enabled coturn)"
  fact COTURN_CONF "$([[ -f /etc/turnserver.conf ]] && echo yes || echo no)"
  fact UFW "$(ufw status 2>/dev/null | head -1 | sed 's/Status: //')"
  fact NODE_MAJOR "$(node -v 2>/dev/null | sed -E 's/^v([0-9]+).*/\1/' || echo none)"
  fact YARN "$(sudo -u dehla -H yarn -v 2>/dev/null || echo none)"
  fact CRONTAB "$(crontab -u dehla -l >/dev/null 2>&1 && echo yes || echo no)"
  fact SUDOERS "$(names_in /etc/sudoers.d 'dehla*' | comma_list)"
  fact DEHLA_SSH "$([[ -d $BASE/.ssh ]] && echo yes || echo no)"
  fact BACKUPS "$(names_in "$SHARED/backups" | wc -l)"
  fact ADDRESSES "$(ip -o addr show scope global | awk '{print $4}' | cut -d/ -f1 | tr '\n' ',' | sed 's/,$//')"
  fact ACTIVITY "$(activity_json)"
  maintenance_facts
}

bundle_source() {
  [[ -n "$OWNER" ]] || fail "--owner needed"
  local stage="$WORK/stage" out="$WORK/config.tar.gz" drop site file
  site="$(enabled_sites domain)"
  [[ -n "$site" && "$site" != *$'\n'* ]] || fail "expected exactly one enabled Nginx site for $DOMAIN, found: ${site:-none}"
  file="$(readlink -f "/etc/nginx/sites-enabled/$site")"
  { plain_name "$site" && plain_name "$(basename "$file")"; } || fail "unexpected Nginx site file name: $site -> $file"
  say "collecting configuration (old server)"
  run rm -rf "$stage"; run install -d -m 700 "$stage/meta"
  local list=(
    "$SHARED/backend.env" "$SHARED/frontend.env" "$SHARED/guards" "$SHARED/backups"
    "$UNIT" "$DROPINS" "/etc/letsencrypt" "/var/www/certbot"
    "/etc/turnserver.conf" "/etc/default/coturn" "/etc/turnserver" "$BASE/.ssh"
  )
  local present=() p
  for p in "${list[@]}"; do [[ -e "$p" ]] && present+=("${p#/}"); done
  for p in /etc/sudoers.d/dehla*; do [[ -e "$p" ]] && present+=("${p#/}"); done
  [[ $DRY -eq 1 ]] && { echo "[dry-run] would archive: ${present[*]} and the Nginx site $file (enabled as $site)"; return 0; }
  printf '%s\n' "${present[@]}" > "$stage/meta/files.txt"
  git -c safe.directory="$REPO" -C "$REPO" bundle create "$stage/meta/repo.bundle" --all 2>/dev/null
  crontab -u dehla -l > "$stage/meta/dehla.crontab" 2>/dev/null || true
  ufw show added 2>/dev/null | grep -E '^ufw ' > "$stage/meta/ufw-added.txt" || true
  ufw status 2>/dev/null | head -1 > "$stage/meta/ufw-status.txt" || true
  unit_state is-active coturn > "$stage/meta/coturn-active.txt"
  unit_state is-enabled coturn > "$stage/meta/coturn-enabled.txt"
  cp "$file" "$stage/meta/nginx-site.conf"
  printf '%s\n%s\n' "$site" "$(basename "$file")" > "$stage/meta/nginx-site-names.txt"   # enabled name, file name
  cat "$BASE/current/REVISION" > "$stage/meta/revision.txt"
  git -c safe.directory="$REPO" -C "$REPO" remote get-url origin > "$stage/meta/origin.txt"
  guard_lines > "$stage/meta/guards.txt"
  dropin_list > "$stage/meta/dropins.txt"
  tar -C / -czpf "$WORK/payload.tar.gz" --numeric-owner -T "$stage/meta/files.txt"
  tar -C "$stage" -czf "$out" meta -C "$WORK" payload.tar.gz
  rm -f "$WORK/payload.tar.gz"; rm -rf "$stage"
  drop="$(drop_dir)"; install -d -o "$OWNER" -m 700 "$drop"
  install -o "$OWNER" -m 600 "$out" "$drop/config.tar.gz"; rm -f "$out"
  fact BUNDLE "$drop/config.tar.gz"
  fact BUNDLE_SHA256 "$(sha256sum "$drop/config.tar.gz" | cut -d' ' -f1)"
  fact BUNDLE_SIZE "$(du -h "$drop/config.tar.gz" | cut -f1)"
}

maintenance_on_source() {
  local py; py="$(app_python)"
  maintenance_facts | tee "$WORK/maint.txt"
  if grep -q '^@@MAINT_STATE=active' "$WORK/maint.txt"; then
    grep -q '^@@MAINT_MODE=drain' "$WORK/maint.txt" || fail "maintenance is active in PAUSE mode; this toolkit needs drain mode. Resume the matches and change it in Admin > Maintenance first."
    say "maintenance already active in drain mode"; return 0
  fi
  grep -q '^@@MAINT_STATE=operational' "$WORK/maint.txt" ||
    fail "maintenance is neither operational nor active (scheduled?): check Admin > Maintenance first"
  say "activating persistent maintenance (drain mode): type the environment name when asked"
  ( cd "$BASE/current/backend" && run sudo -u dehla "$py" maintenance_recovery.py "$SHARED/backend.env" activate --reason "Server move, back shortly" --apply )
  [[ $DRY -eq 1 ]] && return 0
  maintenance_facts | tee "$WORK/maint.txt"
  grep -q '^@@MAINT_STATE=active' "$WORK/maint.txt" || fail "maintenance did not become active"
  grep -q '^@@MAINT_MODE=drain' "$WORK/maint.txt" || fail "maintenance is not in drain mode"
}

wait_clear_source() {
  local py dir rc deadline audit act
  py="$(app_python)"; dir="$(app_dir)"
  deadline=$(( $(date +%s) + TIMEOUT_MIN * 60 ))
  say "waiting for active matches and pending settlements to clear (up to $TIMEOUT_MIN min)"
  [[ $DRY -eq 1 ]] && { echo "[dry-run] would poll active_matches.py, /api/internal/activity and settlement_audit.py"; return 0; }
  while :; do
    set +e
    sudo -u dehla "$py" "$REPO/deploy/scripts/active_matches.py" "$SHARED/backend.env" "$PORT"; rc=$?
    set -e
    act="$(activity_json)"
    if [[ $rc -eq 0 ]] && echo "$act" | grep -q '"pending_settlements":0'; then
      set +e
      # root writes the report into its own work folder
      # shellcheck disable=SC2024
      sudo -u dehla "$py" "$dir/backend/settlement_audit.py" "$SHARED/backend.env" > "$WORK/audit.txt" 2>&1; audit=$?
      set -e
      if [[ $audit -eq 0 ]]; then fact CLEAR yes; tail -n 20 "$WORK/audit.txt"; return 0; fi
      [[ $audit -eq 3 ]] || fail "settlement_audit.py could not complete (exit $audit)"
      echo "settlements pending or in review (audit exit 3); waiting"
    elif [[ $rc -ne 3 && $rc -ne 0 ]]; then
      fail "active_matches.py exit $rc: the database or backend could not be checked"
    fi
    [[ $(date +%s) -lt $deadline ]] || fail "not clear after $TIMEOUT_MIN minutes; nothing was stopped (run cutover again to keep waiting)"
    sleep 30
  done
}

backup_source() {
  [[ -n "$OWNER" ]] || fail "--owner needed"
  say "fresh verified backup (backup.sh predeploy)"
  [[ $DRY -eq 1 ]] && { echo "[dry-run] sudo -u dehla $REPO/deploy/scripts/backup.sh predeploy"; return 0; }
  sudo -u dehla -H "$REPO/deploy/scripts/backup.sh" predeploy | tee "$WORK/backup.txt"
  local f; f="$(sed -n 's/^Backup written and verified: \(.*\.archive\.gz\) (.*/\1/p' "$WORK/backup.txt" | tail -1)"
  [[ -n "$f" && -f "$f" ]] || fail "backup.sh did not report a verified archive"
  local drop; drop="$(drop_dir)"; install -d -o "$OWNER" -m 700 "$drop"
  install -o "$OWNER" -m 600 "$f" "$drop/$(basename "$f")"
  fact BACKUP "$drop/$(basename "$f")"
  fact BACKUP_NAME "$(basename "$f")"
  fact BACKUP_SHA256 "$(sha256sum "$f" | cut -d' ' -f1)"
}

stop_source() {
  say "stopping and disabling the old backend (it must never run together with the new one)"
  run systemctl stop "$SERVICE"
  run systemctl disable "$SERVICE"
  [[ $DRY -eq 1 ]] && return 0
  local i; for i in $(seq 1 20); do [[ "$(pgrep -fc 'uvicorn server:app' || true)" == 0 ]] && break; sleep 1; done
  service_facts
  [[ "$(systemctl is-active "$SERVICE" || true)" != active ]] || fail "the old backend is still active"
  [[ "$(pgrep -fc 'uvicorn server:app' || true)" == 0 ]] || fail "a uvicorn process is still running on the old server"
}

start_source() {  # rollback only; migrate-vps.ps1 checks first that the new backend is stopped
  say "rollback: starting the old backend again"
  run systemctl enable "$SERVICE"
  run systemctl start "$SERVICE"
  [[ $DRY -eq 1 ]] && return 0
  local i; for i in $(seq 1 45); do curl -fsS --max-time 3 "http://127.0.0.1:$PORT/api/" >/dev/null 2>&1 && break; sleep 1; done
  health_common
}

# ---------------------------------------------------------------------------------------------------- destination
inspect_dest() {
  say "new server (read-only)"
  # shellcheck source=/dev/null
  . /etc/os-release; fact OS "$ID $VERSION_ID"
  fact RAM_MB "$(free -m | awk '/^Mem:/{print $2}')"
  fact SWAP_MB "$(free -m | awk '/^Swap:/{print $2}')"
  fact DISK_FREE_GB "$(df -BG --output=avail / | tail -1 | tr -dc 0-9)"
  fact LISTENING "$(ss -Htln | awk '{print $4}' | sed -E 's/.*:([0-9]+)$/\1/' | sort -un | tr '\n' ',' | sed 's/,$//')"
  fact DEHLA_USER "$(id dehla >/dev/null 2>&1 && echo yes || echo no)"
  fact LAYOUT "$([[ -e $BASE ]] && echo yes || echo no)"
  fact CURRENT "$([[ -L $BASE/current ]] && readlink -f "$BASE/current" || echo none)"
  fact DEPLOYED_RELEASES "$(compgen -G "$BASE/releases/*/DEPLOYED" | wc -l)"
  service_facts
  fact NGINX "$(command -v nginx >/dev/null && echo yes || echo no)"
  fact OTHER_SITES "$(enabled_sites other | comma_list)"
  # Without IPv6 in the kernel, Nginx cannot open the site's "listen [::]:443" (an IPv4-only address is fine).
  fact IPV6_KERNEL "$([[ -e /proc/net/if_inet6 ]] && echo yes || echo no)"
  fact CERT "$([[ -e /etc/letsencrypt/live/$DOMAIN ]] && echo yes || echo no)"
  fact COTURN_ACTIVE "$(unit_state is-active coturn)"
  fact UFW "$(ufw status 2>/dev/null | head -1 | sed 's/Status: //' || echo missing)"
  fact NODE_MAJOR "$(node -v 2>/dev/null | sed -E 's/^v([0-9]+).*/\1/' || echo none)"
  fact ADDRESSES "$(ip -o addr show scope global | awk '{print $4}' | cut -d/ -f1 | tr '\n' ',' | sed 's/,$//')"
  fact STAGE "$([[ ! -f "$WORK/stage-done" ]] || comma_list < "$WORK/stage-done")"   # no file yet on a fresh server
}

mark() { [[ $DRY -eq 1 ]] || echo "$1" >> "$WORK/stage-done"; }

provision_dest() {
  # shellcheck source=/dev/null
  . /etc/os-release
  [[ "$ID" == ubuntu && "$VERSION_ID" == 24.04 ]] || fail "the new server must run Ubuntu 24.04 LTS (found $ID $VERSION_ID)"
  if [[ -L "$BASE/current" ]] || compgen -G "$BASE/releases/*/DEPLOYED" >/dev/null; then
    fail "the new server already has a live release in $BASE: refusing to provision over it"
  fi
  [[ -n "$NODE_MAJOR" && "$NODE_MAJOR" =~ ^[0-9]+$ ]] || fail "--node-major needed (the old server's Node major version)"
  export DEBIAN_FRONTEND=noninteractive
  umask 022   # apt keyrings and lists must be world-readable (apt reads them as _apt): no secrets in this step
  say "packages (apt skips installed ones; no apt upgrade)"
  run dpkg --configure -a   # finishes an install cut off by a dropped connection
  local tools=""
  if ! command -v mongodump >/dev/null; then
    say "MongoDB Database Tools: official MongoDB repository for Ubuntu 24.04 (key and list rewritten every time)"
    tools=mongodb-database-tools
    if [[ $DRY -eq 1 ]]; then echo "[dry-run] add the repo.mongodb.org signing key and list (noble, 8.0)"
    else
      command -v gpg >/dev/null || apt-get install -y -q gnupg
      curl -fsSL https://pgp.mongodb.com/server-8.0.asc -o "$WORK/mongodb.asc"
      gpg --dearmor --yes -o /usr/share/keyrings/mongodb-server-8.0.gpg "$WORK/mongodb.asc"; rm -f "$WORK/mongodb.asc"
      echo "deb [ arch=amd64,arm64 signed-by=/usr/share/keyrings/mongodb-server-8.0.gpg ] https://repo.mongodb.org/apt/ubuntu noble/mongodb-org/8.0 multiverse" > /etc/apt/sources.list.d/mongodb-org-8.0.list
      chmod 644 /usr/share/keyrings/mongodb-server-8.0.gpg /etc/apt/sources.list.d/mongodb-org-8.0.list
    fi
  fi
  run apt-get update -q
  # shellcheck disable=SC2086
  run apt-get install -y -q nginx certbot python3.12 python3.12-venv git curl ufw gnupg ca-certificates $tools
  if [[ $WITH_COTURN -eq 1 ]] && ! grep -qx install "$WORK/stage-done" 2>/dev/null; then
    # Masked during the installation: the package would start coturn with its default configuration. If this
    # is cut off, the mask stays and the next run ends here again. transfer sets the old server's state.
    run systemctl mask coturn
    run apt-get install -y -q coturn
    run systemctl stop coturn; run systemctl unmask coturn; run systemctl disable coturn
  fi
  local have; have="$(node -v 2>/dev/null | sed -E 's/^v([0-9]+).*/\1/' || true)"
  if [[ "$have" != "$NODE_MAJOR" ]]; then
    [[ -z "$have" ]] || fail "Node $have is installed but the old server runs Node $NODE_MAJOR; resolve this by hand"
    say "Node.js $NODE_MAJOR (NodeSource, as deploy/README.md section 2)"
    if [[ $DRY -eq 1 ]]; then echo "[dry-run] NodeSource setup_$NODE_MAJOR.x and apt-get install nodejs"
    else curl -fsSL "https://deb.nodesource.com/setup_${NODE_MAJOR}.x" | bash - && apt-get install -y -q nodejs; fi
  fi
  if [[ $DRY -eq 0 ]]; then
    have="$(node -v 2>/dev/null | sed -E 's/^v([0-9]+).*/\1/' || true)"
    [[ "$have" == "$NODE_MAJOR" ]] || fail "Node.js ${have:-none} was installed instead of $NODE_MAJOR (NodeSource repository not used?)"
    fact NODE_MAJOR "$have"
  fi
  say "service user and folders (deploy/README.md section 2)"
  id dehla >/dev/null 2>&1 || run adduser --system --group --home "$BASE" --shell /bin/bash dehla
  run chmod 755 "$BASE"
  run install -d -o dehla -g dehla -m 755 "$BASE/releases"
  run install -d -o dehla -g dehla -m 750 "$SHARED"
  run install -d -o dehla -g dehla -m 700 "$SHARED/backups"
  run install -d -m 755 /var/www/certbot
  if command -v corepack >/dev/null; then
    run corepack enable; as_dehla corepack prepare yarn@1.22.22 --activate
  else
    command -v yarn >/dev/null || run npm install -g yarn@1.22.22
  fi
  [[ $DRY -eq 1 ]] || { local y; y="$(sudo -u dehla -H yarn -v)"; [[ "$y" == 1.22.* ]] || fail "yarn 1.22.x needed, found $y"; fact YARN "$y"; }
  mark provision
}

install_file() {  # install_file <staged path> <target> <owner:group> <mode>: keeps a copy of anything replaced
  local src="$1" dst="$2" og="$3" mode="$4"
  if [[ -e "$dst" ]] && ! cmp -s "$src" "$dst"; then run install -d -m 700 "$WORK/replaced"; run cp -a "$dst" "$WORK/replaced/$(echo "$dst" | tr / _)"; fi
  run install -D -o "${og%%:*}" -g "${og##*:}" -m "$mode" "$src" "$dst"
}

resolve_drop_file() { [[ "$FILE" == */* ]] || { [[ -n "$OWNER" ]] || fail "--owner needed"; FILE="$(drop_dir)/$FILE"; }; }

install_bundle_dest() {
  [[ -n "$FILE" && -n "$SHA" && -n "$DST_IP4" && -n "$SRC_IP4" ]] || fail "--file, --sha256, --src-ip4 and --dst-ip4 needed"
  resolve_drop_file
  [[ -f "$FILE" ]] || fail "bundle $FILE not found"
  [[ "$(sha256sum "$FILE" | cut -d' ' -f1)" == "$SHA" ]] || fail "bundle checksum mismatch: transfer damaged or replaced"
  [[ -L "$BASE/current" ]] && fail "a release is already live here; refusing to overwrite its configuration"
  local st="$WORK/incoming"
  rm -rf "$st"; install -d -m 700 "$st"
  tar -C "$st" -xzf "$FILE"
  install -d -m 700 "$st/root"; tar -C "$st/root" -xzpf "$st/payload.tar.gz" --numeric-owner
  local R="$st/root" M="$st/meta"
  say "secrets and guard copy"
  install_file "$R$SHARED/backend.env" "$SHARED/backend.env" dehla:dehla 600
  [[ -f "$R$SHARED/frontend.env" ]] && install_file "$R$SHARED/frontend.env" "$SHARED/frontend.env" dehla:dehla 600
  if [[ -d "$R$SHARED/guards" ]]; then
    run install -d -o root -g root -m 755 "$SHARED/guards"
    local g; for g in "$R$SHARED/guards"/*; do install_file "$g" "$SHARED/guards/$(basename "$g")" root:root 644; done
  fi
  if [[ -d "$R$SHARED/backups" ]]; then
    local b; for b in "$R$SHARED/backups"/*; do [[ -f "$b" ]] && install_file "$b" "$SHARED/backups/$(basename "$b")" dehla:dehla 600; done
  fi
  if [[ -d "$R$BASE/.ssh" ]]; then
    say "deploy key of the dehla user (to fetch tags from GitHub)"
    run rm -rf "$BASE/.ssh"; run cp -a "$R$BASE/.ssh" "$BASE/.ssh"; run chown -R dehla:dehla "$BASE/.ssh"; run chmod 700 "$BASE/.ssh"
  fi
  say "systemd unit and drop-ins (guards included), not enabled and not started"
  install_file "$R$UNIT" "$UNIT" root:root 644
  if [[ -d "$R$DROPINS" ]]; then
    run install -d -o root -g root -m 755 "$DROPINS"
    local d; for d in "$R$DROPINS"/*; do install_file "$d" "$DROPINS/$(basename "$d")" root:root 644; done
  fi
  run systemctl daemon-reload
  run systemctl disable "$SERVICE" 2>/dev/null || true
  say "sudoers"
  local s; for s in "$R"/etc/sudoers.d/dehla*; do
    [[ -e "$s" ]] || continue
    visudo -cf "$s" >/dev/null || fail "sudoers file $(basename "$s") does not validate"
    install_file "$s" "/etc/sudoers.d/$(basename "$s")" root:root 440
  done
  say "TLS certificates (copied; renewal works once DNS points here)"
  if [[ -d "$R/etc/letsencrypt" ]]; then
    if [[ -e /etc/letsencrypt && ! -e "$WORK/replaced/letsencrypt" ]]; then
      run install -d -m 700 "$WORK/replaced"; run cp -a /etc/letsencrypt "$WORK/replaced/letsencrypt"
    fi
    run cp -a "$R/etc/letsencrypt/." /etc/letsencrypt/
  fi
  run install -d -m 755 /var/www/certbot
  say "Nginx site"
  local site file; { read -r site; read -r file; } < "$M/nginx-site-names.txt"
  { plain_name "$site" && plain_name "$file"; } || fail "unexpected Nginx site file name in the bundle"
  rewrite_addresses "$M/nginx-site.conf"   # only for "listen <address>:443"; the usual site has none
  install_file "$M/nginx-site.conf" "/etc/nginx/sites-available/$file" root:root 644
  run ln -sfn "/etc/nginx/sites-available/$file" "/etc/nginx/sites-enabled/$site"
  fact NGINX_SITE "$site"
  if [[ $DRY -eq 0 ]]; then
    nginx -t 2>&1 | tee "$WORK/nginx-t.txt"
    grep -qi "conflicting server name" "$WORK/nginx-t.txt" && fail "another Nginx site on this server uses $DOMAIN"
    nginx -t >/dev/null 2>&1 || fail "nginx -t failed"
    systemctl reload nginx
  fi
  if [[ -f "$R/etc/turnserver.conf" ]]; then
    say "coturn: same configuration, the old server's public address replaced with this one's"
    local t="$st/turnserver.conf"
    cp "$R/etc/turnserver.conf" "$t"
    rewrite_addresses "$t"
    install_file "$t" /etc/turnserver.conf root:turnserver 640
    [[ -f "$R/etc/default/coturn" ]] && install_file "$R/etc/default/coturn" /etc/default/coturn root:root 644
    if [[ -d "$R/etc/turnserver" ]]; then   # coturn's copy of the certificate (kept fresh by the certbot hook)
      run rm -rf /etc/turnserver; run cp -a "$R/etc/turnserver" /etc/turnserver
    fi
    id turnserver >/dev/null 2>&1 && run install -d -o turnserver -g turnserver /var/log/turnserver
    if grep -qx active "$M/coturn-active.txt"; then
      run systemctl unmask coturn; run systemctl enable coturn; run systemctl restart coturn
    else
      say "coturn does not run on the old server ($(cat "$M/coturn-active.txt")): configured here, but stopped and disabled"
      run systemctl stop coturn; run systemctl disable coturn
      if grep -qx masked "$M/coturn-enabled.txt"; then run systemctl mask coturn; fi
      if [[ $DRY -eq 0 && "$(unit_state is-active coturn)" == active ]]; then fail "coturn is running here but not on the old server"; fi
    fi
  fi
  say "firewall: the old server's rules, SSH port $SSH_PORT first"
  run ufw allow "$SSH_PORT/tcp"
  if [[ -s "$M/ufw-added.txt" ]]; then
    local line
    while IFS= read -r line; do
      [[ "$line" =~ ^ufw\ (allow|deny|limit|reject)\ [A-Za-z0-9\ :/._-]+$ ]] || { warn "skipped unusual rule: $line"; continue; }
      if [[ "$line" == *"$SRC_IP4"* || ( -n "$SRC_IP6" && "${line,,}" == *"${SRC_IP6,,}"* ) ]]; then
        warn "skipped, it names the old server's own address (add it by hand if needed): $line"; continue
      fi
      # shellcheck disable=SC2086
      run $line
    done < "$M/ufw-added.txt"
  fi
  # After the old rules (the first match wins): the site stays reachable if ufw is, or is later made, active.
  run ufw allow 80/tcp; run ufw allow 443/tcp
  grep -qx "Status: active" "$M/ufw-status.txt" 2>/dev/null && ! ufw status | grep -qx "Status: active" &&
    { run ufw default deny incoming; run ufw default allow outgoing; run ufw --force enable; }
  fact UFW "$(ufw status | head -1 | sed 's/Status: //')"
  say "code: the old server's repository (all branches and tags), checked out at the live revision"
  local rev origin; rev="$(cat "$M/revision.txt")"; origin="$(cat "$M/origin.txt")"
  if [[ ! -d "$REPO/.git" ]]; then
    run install -o dehla -g dehla -m 644 "$M/repo.bundle" "$BASE/repo.bundle"
    as_dehla git clone --quiet --no-checkout "$BASE/repo.bundle" "$REPO"
    as_dehla git -C "$REPO" remote set-url origin "$origin"
    run rm -f "$BASE/repo.bundle"
  fi
  as_dehla git -C "$REPO" checkout --quiet --detach "$rev"
  cp "$M/guards.txt" "$WORK/source-guards.txt"; cp "$M/dropins.txt" "$WORK/source-dropins.txt"
  [[ -f "$M/dehla.crontab" ]] && cp "$M/dehla.crontab" "$WORK/dehla.crontab"   # installed at finalize
  rm -rf "$st"; [[ $DRY -eq 1 ]] || rm -f "$FILE"
  fact REVISION "$rev"
  mark install
}

prepare_dest() {
  [[ -n "$REVISION" ]] || fail "--revision needed"
  [[ -L "$BASE/current" ]] && fail "a release is already live here"
  say "checkout"
  [[ "$(sudo -u dehla git -C "$REPO" rev-parse HEAD)" == "$REVISION" ]] || fail "checkout is not at $REVISION"
  [[ -z "$(sudo -u dehla git -C "$REPO" status --porcelain)" ]] || fail "checkout has local changes"
  if sudo -u dehla -H git -C "$REPO" ls-remote --tags origin >/dev/null 2>&1; then fact GITHUB_FETCH ok   # deploy.sh fetches tags
  else fact GITHUB_FETCH failed; warn "the dehla user cannot reach origin: deploy.sh fetches tags from it (deploy key / repository access)"; fi
  say "validation build of $REVISION in $VALIDATE (same steps as deploy.sh; never served or started)"
  if [[ $DRY -eq 1 ]]; then echo "[dry-run] git archive, venv + requirements-prod, yarn install --frozen-lockfile, yarn build"
  else
    rm -rf "$VALIDATE"; install -d -o dehla -g dehla -m 755 "$VALIDATE"
    sudo -u dehla -H bash -c "set -euo pipefail
      git -C '$REPO' archive '$REVISION' | tar -x -C '$VALIDATE'
      python3.12 -m venv '$VALIDATE/venv'
      '$VALIDATE/venv/bin/pip' install --quiet --upgrade pip
      R='$VALIDATE/backend/requirements-prod.txt'; [ -f \"\$R\" ] || R='$VALIDATE/backend/requirements.txt'
      '$VALIDATE/venv/bin/pip' install --quiet -r \"\$R\"
      cd '$VALIDATE/frontend'
      if [ -f '$SHARED/frontend.env' ]; then cp '$SHARED/frontend.env' .env.production; fi
      yarn install --frozen-lockfile --non-interactive --silent
      GENERATE_SOURCEMAP=false yarn build >/dev/null
      test -f build/index.html"
    fact BUILD ok
  fi
  say "guards and drop-ins equal to the old server's"
  if guard_lines | diff "$WORK/source-guards.txt" -; then fact GUARDS_EQUAL yes; else fact GUARDS_EQUAL no; fi
  if dropin_list | diff "$WORK/source-dropins.txt" -; then fact DROPINS_EQUAL yes; else fact DROPINS_EQUAL no; fi
  local p q missing=0
  for p in $(guard_lines | sed -n 's/^AssertPathExists=//p'); do
    case "$p" in "$BASE"/current/*) q="$VALIDATE/${p#"$BASE"/current/}";; *) q="$p";; esac
    [[ -e "$q" ]] || { warn "guard file missing in $REVISION: $p"; missing=1; }
  done
  fact GUARD_FILES "$([[ $missing -eq 0 ]] && echo present || echo missing)"
  if [[ $DRY -eq 0 && -f "$SHARED/guards/release_compat.py" ]]; then
    set +e; sudo -u dehla "$VALIDATE/venv/bin/python" "$SHARED/guards/release_compat.py" "$SHARED/backend.env" "$VALIDATE" >/dev/null; local rc=$?; set -e
    fact RELEASE_COMPAT "$rc"
  fi
  say "database reachable from this server (read-only count; MongoDB Atlas IP access list)"
  if [[ $DRY -eq 0 ]]; then
    set +e; sudo -u dehla "$VALIDATE/venv/bin/python" "$REPO/deploy/scripts/active_matches.py" "$SHARED/backend.env" "$PORT"; local db=$?; set -e
    case $db in 0|3|4) fact DATABASE reachable ;; *) fact DATABASE unreachable ;; esac
  fi
  say "Nginx, TLS and the deploy user's permissions"
  if nginx -t >/dev/null 2>&1; then fact NGINX_T ok; else fact NGINX_T failed; fi
  local code; code="$(curl -s -o /dev/null -w '%{ssl_verify_result}' --max-time 10 --resolve "$DOMAIN:443:127.0.0.1" "https://$DOMAIN/" || true)"
  fact TLS_VERIFY "${code:-none}"   # 0 = the certificate is valid for the domain
  local c ok=yes
  for c in "/usr/bin/systemctl restart $SERVICE" "/usr/bin/systemctl reset-failed $SERVICE" "/usr/bin/systemctl stop $SERVICE" "/usr/bin/systemctl reload nginx" "/usr/sbin/nginx -t"; do
    # split on purpose into the command and its arguments (as deploy.sh does)
    # shellcheck disable=SC2086
    sudo -u dehla sudo -n -l $c >/dev/null 2>&1 || { warn "dehla may not run: sudo $c"; ok=no; }
  done
  fact SUDO "$ok"
  for c in git python3.12 yarn curl ss flock mongodump pgrep; do sudo -u dehla -H bash -c "command -v $c" >/dev/null || { warn "missing tool $c"; ok=no; }; done
  fact TOOLS "$ok"
  fact COTURN_ACTIVE "$(unit_state is-active coturn)"
  service_facts
  mark prepare
}

receive_backup_dest() {
  [[ -n "$FILE" && -n "$SHA" ]] || fail "--file and --sha256 needed"
  resolve_drop_file
  [[ "$(sha256sum "$FILE" | cut -d' ' -f1)" == "$SHA" ]] || fail "backup checksum mismatch"
  install_file "$FILE" "$SHARED/backups/$(basename "$FILE")" dehla:dehla 600
  [[ $DRY -eq 1 ]] || rm -f "$FILE"
  fact BACKUP_RECEIVED "$SHARED/backups/$(basename "$FILE")"
}

recent_writes_dest() {  # the old backend is stopped: no game may be stored for 20 s
  say "watching the database for 20 s: only a running backend stores games"
  [[ $DRY -eq 1 ]] && { echo "[dry-run] active_matches.py --recent-writes 20"; return 0; }
  sleep 20
  set +e; sudo -u dehla "$(app_python)" "$REPO/deploy/scripts/active_matches.py" "$SHARED/backend.env" --recent-writes 20; local rc=$?; set -e
  [[ $rc -eq 0 ]] || fail "games were stored in the last 20 s (or the check failed, exit $rc): another backend is still running"
  fact NO_RECENT_WRITES yes
}

deploy_dest() {
  [[ -n "$REF" ]] || fail "--ref needed"
  [[ -L "$BASE/current" ]] && fail "a release is already live here; this is not a first deploy"
  say "deploy.sh $REF --first-deploy (it asks you to confirm that the old backend is stopped)"
  run sudo -u dehla -H "$REPO/deploy/scripts/deploy.sh" "$REF" --first-deploy
  # Deliberately NOT enabled at boot until finalize: if a rollback finds this server unreachable and it is
  # powered off, it must not start a second backend on the shared database when it is powered on again.
  mark deploy
}

health_common() {
  fact RELEASE "$(readlink -f "$BASE/current" 2>/dev/null || echo none)"
  fact REVISION "$(cat "$BASE/current/REVISION" 2>/dev/null || echo none)"
  service_facts
  fact UVICORN_ARGS "$(pgrep -af 'uvicorn server:app' | head -1 | cut -d' ' -f2-)"
  fact API "$(curl -fsS --max-time 5 "http://127.0.0.1:$PORT/api/" 2>/dev/null || echo failed)"
  fact ACTIVITY "$(activity_json)"
  emit_guards
  env_facts
  maintenance_facts
}

health_dest() {
  say "new server health (read-only)"
  health_common
  fact HTTPS_LOCAL "$(curl -s -o /dev/null -w '%{http_code}/%{ssl_verify_result}' --max-time 10 --resolve "$DOMAIN:443:127.0.0.1" "https://$DOMAIN/api/" || echo failed)"
  fact COTURN_ACTIVE "$(unit_state is-active coturn)"
  if [[ -x "$BASE/current/venv/bin/python" ]]; then
    sudo -u dehla "$BASE/current/venv/bin/python" - <<'EOF' || echo "@@WS_LIMITS=check-failed"
import asyncio, json, websockets
async def check(payload):
    async with websockets.connect("ws://127.0.0.1:8000/api/ws", max_size=None) as ws:
        await ws.send(payload)
        try:
            await asyncio.wait_for(ws.recv(), 5)
        except websockets.ConnectionClosed as closed:
            return closed.rcvd.code if closed.rcvd else None
big = asyncio.run(check(json.dumps({"type": "auth", "token": "x" * 70000})))
bad = asyncio.run(check(json.dumps({"type": "auth", "token": "not-a-token"})))
print(f"@@WS_LIMITS={big}/{bad}")
EOF
  fi
  journalctl -u "$SERVICE" --since "-15 min" --no-pager 2>/dev/null | grep -cE "Traceback|ERROR" | sed 's/^/@@LOG_ERRORS=/' || true
}

stop_dest() {
  say "rollback: stopping and disabling the new backend"
  run systemctl stop "$SERVICE" 2>/dev/null || true
  run systemctl disable "$SERVICE" 2>/dev/null || true
  [[ $DRY -eq 1 ]] && return 0
  local i; for i in $(seq 1 20); do [[ "$(pgrep -fc 'uvicorn server:app' || true)" == 0 ]] && break; sleep 1; done
  service_facts
  [[ "$(pgrep -fc 'uvicorn server:app' || true)" == 0 ]] || fail "a uvicorn process is still running on the new server"
  [[ "$(ss -Htln "sport = :$PORT" | wc -l)" == 0 ]] || fail "something still listens on port $PORT on the new server"
}

finalize_dest() {
  say "enable the service at boot and restore the dehla crontab (daily backup)"
  run systemctl enable "$SERVICE"
  [[ -f "$WORK/dehla.crontab" ]] && run crontab -u dehla "$WORK/dehla.crontab"
  say "certificate renewal from this server (needs DNS pointing here)"
  if [[ $DRY -eq 0 ]]; then
    if [[ ! -f "/etc/letsencrypt/renewal/$DOMAIN.conf" ]]; then fact CERTBOT no-renewal-config
    elif certbot renew --dry-run --cert-name "$DOMAIN" >"$WORK/certbot.txt" 2>&1; then fact CERTBOT ok
    else fact CERTBOT failed; tail -5 "$WORK/certbot.txt"; fi
    rm -rf "$VALIDATE"
  fi
  mark finalize
}

maintenance_reopen() {
  local py; py="$(app_python)"
  say "reopening matchmaking: type the environment name when asked"
  ( cd "$BASE/current/backend" && run sudo -u dehla "$py" maintenance_recovery.py "$SHARED/backend.env" reopen --apply )
  [[ $DRY -eq 1 ]] || maintenance_facts
}

cleanup() {
  [[ -n "$OWNER" ]] || fail "--owner needed"
  local drop; drop="$(drop_dir)"
  say "removing transfer copies"
  [[ -d "$drop" ]] && run find "$drop" -maxdepth 1 -type f \( -name '*.tar.gz' -o -name '*.archive.gz' \) -exec shred -u {} +
  [[ -d "$WORK" ]] && run find "$WORK" -maxdepth 1 -type f \( -name '*.tar.gz' -o -name '*.bundle*' \) -exec shred -u {} +
  fact CLEANED yes
}

case "$CMD" in
  inspect-source) inspect_source ;;
  bundle-source) bundle_source ;;
  maintenance-on-source) maintenance_on_source ;;
  wait-clear-source) wait_clear_source ;;
  backup-source) backup_source ;;
  stop-source) stop_source ;;
  start-source) start_source ;;
  health-source) health_common ;;
  inspect-dest) inspect_dest ;;
  provision-dest) provision_dest ;;
  install-bundle-dest) install_bundle_dest ;;
  prepare-dest) prepare_dest ;;
  receive-backup-dest) receive_backup_dest ;;
  recent-writes-dest) recent_writes_dest ;;
  deploy-dest) deploy_dest ;;
  health-dest) health_dest ;;
  stop-dest) stop_dest ;;
  finalize-dest) finalize_dest ;;
  maintenance-reopen) maintenance_reopen ;;
  maintenance-status) maintenance_facts; service_facts ;;
  cleanup) cleanup ;;
  *) echo "usage: vps-migrate-remote.sh <command> [options]  (see migrate-vps.ps1)" >&2; exit 2 ;;
esac
