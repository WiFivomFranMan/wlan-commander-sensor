"""No unattended Debian upgrades on an A/B image, on any board.

The image is the update unit (wc-update), and what the owner installs with apt
is the owner's choice, carried by wc_userlayer. apt-daily and
apt-daily-upgrade only got in the way: on the WLAN Pi Pro (2.1.30 and 2.1.34)
apt-daily-upgrade.service waited about 60 s for network-online on every boot,
failed, left the system degraded, and would otherwise have written unattended
upgrades to flash.

The timers and their services are masked in the base, exactly as `systemctl
mask` does (a link to /dev/null in /etc/systemd/system), with their timer
enablement removed. apt itself is untouched, so `apt update`/`apt install` by
hand work as on any Debian system. Because the masks are part of the base
manifest, they are never the owner's /etc edit; an owner who unmasks or
enables them has made one, and wc_userlayer carries it.
"""
import os
from pathlib import Path

UNITS = ('apt-daily.timer', 'apt-daily-upgrade.timer', 'apt-daily.service', 'apt-daily-upgrade.service')
SYSTEM = 'etc/systemd/system'


def install(root):
    """Mask the units in an offline root. Pure filesystem work, like `systemctl --root mask`."""
    root = Path(root)
    system = root/SYSTEM
    for wants in system.glob('*.wants'):
        for unit in UNITS:
            link = wants/unit
            if link.is_symlink():
                link.unlink()                         # `systemctl disable`
    system.mkdir(parents=True, exist_ok=True)
    for unit in UNITS:
        path = system/unit
        if path.is_symlink() or path.is_file():
            path.unlink()
        os.symlink('/dev/null', path)
    return list(UNITS)


def validate(root):
    """Raise unless every unit is masked, none is enabled, and apt is still there for the owner."""
    root = Path(root)
    system = root/SYSTEM
    for unit in UNITS:
        path = system/unit
        if not path.is_symlink() or os.readlink(path) != '/dev/null':
            raise ValueError(f'{unit} is not masked: unattended upgrades would run on an A/B image')
    enabled = sorted(str(p.relative_to(root)) for unit in UNITS for p in system.glob('*.wants/' + unit))
    if enabled:
        raise ValueError('unattended upgrade units still enabled: ' + ', '.join(enabled))
    if not (root/'usr/bin/apt-get').exists():
        raise ValueError('apt-get is missing: the owner must still be able to run apt by hand')
    return list(UNITS)
