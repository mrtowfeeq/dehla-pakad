<#
.SYNOPSIS
  Moves the Dehla Pakad production backend from one Ubuntu VPS to another, one checkpointed step at a time.

.DESCRIPTION
  Run from Windows PowerShell 5.1 (or PowerShell 7) on the operator's computer. It uses the OpenSSH client
  (ssh, scp) with key authentication and known host keys only, uploads deploy/migrate/vps-migrate-remote.sh
  to each server and runs it there as root. The database (MongoDB Atlas) is not moved: both servers use the
  same one, which is why the old backend is stopped before the new one starts, and never both run.

  Steps, in order (each is recorded in <WorkDir>\state.json and can be run again or resumed):
    preflight      read-only checks of both servers, this computer and the configuration
    provision      packages, the dehla user and folders on the new server (Ubuntu 24.04 LTS)
    transfer       configuration, secrets, guards, certificates, backups and the repository, old -> new
    prepare        validation build of the live revision, guard/Nginx/TLS/database/permission checks
    cutover        (typed confirmation) maintenance in drain mode, wait until clear, fresh verified backup,
                   stop the old backend, deploy.sh --first-deploy on the new server, health checks
    verify-public  after you changed DNS: the public name reaches the new server with a valid certificate
    reopen         reopen matchmaking (typed confirmation in the maintenance tool)
    finalize       start at boot, daily backup cron, certificate renewal test, remove transfer copies
  Also: status (default), rollback (back to the old server; typed confirmation), cleanup.

.EXAMPLE
  .\migrate-vps.ps1 -Config .\migrate.psd1 -Step preflight
  .\migrate-vps.ps1 -Config .\migrate.psd1 -Step provision -DryRun
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][string]$Config,
    [ValidateSet('status', 'preflight', 'provision', 'transfer', 'prepare', 'cutover', 'verify-public',
                 'reopen', 'finalize', 'rollback', 'cleanup')]
    [string]$Step = 'status',
    [switch]$DryRun,
    [int]$WaitMinutes = 60
)

Set-StrictMode -Version 2.0
$ErrorActionPreference = 'Stop'
$Order = @('preflight', 'provision', 'transfer', 'prepare', 'cutover', 'verify-public', 'reopen', 'finalize')
$RemoteScript = Join-Path $PSScriptRoot 'vps-migrate-remote.sh'

# ------------------------------------------------------------------ configuration and state
function Stop-Migration([string]$Message) { throw "STOP: $Message" }

function Read-MigrationConfig([string]$Path) {
    if (-not (Test-Path -LiteralPath $Path)) { Stop-Migration "configuration file not found: $Path" }
    $c = Import-PowerShellDataFile -LiteralPath $Path
    foreach ($k in 'Domain', 'Source', 'Destination', 'WorkDir') {
        if (-not $c.ContainsKey($k)) { Stop-Migration "configuration is missing '$k'" }
    }
    if (-not $c.ContainsKey('KnownHostsFile')) { $c.KnownHostsFile = '' }
    if ($c.KnownHostsFile -ne '' -and -not (Test-Path -LiteralPath $c.KnownHostsFile)) { Stop-Migration 'KnownHostsFile not found' }
    if ($c.Domain -notmatch '^[A-Za-z0-9.-]+$') { Stop-Migration 'Domain has unexpected characters' }
    foreach ($role in 'Source', 'Destination') {
        $h = $c[$role]
        foreach ($k in 'Host', 'User', 'Port', 'PublicIPv4') {
            if (-not $h.ContainsKey($k) -or "$($h[$k])" -eq '') { Stop-Migration "$role.$k is required" }
        }
        if (-not $h.ContainsKey('PublicIPv6')) { $h.PublicIPv6 = '' }
        if (-not $h.ContainsKey('IdentityFile')) { $h.IdentityFile = '' }
        if ($h.Host -notmatch '^[A-Za-z0-9.:-]+$') { Stop-Migration "$role.Host has unexpected characters" }
        if ($h.User -notmatch '^[a-z_][a-z0-9_-]*$') { Stop-Migration "$role.User has unexpected characters" }
        if ($h.PublicIPv4 -notmatch '^\d{1,3}(\.\d{1,3}){3}$') { Stop-Migration "$role.PublicIPv4 is not an IPv4 address" }
        if ($h.PublicIPv6 -ne '' -and $h.PublicIPv6 -notmatch '^[0-9A-Fa-f:]+$') { Stop-Migration "$role.PublicIPv6 is not an IPv6 address" }
        # One text form (lower case, shortened), as servers and configuration files show it.
        if ($h.PublicIPv6 -ne '') {
            try { $h.PublicIPv6 = ([System.Net.IPAddress]$h.PublicIPv6).ToString() } catch { Stop-Migration "$role.PublicIPv6 is not an IPv6 address" }
        }
        if ($h.IdentityFile -ne '' -and -not (Test-Path -LiteralPath $h.IdentityFile)) { Stop-Migration "$role.IdentityFile not found" }
    }
    if ($c.Source.Host -eq $c.Destination.Host -or $c.Source.PublicIPv4 -eq $c.Destination.PublicIPv4) {
        Stop-Migration 'source and destination are the same server'
    }
    $repoRoot = Split-Path (Split-Path $PSScriptRoot -Parent) -Parent
    $full = [System.IO.Path]::GetFullPath($c.WorkDir)
    if ($full.StartsWith([System.IO.Path]::GetFullPath($repoRoot), [System.StringComparison]::OrdinalIgnoreCase)) {
        Stop-Migration 'WorkDir must be outside the repository (it holds logs and state)'
    }
    $c.WorkDir = $full
    return $c
}

function Get-State {
    $p = Join-Path $Cfg.WorkDir 'state.json'
    if (Test-Path -LiteralPath $p) { return (Get-Content -LiteralPath $p -Raw | ConvertFrom-Json) }
    return [pscustomobject]@{ steps = [pscustomobject]@{}; cutover = [pscustomobject]@{}; facts = [pscustomobject]@{} }
}

function Save-State($s) {
    $p = Join-Path $Cfg.WorkDir 'state.json'
    $tmp = "$p.tmp"
    $s | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath $tmp -Encoding UTF8
    Move-Item -LiteralPath $tmp -Destination $p -Force
}

