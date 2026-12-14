# Copy to a folder OUTSIDE the repository (e.g. C:\dehla-migrate\migrate.psd1) and fill in.
# No secrets belong here: authentication uses your SSH keys; server secrets are copied server to server.
@{
    Domain      = 'dehlapakad.tech'

    # Current production server (the old VPS).
    Source      = @{
        Host         = '203.0.113.10'       # address used for SSH
        Port         = 22
        User         = 'root'               # root, or a user with passwordless sudo
        IdentityFile = 'C:\Users\you\.ssh\id_ed25519'   # optional; '' uses your SSH agent / defaults
        PublicIPv4   = '203.0.113.10'       # the address DNS points to today (it is in turnserver.conf)
        PublicIPv6   = ''                   # the server's own IPv6; required if it has one, even without an AAAA record
    }

    # New server: fresh Ubuntu 24.04 LTS, reachable by SSH key, nothing of the site installed.
    Destination = @{
        Host         = '198.51.100.20'
        Port         = 22
        User         = 'root'
        IdentityFile = 'C:\Users\you\.ssh\id_ed25519'
        PublicIPv4   = '198.51.100.20'
        PublicIPv6   = ''                   # '' = the site will be IPv4 only on the new server
    }

    # Optional: a known_hosts file with both servers' verified host keys ('' = your normal known_hosts).
    KnownHostsFile = ''

    # Logs, state.json (checkpoints) and the generated ssh_config. Must be outside the repository.
    WorkDir     = 'C:\dehla-migrate\work'
}
