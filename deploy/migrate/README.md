# Moving production to another VPS

`migrate-vps.ps1` moves the Dehla Pakad backend (and its Nginx site, certificates, coturn, firewall rules,
systemd guards, secrets and backups) from the current Ubuntu VPS to a new Ubuntu 24.04 LTS VPS. It runs on
the operator's Windows computer and drives both servers over SSH. The servers do the real work with the
existing deploy kit: `deploy.sh --first-deploy`, `backup.sh`, `active_matches.py`, `settlement_audit.py`
and `maintenance_recovery.py`.

The database (MongoDB Atlas) does **not** move. Both servers use the same one. Two backends on one database
would drive the same games, so the old backend is stopped (and the database watched for writes) before the
new one starts, and a rollback stops the new one before restarting the old one.

| File | Purpose |
| --- | --- |
| `migrate-vps.ps1` | Entry point (Windows PowerShell 5.1 or PowerShell 7) |
| `vps-migrate-remote.sh` | Uploaded to each server (checked by SHA-256) and run there as root |
| `migrate.example.psd1` | Configuration template (no secrets) |

## Before you start

1. **New server:** Ubuntu 24.04 LTS, at least 2 GB RAM (or add swap) and 10 GB free disk. You can log in
   with your SSH key as root, or as a user with passwordless `sudo`.
2. **Host keys:** connect once by hand to each server (`ssh -p PORT user@host`), and compare the host key
   with the one in the provider's console. The toolkit only connects to known host keys
   (`StrictHostKeyChecking yes`), and never uses passwords. To keep these keys apart from your usual
   ones, put them in a separate file and set `KnownHostsFile` in the configuration.
3. **Configuration:** copy `migrate.example.psd1` to a folder outside the repository and fill it in.
   `WorkDir` keeps the logs, the generated `ssh_config` and `state.json` (the checkpoints).
4. **GitHub:** `deploy.sh` fetches tags from `origin`. If `/opt/dehla-pakad/.ssh` (a deploy key) exists on
   the old server it is copied; otherwise make sure the new server can fetch the repository (`prepare`
   checks this).
5. **MongoDB Atlas:** add the new server's IPv4 address (`/32`) under *Network Access*. Keep the old
   server's entry until the end.
6. **DNS:** lower the TTL of the `A`/`AAAA` records for the domain and `www` to 300 s at least one old TTL
   before the cutover.
7. **Provider firewall** (in the hosting panel), if you use one: open the same ports as on the old server
   (22, 80, 443; only if coturn runs: 3478 tcp/udp, 5349 tcp, 49160–49200 udp). If `ufw` is inactive on the
   old server, it stays inactive on the new one, and this firewall is the only one.
8. **IPv6:** set `PublicIPv6` to each server's own IPv6 address, or `''` if it has none. `preflight` compares
   this with the network interfaces.

## Steps

Run from the `deploy\migrate` folder (`-Config` points to your copy of the configuration):

```powershell
.\migrate-vps.ps1 -Config C:\dehla-migrate\migrate.psd1 -Step status
```

Every step except `status` accepts `-DryRun`: read-only checks still run, and changes are only printed.
Each step records a checkpoint in `state.json`. A step that stops part-way can be run again, and the
`cutover` step picks up where it stopped.