function Set-Prop($obj, [string]$name, $value) {
    if ($obj.PSObject.Properties[$name]) { $obj.$name = $value } else { $obj | Add-Member -NotePropertyName $name -NotePropertyValue $value }
}
function Get-Prop($obj, [string]$name) { if ($obj -and $obj.PSObject.Properties[$name]) { return $obj.$name } return $null }

function Complete-Step([string]$name) {
    if ($DryRun) { Write-Host "[dry-run] checkpoint '$name' not recorded"; return }
    Set-Prop $State.steps $name (Get-Date).ToString('s')
    Save-State $State
    Write-Host "checkpoint: $name done" -ForegroundColor Green
}

function Set-CutoverMark([string]$name) {
    if ($DryRun) { return }
    Set-Prop $State.cutover $name (Get-Date).ToString('s')
    Save-State $State
}

function Assert-Done([string[]]$names) {
    foreach ($n in $names) {
        if (-not (Get-Prop $State.steps $n)) { Stop-Migration "step '$n' has not been completed yet (see -Step status)" }
    }
}

# ------------------------------------------------------------------ ssh
function Get-SshExe([string]$name) {
    $sys = Join-Path $env:WINDIR "System32\OpenSSH\$name.exe"
    if (Test-Path -LiteralPath $sys) { return $sys }
    $cmd = Get-Command $name -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    Stop-Migration "$name not found: install the Windows OpenSSH client"
}

