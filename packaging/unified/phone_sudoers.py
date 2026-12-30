"""Exactly what the sensor login may run as root for the phones, and the gate on it.

The phones reach the sensor over SSH as the login and use `sudo -n` for these
commands only: the monitoring add-on relay (wc_monitoring), the update
preflight report and drop choices (wc_userlayer), the Tailscale controls the
console gives the owner (wc_tailscale, Architecture-Documentation/unified/tailscale-component.md),
and the phone's own charging report to the A7Z power profile (wc-power-profile
host-power).
The storage inspection command accepts no arguments and cannot mutate media.
Nothing else, and no other subcommand of any of them: never `upgrade-job`, which
must run as its own unit rather than in an SSH session.
"""
from pathlib import Path
import subprocess

FILES = {
    'etc/sudoers.d/wc-storage-inspect':
        'wlanpi ALL=(root) NOPASSWD: /usr/local/sbin/wc-storage-inspect ""\n',
    'etc/sudoers.d/wc-monitoring':
        'Cmnd_Alias WC_MONITORING = /usr/local/sbin/wc-monitoring status, /usr/local/sbin/wc-monitoring enable, '
        '/usr/local/sbin/wc-monitoring disable, /usr/local/sbin/wc-monitoring install-file /data/home/wlanpi/*\n'
        'wlanpi ALL=(root) NOPASSWD: WC_MONITORING\n',
    # `report` takes no arguments; `choose` takes only its own options (the CLI
    # parses everything after it as choose's, never as another subcommand).
    'etc/sudoers.d/wc-userlayer':
        'Cmnd_Alias WC_USERLAYER = /usr/local/sbin/wc-userlayer report, /usr/local/sbin/wc-userlayer choose *\n'
        'wlanpi ALL=(root) NOPASSWD: WC_USERLAYER\n',
    # The console's Tailscale actions, one for one. Settings and the auth key
    # arrive as files in the login's home; the CLI checks the paths itself.
    'etc/sudoers.d/wc-tailscale':
        'Cmnd_Alias WC_TAILSCALE = ' + ', '.join('/usr/local/sbin/wc-tailscale ' + c for c in (
            'status', 'status --login', 'baseline', 'health *', 'settings show', 'settings set --file /data/home/wlanpi/*',
            'connect', 'disconnect', 'logout', 'adopt --mode manage_myself', 'adopt --mode commander',
            'upgrade', 'upgrade --to *', 'upgrade-status')) + '\n'
        'wlanpi ALL=(root) NOPASSWD: WC_TAILSCALE\n',
    # The phone says whether it is charging, or that its owner chose full speed; only these
    # four words, never `run` or `early`. Boards with their own supply never read the report.
    'etc/sudoers.d/wc-power-profile':
        'Cmnd_Alias WC_POWER_PROFILE = /usr/local/sbin/wc-power-profile host-power charging, '
        '/usr/local/sbin/wc-power-profile host-power battery, '
        '/usr/local/sbin/wc-power-profile host-power full-speed, '
        '/usr/local/sbin/wc-power-profile host-power full-speed-again\n'
        'wlanpi ALL=(root) NOPASSWD: WC_POWER_PROFILE\n',
}


def install(write):
    for path, text in FILES.items():
        write('/' + path, text, 0o440)


def validate(root, visudo=None):
    """Each file exactly as shipped, 0440, and accepted by visudo -c (the root's own by default)."""
    root = Path(root)
    for path, text in FILES.items():
        target = root/path
        if not target.is_file() or target.read_text() != text:
            raise ValueError(f'/{path} differs from what the phones are allowed')
        if target.stat().st_mode & 0o777 != 0o440:
            raise ValueError(f'/{path} must be mode 0440')
        command = [visudo, '-cf', str(target)] if visudo else ['chroot', str(root), 'visudo', '-cf', '/' + path]
        result = subprocess.run(command, capture_output=True, text=True)
        if result.returncode:
            raise ValueError(f'visudo refuses /{path}: {(result.stdout + result.stderr).strip()[:200]}')