| Step | Where | What happens | Production impact |
| --- | --- | --- | --- |
| `preflight` | both (read-only) | SSH and sudo; live revision, clean checkout, one worker, guards, env keys (names only), Nginx, certificate, coturn, firewall, maintenance; new server: Ubuntu 24.04, nothing live, memory, disk, ports | none |
| `provision` | new | apt packages as in `deploy/README.md` section 2 (no `apt upgrade`), the old server's Node major version, Yarn 1.22.22, MongoDB Database Tools, the `dehla` user and folders. coturn is installed but never started (masked during the installation) | none |
| `transfer` | old → new | A config bundle is packed on the old server (mode 600): `backend.env`, `frontend.env`, guard copy, backups, unit and drop-ins, sudoers, `/etc/letsencrypt`, Nginx site, coturn config, deploy key, crontab, ufw rules and a git bundle of the repository. It is copied server to server with `scp -3` (through this computer's memory, never to its disk), checked by SHA-256, installed (anything replaced is kept in `/root/dehla-migrate/replaced`), then the copies are deleted. The old public address is rewritten to the new server's in the coturn config and Nginx site, and the diff is shown (secret hidden). coturn runs on the new server only if it runs on the old one; otherwise it is configured but stopped and disabled. `ufw` gets the old rules plus SSH, 80 and 443, and is enabled only if it is active on the old server. The unit stays disabled | none |
| `prepare` | new | Validation build of the live revision (same steps as `deploy.sh`, never served). Checks: guards and drop-ins equal to the old server, guard files present, `release_compat.py`, database reachable (Atlas access list), `nginx -t`, local TLS certificate, deploy user's sudo rights and tools, GitHub fetch, backend not running | none |
| `cutover` | both | Asks you to type `MIGRATE <domain>`. 1. persistent maintenance in **drain** mode on the old server (`maintenance_recovery.py`; you type `live`); 2. wait until no match is active or paused and no settlement is pending (`active_matches.py`, `/api/internal/activity`, `settlement_audit.py`; up to `-WaitMinutes`, default 60); 3. `backup.sh predeploy` (verified), copied to the new server and checked; 4. stop **and disable** the old backend, and confirm no uvicorn runs; 5. new server: 20 s watch for database writes, then `deploy.sh <tag> --first-deploy` (you press Enter, type `OLD BACKEND STOPPED`, then `y`); 6. health checks | **site down** from step 4 until the new server answers (the build of a release: a few minutes) |
| *(manual)* | DNS | Point `A` (and `AAAA`) for the domain and `www` at the new server; delete any `AAAA` if the new server has no IPv6. A `www` that is a `CNAME` needs no change | players move over as DNS updates |
| `verify-public` | this computer + new | DNS resolves to the new server and no `AAAA` record points elsewhere; `https://<domain>/api/` answers with a trusted certificate; health checks again | none |
| `reopen` | new | Reopens matchmaking (`maintenance_recovery.py reopen`; you type `live`). Skipped if it is already open. After a `rollback` it acts on the old server | site open again |
| `finalize` | new + old | Service enabled at boot, the `dehla` crontab (daily backup) installed, `certbot renew --dry-run --cert-name <domain>` (reported as `no-renewal-config` if certbot has no renewal file for the domain), validation build and transfer copies removed | none |
| `rollback` | both | Asks you to type `ROLLBACK`. Stops and disables the new backend (and checks that it is down), then enables and starts the old one, with a health check. Maintenance stays active; then point DNS back and run `reopen` | old server serving again |
| `cleanup` | both | Removes transfer copies (`shred`) | none |

Health checks after the cutover: the service is active; it runs the old server's revision with exactly one
uvicorn worker; the API answers; the guard lines (`ExecStartPre`, `AssertPathExists`, `ExecStart`) and the
drop-in list match the old server; `backend.env` has the same SHA-256; HTTPS works through Nginx with a
valid certificate; oversized and invalid WebSocket messages are refused with 1009 and 4401; maintenance
state; journal errors; coturn.

## Manual checks the toolkit cannot do

- **DNS and the certificate:** the certificate is copied, so HTTPS works as soon as DNS points to the new
  server. Renewal (HTTP-01 via `/var/www/certbot`) only works once DNS points there: `finalize` runs
  `certbot renew --dry-run` and reports the result.
- **MongoDB Atlas:** add the new IP before `prepare`, and remove the old one after a few quiet days.
- **Voice (TURN), if coturn runs:** after the reopen, test a voice call from two networks (one mobile). If the provider
  firewall blocks UDP 49160–49200 or 3478, calls fall back to TURN over TLS (5349) or fail.
- **In the browser:** sign in, check that the status is *Online*, check *Admin > System health*, and play
  one match of each game.

## Afterwards

- The old server keeps its releases, configuration and data, but its backend is **disabled**. Do not start
  it again while the new server is live: both would use the same database. Stop coturn there once you are
  sure, then cancel the old server (it still holds secrets and backups).
- The next deploy on the new server is a normal `deploy.sh <tag>` (no `--first-deploy`). Its first
  rollback target is the release this migration installed; older releases stay only on the old server.
- Atlas: remove the old IP. DNS: raise the TTL again.

## Safety rules built in

- Never two backends on one database. The old backend is stopped **and disabled** before `deploy.sh` runs
  on the new server; `deploy.sh --first-deploy` watches the database for writes before switching.
- The new backend is not enabled at boot until `finalize`. If the new server reboots between the cutover
  and `finalize`, its backend stays stopped: check that the old one is stopped, then run
  `sudo systemctl start dehla-pakad` on the new server.
- Checkpoints only skip work that is done; they never skip a safety check. On every `cutover` run the typed
  confirmation is asked again and maintenance is checked (and activated if needed). Before `deploy.sh`,
  the old backend is checked again to be down. If `deploy.sh` already finished on the new server, it is
  not run again.
- `rollback` always stops and disables the new backend first and then starts the old one, whatever the
  checkpoints say. If the new server cannot be reached, it asks you to power it off and confirm. After a
  rollback, the forward steps (`provision` to `finalize`) are refused. To migrate again, wipe the new server
  and use a new `WorkDir`.

## Limitations

- Downtime is about one release build (the old backend is stopped before `deploy.sh` builds on the new
  server, because `--first-deploy` refuses to switch while another backend may write to the database).
  The validation build in `prepare` warms the pip and Yarn caches, which shortens it.
- Players connected at the cutover lose their connection and the in-memory matchmaking queue; the
  maintenance drain prevents new matches, and the cutover waits for running ones to finish.
- Only the layout described in `deploy/README.md` is supported (`/opt/dehla-pakad`, service
  `dehla-pakad`, port 8000, one site per domain). The Nginx site is found by its `server_name`, so its file
  name does not matter, but exactly one file in `sites-enabled` may serve the domain. Files it includes from
  outside `/etc/letsencrypt` are not copied (`nginx -t` fails in `transfer` if one is missing). Other Nginx sites on the new server are left alone but
  are not checked for conflicts beyond `nginx -t`.
- No provider API: DNS, the provider firewall, Atlas and the old server's cancellation are manual.
- `ufw` rules are replayed from `ufw show added`; rules added in other ways (for example in
  `/etc/ufw/before.rules`) are not copied. Rules with quotes or the old server's own address are skipped with
  a warning.
- Previous releases (and their rollback targets) are not copied; only the live revision is deployed.