function Write-SshConfig {
    # One generated client configuration: two aliases, keys only, known host keys only.
    $lines = @()
    foreach ($pair in @(@('dehla-src', $Cfg.Source), @('dehla-dst', $Cfg.Destination))) {
        $h = $pair[1]
        $lines += "Host $($pair[0])"
        $lines += "  HostName $($h.Host)"
        $lines += "  User $($h.User)"
        $lines += "  Port $($h.Port)"
        if ($h.IdentityFile -ne '') { $lines += "  IdentityFile `"$($h.IdentityFile)`""; $lines += '  IdentitiesOnly yes' }
        if ($Cfg.KnownHostsFile -ne '') { $lines += "  UserKnownHostsFile `"$($Cfg.KnownHostsFile)`"" }
        $lines += '  StrictHostKeyChecking yes'
        $lines += '  PasswordAuthentication no'
        $lines += '  KbdInteractiveAuthentication no'
        $lines += '  ConnectTimeout 15'
        $lines += '  ServerAliveInterval 30'
        $lines += '  ServerAliveCountMax 6'
        $lines += ''
    }
    $p = Join-Path $Cfg.WorkDir 'ssh_config'
    [System.IO.File]::WriteAllText($p, ($lines -join "`n") + "`n", (New-Object System.Text.UTF8Encoding($false)))
    return $p
}

function Get-Alias([string]$role) { if ($role -eq 'source') { 'dehla-src' } else { 'dehla-dst' } }
function Get-HostCfg([string]$role) { if ($role -eq 'source') { $Cfg.Source } else { $Cfg.Destination } }

function Invoke-Ssh([string]$role, [string]$command, [switch]$Interactive, [switch]$Echo) {
    $alias = Get-Alias $role
    $a = @('-F', $SshConfig)
    if ($Interactive) { $a += '-tt' } else { $a += @('-T', '-o', 'BatchMode=yes') }
    $a += @($alias, $command)
    $old = $ErrorActionPreference; $ErrorActionPreference = 'Continue'
    try {
        if ($Interactive) {
            # The console goes straight to ssh (prompts without a newline must show at once).
            $argLine = ($a | ForEach-Object { if ($_ -match '\s') { '"' + $_ + '"' } else { $_ } }) -join ' '
            $proc = Start-Process -FilePath $Ssh -ArgumentList $argLine -NoNewWindow -Wait -PassThru
            return [pscustomobject]@{ Code = $proc.ExitCode; Lines = @() }
        }
        # Each line is shown as it arrives (a wait can take long); @@ facts are collected, not shown.
        $lines = New-Object System.Collections.Generic.List[string]
        & $Ssh @a 2>&1 | ForEach-Object {
            $l = "$_"; $lines.Add($l)
            if ($Echo -and $l -notmatch '^@@') { Write-Host "    $l" }
        }
        return [pscustomobject]@{ Code = $LASTEXITCODE; Lines = $lines.ToArray() }
    } finally { $ErrorActionPreference = $old }
}

function Get-Prefix([string]$role) {
    if ((Get-HostCfg $role).User -eq 'root') { return '' }
    return 'sudo -n '
}

$script:Uploaded = @{}
function Send-RemoteScript([string]$role) {
    if ($script:Uploaded[$role]) { return }
    # Unix line endings whatever the checkout uses; the remote copy is checked by SHA-256.
    $text = [System.IO.File]::ReadAllText($RemoteScript) -replace "`r`n", "`n"
    $tmp = Join-Path $Cfg.WorkDir 'vps-migrate-remote.sh'
    [System.IO.File]::WriteAllText($tmp, $text, (New-Object System.Text.UTF8Encoding($false)))
    $sha = (Get-FileHash -LiteralPath $tmp -Algorithm SHA256).Hash.ToLower()
    $r = Invoke-Ssh $role 'mkdir -p -m 700 ~/.dehla-migrate && chmod 700 ~/.dehla-migrate'
    if ($r.Code -ne 0) { Show-Lines $r.Lines; Stop-Migration "cannot prepare the transfer folder on the $role server" }
    $old = $ErrorActionPreference; $ErrorActionPreference = 'Continue'
    $out = @(& $Scp -F $SshConfig -q -o BatchMode=yes $tmp "$(Get-Alias $role):.dehla-migrate/vps-migrate-remote.sh" 2>&1 | ForEach-Object { "$_" })
    $code = $LASTEXITCODE; $ErrorActionPreference = $old
    if ($code -ne 0) { Show-Lines $out; Stop-Migration "upload to the $role server failed" }
    $r = Invoke-Ssh $role 'sha256sum ~/.dehla-migrate/vps-migrate-remote.sh'
    if ($r.Code -ne 0 -or -not (($r.Lines -join ' ') -match $sha)) { Stop-Migration "the uploaded script on the $role server does not match" }
    $script:Uploaded[$role] = $true
}

function Show-Lines([string[]]$lines) { foreach ($l in $lines) { if ($l -notmatch '^@@') { Write-Host "    $l" } } }

function Get-Facts([string[]]$lines) {
    $f = @{}
    foreach ($l in $lines) { if ($l -match '^@@([A-Z0-9_]+)=(.*)$') { $f[$Matches[1]] = $Matches[2] } }
    return $f
}

# Runs one remote command. Non-interactive commands return their @@ facts; a failing command stops here.
function Invoke-Remote([string]$role, [string]$RemoteArgs, [switch]$Interactive, [switch]$AllowFail, [switch]$NoDryRunFlag) {
    Send-RemoteScript $role
    $flag = ''
    if ($DryRun -and -not $NoDryRunFlag) { $flag = ' --dry-run' }
    $cmd = "$(Get-Prefix $role)bash ~/.dehla-migrate/vps-migrate-remote.sh $RemoteArgs --domain $($Cfg.Domain)$flag"
    if ($Interactive -and (Get-Prefix $role) -ne '') { $cmd = $cmd -replace '^sudo -n ', 'sudo ' }
    Write-Host "-> [$role] $RemoteArgs$flag" -ForegroundColor Cyan
    $r = Invoke-Ssh $role $cmd -Interactive:$Interactive -Echo
    if ($r.Code -ne 0 -and -not $AllowFail) { Stop-Migration "the $role server reported an error (exit $($r.Code)); nothing after this point was run" }
    $facts = Get-Facts $r.Lines
    $facts['_CODE'] = $r.Code
    return $facts
}

function Copy-Between([string]$fromRole, [string]$toRole, [string]$name) {
    # scp -3 relays through this computer's memory: nothing is written to the local disk.
    if ($DryRun) { Write-Host "[dry-run] scp -3 $(Get-Alias $fromRole):.dehla-migrate/$name $(Get-Alias $toRole):.dehla-migrate/$name"; return }
    $src = "$(Get-Alias $fromRole):.dehla-migrate/$name"; $dst = "$(Get-Alias $toRole):.dehla-migrate/$name"
    $old = $ErrorActionPreference; $ErrorActionPreference = 'Continue'
    $out = @(& $Scp -F $SshConfig -3 -q -o BatchMode=yes $src $dst 2>&1 | ForEach-Object { "$_" }); $code = $LASTEXITCODE
    if ($code -ne 0) { $out = @(& $Scp -F $SshConfig -3 -O -q -o BatchMode=yes $src $dst 2>&1 | ForEach-Object { "$_" }); $code = $LASTEXITCODE }
    $ErrorActionPreference = $old
    if ($code -ne 0) { Show-Lines $out; Stop-Migration "copying $name from the $fromRole to the $toRole server failed" }
    Write-Host "    copied $name ($fromRole -> $toRole)"
}

function Confirm-Typed([string]$prompt, [string]$expected) {
    if ($DryRun) { Write-Host "[dry-run] would ask: $prompt (type $expected)"; return }
    Write-Host "$prompt Type '$expected' to continue: " -NoNewline -ForegroundColor Yellow
    $answer = Read-Host
    if ($answer -cne $expected) { Stop-Migration 'not confirmed; nothing was changed by this step' }
}

function Write-Check([string]$label, [bool]$ok, [string]$detail = '', [switch]$Warn) {
    if ($ok) { Write-Host ("  [ok]   {0} {1}" -f $label, $detail) -ForegroundColor Green; return $true }
    if ($Warn) { Write-Host ("  [warn] {0} {1}" -f $label, $detail) -ForegroundColor Yellow; return $true }
    Write-Host ("  [FAIL] {0} {1}" -f $label, $detail) -ForegroundColor Red
    return $false
}

function Get-GuardList($facts) {
    $n = 0; if ($facts.ContainsKey('GUARD_COUNT')) { $n = [int]$facts['GUARD_COUNT'] }
    $list = @(); for ($i = 1; $i -le $n; $i++) { $list += $facts["GUARD_$i"] }
    return ,$list
}

# Interface addresses (comma list) against one configured public IPv6; text forms are normalised.
function Get-IPv6List([string]$addresses) {
    return ,@($addresses -split ',' | Where-Object { $_ -match ':' -and $_ -notmatch '^f[cd]' } | ForEach-Object { ([System.Net.IPAddress]$_).ToString() })
}
function Test-IPv6Config([string]$role, [string]$addresses) {
    $have = Get-IPv6List $addresses
    $want = (Get-HostCfg $role).PublicIPv6
    if ($want -eq '') {
        if ($have.Count -eq 0) { return (Write-Check 'public IPv6' $true 'none') }
        if ($role -eq 'source') { return (Write-Check 'public IPv6' $false "$($have -join ', ') is on the server but Source.PublicIPv6 is empty: set it in the configuration") }
        return (Write-Check 'public IPv6' $false "$($have -join ', ') is on the server but Destination.PublicIPv6 is empty: the site will be IPv4 only" -Warn)
    }
    return (Write-Check 'public IPv6' ($have -contains ([System.Net.IPAddress]$want).ToString()) "configured $want; on the server: $($have -join ', ')")
}

# AAAA records of a name. Throws if the lookup fails: "no answer" must not count as "no record".
function Get-AAAA([string]$name) {
    return ,@(Resolve-DnsName -Name $name -Type AAAA -DnsOnly -ErrorAction Stop | Where-Object { "$($_.QueryType)" -eq 'AAAA' } | ForEach-Object { $_.IPAddress })
}

# coturn must be in the same state as on the old server (running, or installed but stopped).
function Test-CoturnState($facts, [switch]$Warn) {
    if ((Get-Prop $State.facts 'coturn') -ne 1) { return $true }
    $want = (Get-Prop $State.facts 'coturnActive') -eq 1
    $label = if ($want) { 'coturn running, as on the old server' } else { 'coturn stopped, as on the old server' }
    return (Write-Check $label (($facts['COTURN_ACTIVE'] -eq 'active') -eq $want) $facts['COTURN_ACTIVE'] -Warn:$Warn)
}

# ------------------------------------------------------------------ steps
function Step-Status {
    Write-Host "Domain:      $($Cfg.Domain)"
    Write-Host "Old server:  $($Cfg.Source.User)@$($Cfg.Source.Host):$($Cfg.Source.Port)  ($($Cfg.Source.PublicIPv4))"
    Write-Host "New server:  $($Cfg.Destination.User)@$($Cfg.Destination.Host):$($Cfg.Destination.Port)  ($($Cfg.Destination.PublicIPv4))"
    $rev = Get-Prop $State.facts 'revision'; if ($rev) { Write-Host "Revision:    $rev ($(Get-Prop $State.facts 'ref'))" }
    Write-Host ''
    $next = $null
    foreach ($s in $Order) {
        $t = Get-Prop $State.steps $s
        if ($t) { Write-Host ("  [x] {0,-14} {1}" -f $s, $t) } else { Write-Host ("  [ ] {0}" -f $s); if (-not $next) { $next = $s } }
    }
    $marks = @($State.cutover.PSObject.Properties | ForEach-Object { "$($_.Name)=$($_.Value)" })
    if ($marks.Count) { Write-Host "  cutover progress: $($marks -join ', ')" }
    if (Get-Prop $State.steps 'rollback') { Write-Host '  ROLLED BACK to the old server.' -ForegroundColor Yellow }
    if ($next) { Write-Host "`nNext: .\migrate-vps.ps1 -Config `"$Config`" -Step $next" }
}

function Step-Preflight {
    Write-Host '== this computer'
    $ok = $true
    $ok = (Write-Check 'ssh client' $true $Ssh) -and $ok
    $ok = (Write-Check 'work folder (outside the repository)' $true $Cfg.WorkDir) -and $ok
    foreach ($role in 'source', 'destination') {
        Write-Host "== $role server: connection"
        $r = Invoke-Ssh $role 'echo connected'
        if ($r.Code -ne 0) {
            Show-Lines $r.Lines
            $h = Get-HostCfg $role
            Write-Host "  The host key must already be trusted. Compare 'ssh-keyscan -p $($h.Port) $($h.Host)' with the key shown in" -ForegroundColor Yellow
            Write-Host "  the provider's console, then connect once by hand: ssh -p $($h.Port) $($h.User)@$($h.Host)" -ForegroundColor Yellow
            Stop-Migration "cannot connect to the $role server with key authentication and a known host key"
        }
        if ((Get-HostCfg $role).User -ne 'root') {
            $r = Invoke-Ssh $role 'sudo -n true'
            if ($r.Code -ne 0) { Stop-Migration "$((Get-HostCfg $role).User) on the $role server needs passwordless sudo (or use root)" }
        }
        [void](Write-Check 'key authentication and known host key' $true)
    }

    Write-Host '== old server'
    $s = Invoke-Remote 'source' 'inspect-source' -NoDryRunFlag
    $ok = (Write-Check 'backend running' ($s['SERVICE_ACTIVE'] -eq 'active') $s['SERVICE_ACTIVE']) -and $ok
    $ok = (Write-Check 'live revision' ($s['REVISION'] -match '^[0-9a-f]{40}$') "$($s['REVISION']) ($($s['TAG']))") -and $ok
    $ok = (Write-Check 'checkout at the live revision and clean' ($s['REPO_HEAD'] -eq $s['REVISION'] -and $s['REPO_CLEAN'] -eq 'yes') $s['REPO_HEAD']) -and $ok
    $ok = (Write-Check 'one uvicorn worker' ($s['UVICORN_PROCS'] -eq '1' -and $s['UVICORN_ARGS'] -match '--workers 1') $s['UVICORN_ARGS']) -and $ok
    $guards = Get-GuardList $s
    $ok = (Write-Check 'systemd guards found' ($guards.Count -ge 2) "$($guards.Count) lines; drop-ins: $($s['DROPINS'])") -and $ok
    $ok = (Write-Check 'backend.env' ($s['ENV_SHA256'] -ne 'none') "keys: $($s['ENV_KEYS'])") -and $ok
    $siteText = "sites-enabled/$($s['NGINX_SITE']) -> $($s['NGINX_FILE'])"
    if ("$($s['NGINX_SITE'])" -eq '') { $siteText = "no file in /etc/nginx/sites-enabled has server_name $($Cfg.Domain)" }
    elseif (-not $s['NGINX_FILE']) { $siteText = "more than one file serves $($Cfg.Domain): $($s['NGINX_SITE'])" }
    $ok = (Write-Check 'Nginx site enabled' ("$($s['NGINX_FILE'])" -ne '') $siteText) -and $ok
    [void](Write-Check 'certificate' ($s['CERT_END'] -ne 'none') "expires $($s['CERT_END'])" -Warn)
    [void](Write-Check 'coturn' $true "$($s['COTURN_ACTIVE']) / $($s['COTURN_ENABLED']), config=$($s['COTURN_CONF']) (the new server gets the same running state)")
    [void](Write-Check 'firewall (ufw)' $true "$($s['UFW']) (the new server gets the same rules and state)")
    [void](Write-Check 'maintenance' ($s['MAINT_STATE'] -ne 'unknown') "$($s['MAINT_STATE']) / $($s['MAINT_MODE'])" -Warn)
    [void](Write-Check 'public IPv4 on an interface' (("," + $s['ADDRESSES'] + ",") -like "*,$($Cfg.Source.PublicIPv4),*") $s['ADDRESSES'] -Warn)
    $ok = (Test-IPv6Config 'source' $s['ADDRESSES']) -and $ok
    if ($s['NODE_MAJOR'] -notmatch '^\d+$') { $ok = (Write-Check 'Node.js version' $false $s['NODE_MAJOR']) -and $ok }

    Write-Host '== new server'
    $d = Invoke-Remote 'destination' 'inspect-dest' -NoDryRunFlag
    $ok = (Write-Check 'Ubuntu 24.04 LTS' ($d['OS'] -eq 'ubuntu 24.04') $d['OS']) -and $ok
    $ok = (Write-Check 'no live release' ($d['CURRENT'] -eq 'none' -and $d['DEPLOYED_RELEASES'] -eq '0') $d['CURRENT']) -and $ok
    $ok = (Write-Check 'no backend running' ($d['SERVICE_ACTIVE'] -ne 'active' -and $d['UVICORN_PROCS'] -eq '0' -and $d['PORT_8000'] -eq '0')) -and $ok
    $mem = [int]$d['RAM_MB'] + [int]$d['SWAP_MB']
    [void](Write-Check 'memory incl. swap >= 2 GB (frontend build)' ($mem -ge 2000) "$mem MB" -Warn)
    $ok = (Write-Check 'free disk >= 10 GB' ([int]$d['DISK_FREE_GB'] -ge 10) "$($d['DISK_FREE_GB']) GB") -and $ok
    $listen = ',' + $d['LISTENING'] + ','
    $webBusy = ($d['NGINX'] -ne 'yes') -and ($listen -like '*,80,*' -or $listen -like '*,443,*')
    $ok = (Write-Check 'ports 80/443 free or Nginx' (-not $webBusy) "listening: $($d['LISTENING'])") -and $ok
    [void](Write-Check 'no other Nginx sites' ($d['OTHER_SITES'] -eq '') $d['OTHER_SITES'] -Warn)
    [void](Write-Check 'public IPv4 on an interface' (("," + $d['ADDRESSES'] + ",") -like "*,$($Cfg.Destination.PublicIPv4),*") $d['ADDRESSES'] -Warn)
    $ok = (Test-IPv6Config 'destination' $d['ADDRESSES']) -and $ok
    $ok = (Write-Check 'Nginx can open the site''s listen addresses' ($s['NGINX_LISTEN6'] -ne 'yes' -or $d['IPV6_KERNEL'] -eq 'yes') "IPv6 in the kernel: $($d['IPV6_KERNEL'])") -and $ok
    $ufwOk = $d['UFW'] -ne 'active' -or $s['UFW'] -eq 'active'   # transfer enables it if needed, never disables it
    [void](Write-Check 'firewall (ufw)' $ufwOk "$($d['UFW'])$(if (-not $ufwOk) {' here but not on the old server: it stays active'})" -Warn)

    if (-not $ok) { Stop-Migration 'preflight found problems (see [FAIL] above); nothing was changed' }
    $ref = $s['TAG']; if ($ref -eq 'none') { $ref = $s['REVISION'] }
    if (-not $DryRun) {
        Set-Prop $State.facts 'revision' $s['REVISION']
        Set-Prop $State.facts 'ref' $ref
        Set-Prop $State.facts 'nodeMajor' $s['NODE_MAJOR']
        Set-Prop $State.facts 'coturn' ([int]($s['COTURN_CONF'] -eq 'yes'))
        Set-Prop $State.facts 'coturnActive' ([int]($s['COTURN_ACTIVE'] -eq 'active'))
        Set-Prop $State.facts 'sourceGuards' $guards
        Set-Prop $State.facts 'sourceDropins' $s['DROPINS']
        Set-Prop $State.facts 'envSha256' $s['ENV_SHA256']
        Set-Prop $State.facts 'wsLimits' ([int]($s['UVICORN_ARGS'] -match '--ws-max-size'))
    }
    Write-Host "`nPlan: provision -> transfer -> prepare -> cutover (revision $($s['REVISION']), deploy ref $ref) -> DNS -> verify-public -> reopen -> finalize"
    Complete-Step 'preflight'
}

function Step-Provision {
    Assert-Done 'preflight'
    $f = Invoke-Remote 'destination' "provision-dest --node-major $($State.facts.nodeMajor) --with-coturn $($State.facts.coturn)"
    Complete-Step 'provision'
}

function Step-Transfer {
    Assert-Done 'preflight', 'provision'
    $s = Invoke-Remote 'source' "bundle-source --owner $($Cfg.Source.User)"
    if ($DryRun) {
        Copy-Between 'source' 'destination' 'config.tar.gz'
        Write-Host '[dry-run] install-bundle-dest: secrets, guards, unit + drop-ins (not enabled), sudoers, certificates, Nginx, coturn (address replaced), ufw rules, repository'
        return
    }
    if (-not $s['BUNDLE_SHA256']) { Stop-Migration 'the old server did not report the bundle checksum' }
    Copy-Between 'source' 'destination' 'config.tar.gz'
    [void](Invoke-Remote 'source' "cleanup --owner $($Cfg.Source.User)")
    $a = "install-bundle-dest --owner $($Cfg.Destination.User) --file config.tar.gz --sha256 $($s['BUNDLE_SHA256'])" +
         " --src-ip4 $($Cfg.Source.PublicIPv4) --dst-ip4 $($Cfg.Destination.PublicIPv4) --ssh-port $($Cfg.Destination.Port)"
    if ($Cfg.Source.PublicIPv6 -ne '') { $a += " --src-ip6 $($Cfg.Source.PublicIPv6)" }
    if ($Cfg.Destination.PublicIPv6 -ne '') { $a += " --dst-ip6 $($Cfg.Destination.PublicIPv6)" }
    $d = Invoke-Remote 'destination' $a
    if ($d['REVISION'] -ne $State.facts.revision) { Stop-Migration "the new server's checkout is $($d['REVISION']), expected $($State.facts.revision)" }
    Write-Host "Nginx site: $($d['NGINX_SITE']). Firewall (ufw): $($d['UFW'])$(if ($d['UFW'] -ne 'active') {', as on the old server: the rules are stored but not enforced'})."
    Complete-Step 'transfer'
}

function Show-ManualBeforeCutover {
    Write-Host @"

Manual, before the cutover (nothing here is automated):
  1. MongoDB Atlas > Network Access: add $($Cfg.Destination.PublicIPv4)/32 (keep the old server's entry until finalize).
  2. DNS: lower the TTL of the A$(if ($Cfg.Destination.PublicIPv6) {'/AAAA'}) records for $($Cfg.Domain) and www to 300 s, at least one old TTL before the cutover.
  3. Provider firewall (Hostinger panel), if used: open the same ports on the new server as on the old one.
  4. Announce the maintenance window to players.
"@
}

function Step-Prepare {
    Assert-Done 'preflight', 'provision', 'transfer'
    $d = Invoke-Remote 'destination' "prepare-dest --revision $($State.facts.revision)"
    if ($DryRun) { Show-ManualBeforeCutover; return }
    $ok = $true
    $ok = (Write-Check 'validation build' ($d['BUILD'] -eq 'ok')) -and $ok
    $ok = (Write-Check 'guards equal to the old server' ($d['GUARDS_EQUAL'] -eq 'yes')) -and $ok
    $ok = (Write-Check 'drop-ins equal to the old server' ($d['DROPINS_EQUAL'] -eq 'yes')) -and $ok
    $ok = (Write-Check 'guard files present in the revision' ($d['GUARD_FILES'] -eq 'present')) -and $ok
    if ($d.ContainsKey('RELEASE_COMPAT')) { $ok = (Write-Check 'release-compatibility guard' ($d['RELEASE_COMPAT'] -eq '0') "exit $($d['RELEASE_COMPAT'])") -and $ok }
    $dbOk = $d['DATABASE'] -eq 'reachable'
    $ok = (Write-Check 'database reachable from the new server' $dbOk) -and $ok
    if (-not $dbOk) { Write-Host "  Add $($Cfg.Destination.PublicIPv4)/32 to MongoDB Atlas > Network Access, then run prepare again." -ForegroundColor Yellow }
    $ok = (Write-Check 'nginx -t' ($d['NGINX_T'] -eq 'ok')) -and $ok
    $ok = (Write-Check 'TLS certificate valid for the domain (local)' ($d['TLS_VERIFY'] -eq '0') "verify=$($d['TLS_VERIFY'])") -and $ok
    $ok = (Write-Check 'deploy user sudo rights' ($d['SUDO'] -eq 'yes')) -and $ok
    $ok = (Write-Check 'tools for deploy.sh' ($d['TOOLS'] -eq 'yes')) -and $ok
    $ok = (Write-Check 'deploy user can fetch from origin' ($d['GITHUB_FETCH'] -eq 'ok')) -and $ok
    $ok = (Write-Check 'backend not running (never before cutover)' ($d['SERVICE_ACTIVE'] -ne 'active' -and $d['UVICORN_PROCS'] -eq '0')) -and $ok
    $ok = (Test-CoturnState $d) -and $ok
    if (-not $ok) { Stop-Migration 'the new server is not ready (see [FAIL] above); the old server was not touched' }
    Show-ManualBeforeCutover
    Complete-Step 'prepare'
}

function Test-DestHealth {
    $h = Invoke-Remote 'destination' 'health-dest' -NoDryRunFlag -AllowFail
    $ok = $true
    $ok = (Write-Check 'service active' ($h['SERVICE_ACTIVE'] -eq 'active')) -and $ok
    $ok = (Write-Check 'live revision' ($h['REVISION'] -eq $State.facts.revision) $h['REVISION']) -and $ok
    $ok = (Write-Check 'exactly one uvicorn worker' ($h['UVICORN_PROCS'] -eq '1' -and $h['UVICORN_ARGS'] -match '--workers 1') $h['UVICORN_ARGS']) -and $ok
    $ok = (Write-Check 'API answers' ($h['API'] -match 'Dehla Pakad API')) -and $ok
    $live = Get-GuardList $h
    $same = ($live.Count -gt 0) -and ((@($live) -join "`n") -eq (@($State.facts.sourceGuards) -join "`n"))
    $ok = (Write-Check 'guards identical to the old server' $same) -and $ok
    $ok = (Write-Check 'drop-ins identical to the old server' ($h['DROPINS'] -eq $State.facts.sourceDropins) $h['DROPINS']) -and $ok
    $ok = (Write-Check 'backend.env identical (SHA-256)' ($h['ENV_SHA256'] -eq $State.facts.envSha256)) -and $ok
    $ok = (Write-Check 'HTTPS via Nginx with a valid certificate (local)' ($h['HTTPS_LOCAL'] -eq '200/0') $h['HTTPS_LOCAL']) -and $ok
    if ($State.facts.wsLimits -eq 1) { $ok = (Write-Check 'WebSocket limits (1009 / 4401)' ($h['WS_LIMITS'] -eq '1009/4401') $h['WS_LIMITS']) -and $ok }
    [void](Write-Check 'maintenance' $true "$($h['MAINT_STATE']) / $($h['MAINT_MODE'])")
    [void](Write-Check 'no errors in the journal (15 min)' ($h['LOG_ERRORS'] -eq '0') $h['LOG_ERRORS'] -Warn)
    [void](Test-CoturnState $h -Warn)
    return $ok
}

function Step-Cutover {
    Assert-Done 'preflight', 'provision', 'transfer', 'prepare'
    $rev = $State.facts.revision; $ref = $State.facts.ref
    Write-Host @"

CUTOVER of $($Cfg.Domain)
  old: $($Cfg.Source.Host)   new: $($Cfg.Destination.Host)   revision: $rev ($ref)
  1. maintenance (drain mode) on the old server, wait until no match and no settlement is pending
  2. fresh verified backup, copied to the new server
  3. stop and disable the old backend (from here on the site is down until the new one answers)
  4. deploy.sh $ref --first-deploy on the new server; health checks
  The old server keeps its release, configuration and data untouched for a rollback.
"@
    # Asked on every run: a resumed cutover may come hours after the first attempt.
    Confirm-Typed 'Production cutover.' "MIGRATE $($Cfg.Domain)"
    Set-CutoverMark 'confirmed'
    if ($DryRun) {
        [void](Invoke-Remote 'source' 'maintenance-status' -NoDryRunFlag)
        Write-Host '[dry-run] maintenance-on-source (interactive), wait-clear-source, backup-source, scp -3, receive-backup-dest,'
        Write-Host '[dry-run] stop-source, recent-writes-dest, deploy-dest (interactive deploy.sh), health-dest'
        return
    }
    if (-not (Get-Prop $State.cutover 'sourceStopped')) {
        # Maintenance is checked (and activated if needed) on every run, never taken from a checkpoint:
        # someone may have reopened matchmaking since the last attempt.
        [void](Invoke-Remote 'source' 'maintenance-on-source' -Interactive)
        $st = Invoke-Remote 'source' 'maintenance-status'
        if ($st['MAINT_STATE'] -ne 'active' -or $st['MAINT_MODE'] -ne 'drain') { Stop-Migration "maintenance is $($st['MAINT_STATE']) / $($st['MAINT_MODE']), expected active / drain" }
        Set-CutoverMark 'maintenance'
        [void](Invoke-Remote 'source' "wait-clear-source --timeout-min $WaitMinutes")
        if (-not (Get-Prop $State.cutover 'backup')) {
            $b = Invoke-Remote 'source' "backup-source --owner $($Cfg.Source.User)"
            Copy-Between 'source' 'destination' $b['BACKUP_NAME']
            [void](Invoke-Remote 'destination' "receive-backup-dest --owner $($Cfg.Destination.User) --file $($b['BACKUP_NAME']) --sha256 $($b['BACKUP_SHA256'])")
            [void](Invoke-Remote 'source' "cleanup --owner $($Cfg.Source.User)")
            Set-Prop $State.facts 'backup' $b['BACKUP_NAME']; Set-Prop $State.facts 'backupSha256' $b['BACKUP_SHA256']
            Set-CutoverMark 'backup'
        }
        # Nothing can have started in maintenance; checked once more right before stopping.
        [void](Invoke-Remote 'source' 'wait-clear-source --timeout-min 5')
        $d = Invoke-Remote 'destination' 'maintenance-status' -NoDryRunFlag
        if ($d['SERVICE_ACTIVE'] -eq 'active' -or $d['UVICORN_PROCS'] -ne '0') { Stop-Migration 'a backend is already running on the new server' }
        [void](Invoke-Remote 'source' 'stop-source')
        Set-CutoverMark 'sourceStopped'
    }
    if (-not (Get-Prop $State.cutover 'deployed')) {
        # Re-checked on every run, never taken from the checkpoint: the old backend must still be down.
        $s = Invoke-Remote 'source' 'maintenance-status' -NoDryRunFlag
        if ($s['SERVICE_ACTIVE'] -eq 'active' -or $s['UVICORN_PROCS'] -ne '0' -or $s['PORT_8000'] -ne '0') {
            Stop-Migration 'the old backend is running again (service active, a uvicorn process or port 8000 in use): stop it there, or -Step rollback'
        }
        $dd = Invoke-Remote 'destination' 'inspect-dest' -NoDryRunFlag
        if ($dd['CURRENT'] -ne 'none') {
            # deploy.sh finished but the connection was lost before the checkpoint: check its health below.
            Write-Host "A release is already live on the new server ($($dd['CURRENT'])): deploy.sh is not run again."
        } else {
            [void](Invoke-Remote 'destination' 'recent-writes-dest')
            Write-Host "`ndeploy.sh will ask: press Enter (the old backend is already stopped), type OLD BACKEND STOPPED, then y." -ForegroundColor Yellow
            $r = Invoke-Remote 'destination' "deploy-dest --ref $ref" -Interactive -AllowFail
            if ($r['_CODE'] -ne 0) {
                Write-Host "deploy.sh failed (exit $($r['_CODE'])). The old backend is stopped; maintenance is still active." -ForegroundColor Red
                Write-Host "Fix and run -Step cutover again, or go back: -Step rollback" -ForegroundColor Red
                Stop-Migration 'deployment on the new server failed'
            }
        }
        Set-CutoverMark 'deployed'
    }
    Write-Host '== health of the new server'
    if (-not (Test-DestHealth)) { Stop-Migration 'the new server is not healthy: investigate, or -Step rollback' }
    Set-CutoverMark 'healthy'
    Write-Host @"

The new server runs $rev, matchmaking is still CLOSED (maintenance).
Until finalize, its backend does not start at boot (safe rollback). If the new server reboots before
finalize, check that the old backend is stopped, then on the new server: sudo systemctl start dehla-pakad
Manual now:
  1. DNS: point A $($Cfg.Domain) and A www.$($Cfg.Domain) (not needed if www is a CNAME) to $($Cfg.Destination.PublicIPv4)$(if ($Cfg.Destination.PublicIPv6) {" and AAAA to $($Cfg.Destination.PublicIPv6)"} elseif ($Cfg.Source.PublicIPv6) {'; DELETE any AAAA records (the new server has no IPv6)'}).
  2. Wait for the old TTL, then: .\migrate-vps.ps1 -Config "$Config" -Step verify-public
"@
    Complete-Step 'cutover'
}

function Step-VerifyPublic {
    Assert-Done 'cutover'
    $ok = $true
    foreach ($name in @($Cfg.Domain, "www.$($Cfg.Domain)")) {
        $ips = @()
        try { $ips = @([System.Net.Dns]::GetHostAddresses($name) | ForEach-Object { $_.IPAddressToString }) } catch { }
        $v4 = @($ips | Where-Object { $_ -match '^\d+\.' })
        $ok = (Write-Check "DNS $name -> new server" ($v4.Count -gt 0 -and -not ($v4 | Where-Object { $_ -ne $Cfg.Destination.PublicIPv4 })) ($ips -join ', ')) -and $ok
        # A leftover AAAA record would keep sending IPv6 players (and certificate renewal) to the old server.
        try {
            $v6 = Get-AAAA $name
            $want6 = ''; if ($Cfg.Destination.PublicIPv6 -ne '') { $want6 = ([System.Net.IPAddress]$Cfg.Destination.PublicIPv6).ToString() }
            $ok = (Write-Check "DNS $name has no AAAA record for another server" (-not ($v6 | Where-Object { ([System.Net.IPAddress]$_).ToString() -ne $want6 })) ($v6 -join ', ')) -and $ok
        } catch { $ok = (Write-Check "DNS $name AAAA lookup" $false $_.Exception.Message) -and $ok }
    }
    try {
        $resp = Invoke-WebRequest -Uri "https://$($Cfg.Domain)/api/" -UseBasicParsing -TimeoutSec 15
        $ok = (Write-Check 'https API with a trusted certificate' ($resp.Content -match 'Dehla Pakad API') $resp.StatusCode) -and $ok
    } catch { $ok = (Write-Check 'https API with a trusted certificate' $false $_.Exception.Message) -and $ok }
    $ok = (Test-DestHealth) -and $ok
    if (-not $ok) { Stop-Migration 'not verified yet (DNS may still be propagating): run verify-public again later' }
    Write-Host "`nIn a browser: sign in, check the green 'Online' status and Admin > System health, then -Step reopen."
    Complete-Step 'verify-public'
}

function Step-Reopen {
    $target = 'destination'
    if (Get-Prop $State.steps 'rollback') { $target = 'source' } else { Assert-Done 'verify-public' }
    $m = Invoke-Remote $target 'maintenance-status' -NoDryRunFlag
    if ($m['MAINT_STATE'] -eq 'operational') {
        Write-Host 'Matchmaking is already open (maintenance operational): nothing to reopen.'
    } else {
        [void](Invoke-Remote $target 'maintenance-reopen' -Interactive)
        $m = Invoke-Remote $target 'maintenance-status' -NoDryRunFlag
    }
    if (-not $DryRun -and $m['MAINT_STATE'] -ne 'operational') { Stop-Migration "maintenance is still $($m['MAINT_STATE'])" }
    if ($target -eq 'destination') { Complete-Step 'reopen' } else { Write-Host "Old server: maintenance $($m['MAINT_STATE'])." }
}

function Step-Finalize {
    Assert-Done 'reopen'
    $f = Invoke-Remote 'destination' 'finalize-dest'
    if (-not $DryRun) { [void](Write-Check 'certificate renewal (certbot renew --dry-run)' ($f['CERTBOT'] -eq 'ok') $f['CERTBOT'] -Warn) }
    [void](Invoke-Remote 'destination' "cleanup --owner $($Cfg.Destination.User)")
    [void](Invoke-Remote 'source' "cleanup --owner $($Cfg.Source.User)")
    Write-Host @"

Manual, after a few quiet days on the new server:
  - MongoDB Atlas: remove $($Cfg.Source.PublicIPv4) from Network Access.
  - Old server: leave dehla-pakad stopped and disabled (it must never start again on this database);
    keep it until you are sure, then stop coturn there (if it runs) and cancel/wipe it. It still holds secrets and backups.
  - Raise the DNS TTL again.
  - First deploy on the new server: as usual, deploy.sh <tag> (no --first-deploy). Its first rollback target
    is the release this migration installed; older releases stay on the old server only.
"@
    Complete-Step 'finalize'
}

function Step-Rollback {
    # Always both actions, whatever the checkpoints say (a lost connection can leave them behind the
    # servers): the new backend is stopped first, then the old one started (a no-op if it runs).
    Write-Host @"

ROLLBACK to the old server ($($Cfg.Source.Host)):
  1. stop and disable the backend on the new server (and verify no uvicorn runs there)
  2. start and enable the backend on the old server, health check; the maintenance state is not changed
  The database is not changed. If DNS already points to the new server, point it back by hand.
"@
    Confirm-Typed 'Roll back.' 'ROLLBACK'
    # An unreachable new server must not block the rollback: it falls through to the power-off confirmation.
    try { $d = Invoke-Remote 'destination' 'stop-dest' -AllowFail } catch { Write-Host $_.Exception.Message -ForegroundColor Red; $d = @{ '_CODE' = 255 } }
    if ($d['_CODE'] -ne 0 -or $d['UVICORN_PROCS'] -ne '0') {
        Write-Host 'The new server could not be confirmed stopped. Two backends must never run on one database.' -ForegroundColor Red
        Write-Host 'Stop it through the provider console (power off), then confirm here.' -ForegroundColor Red
        Confirm-Typed 'Is the new server powered off or its backend stopped?' 'NEW BACKEND STOPPED'
        if (Get-Prop $State.steps 'finalize') {
            Write-Host 'WARNING: finalize enabled the new backend at boot. Do not power the new server on while the old one serves' -ForegroundColor Red
            Write-Host 'this database: boot it in the provider''s rescue mode and disable dehla-pakad first, or reinstall it.' -ForegroundColor Red
        } else {
            Write-Host 'The new backend is not enabled at boot (finalize was not run): powering the new server on again does not start it.' -ForegroundColor Yellow
            Write-Host 'Once it is reachable, run -Step rollback again to confirm it is stopped and disabled.' -ForegroundColor Yellow
        }
    }
    $s = Invoke-Remote 'source' 'start-source'
    $ok = (Write-Check 'old backend active' ($s['SERVICE_ACTIVE'] -eq 'active')) -and (Write-Check 'API answers' ($s['API'] -match 'Dehla Pakad API'))
    [void](Write-Check 'revision' ($s['REVISION'] -eq $State.facts.revision) $s['REVISION'])
    if (-not $DryRun) { Set-Prop $State.steps 'rollback' (Get-Date).ToString('s'); Save-State $State }
    if (-not $ok) { Stop-Migration 'the old backend did not come back healthy: check journalctl -u dehla-pakad there' }
    Write-Host "`nBack on the old server. Maintenance: $($s['MAINT_STATE']) / $($s['MAINT_MODE']). Point DNS back if it was changed; if maintenance is active, then: -Step reopen"
}

function Step-Cleanup {
    [void](Invoke-Remote 'source' "cleanup --owner $($Cfg.Source.User)")
    [void](Invoke-Remote 'destination' "cleanup --owner $($Cfg.Destination.User)")
}

# ------------------------------------------------------------------ main
try { $Cfg = Read-MigrationConfig $Config } catch { Write-Host $_.Exception.Message -ForegroundColor Red; exit 1 }
New-Item -ItemType Directory -Force -Path $Cfg.WorkDir | Out-Null
$Ssh = Get-SshExe 'ssh'
$Scp = Get-SshExe 'scp'
$SshConfig = Write-SshConfig
$State = Get-State
$log = Join-Path $Cfg.WorkDir ("migrate-{0}-{1}.log" -f (Get-Date -Format 'yyyyMMdd-HHmmss'), $Step)
$transcript = $false
if ($Step -ne 'status') { try { Start-Transcript -LiteralPath $log | Out-Null; $transcript = $true } catch { } }
try {
    if ($DryRun) { Write-Host 'DRY RUN: read-only checks run; changes are only printed.' -ForegroundColor Yellow }
    $forward = @('provision', 'transfer', 'prepare', 'cutover', 'verify-public', 'finalize')
    if ((Get-Prop $State.steps 'rollback') -and ($forward -contains $Step)) {
        Stop-Migration "this migration was rolled back: '$Step' could enable or start the new backend again while the old one runs. Wipe the new server and start over with a new WorkDir"
    }
    switch ($Step) {
        'status' { Step-Status }
        'preflight' { Step-Preflight }
        'provision' { Step-Provision }
        'transfer' { Step-Transfer }
        'prepare' { Step-Prepare }
        'cutover' { Step-Cutover }
        'verify-public' { Step-VerifyPublic }
        'reopen' { Step-Reopen }
        'finalize' { Step-Finalize }
        'rollback' { Step-Rollback }
        'cleanup' { Step-Cleanup }
    }
} catch {
    Write-Host "`n$($_.Exception.Message)" -ForegroundColor Red
    if ($transcript) { Stop-Transcript | Out-Null }
    exit 1
}
if ($transcript) { Stop-Transcript | Out-Null }
exit 0
