#!/usr/bin/env python3
"""A sensor's screen and serial console ask for a password.

Armbian's base image signs in as root on every screen and serial console, through two drop-ins
that its first-login script deletes. That script is masked here, so the drop-ins stayed and every
image to 2.1.60 gave a root shell to whoever attached a keyboard and a screen.

`install` removes them; install-runtime.py calls it. `validate` is run on every built image. It refuses a console login without a password, by
whatever route, and also an image with no login prompt at all: the console is how a sensor without
a network is repaired, as `wlanpi` with the owner's password. The only file updates carry for that
is /data/settings/login-shadow; the drop-ins are part of the old base, so wc_userlayer leaves them
behind (tests/test_console_login.py).
"""
import argparse
import os
from pathlib import Path
import re
import sys

SYSTEM = 'etc/systemd/system'
# What armbian-firstlogin deletes after the first login, no more and no less.
ARMBIAN = tuple(f'{SYSTEM}/{unit}.service.d/override.conf'
                for unit in ('getty@', 'getty@tty1', 'serial-getty@', 'serial-getty@ttyGS0'))
# wc_identity writes the setup code to the file this points at, while the sensor waits for setup.
ISSUE, SETUP_ISSUE = 'etc/issue.d/wlan-commander.issue', '/run/wc-setup/issue'
BANNER = 'WLAN Commander sensor \\n \\l\n\n'            # agetty: \n is the sensor's name, \l the console
UNIT_DIRS = (SYSTEM, 'usr/local/lib/systemd/system', 'usr/lib/systemd/system')
CREDENTIALS = ('etc/credstore', 'etc/credstore.encrypted', 'usr/lib/credstore', 'usr/lib/credstore.encrypted')

LOGIN = re.compile(r'''(?:^|[\s/'"])(?:agetty|getty|login)(?=[\s'"]|$)''')
# agetty: --autologin/-a names the user, --skip-login/-n asks for none. login: -f trusts the name.
UNATTENDED = re.compile(r'''(?:^|[\s'"])(?:--au\S*|--sk\S*|-[0-9A-Za-z]*[an][0-9A-Za-z]*|-f)(?=[\s'"]|$)''')
# systemd hands these to agetty and login; the stock units import agetty.* and login.*.
CREDENTIAL = re.compile(r'(?:agetty\.autologin|login\.noauth)\b')


def settings(path):
    """The Key=value lines of a unit file, with continued lines joined and comments left out."""
    text = re.sub(r'\\\n', ' ', path.read_text(errors='replace'))
    for line in text.splitlines():
        key, separator, value = line.strip().partition('=')
        if separator and not key.startswith(('#', ';')):
            yield key.strip(), value.strip()


def unattended(root):
    """Every file in the image that signs somebody in on a console without a password."""
    root, found = Path(root), []
    for directory in UNIT_DIRS:
        for path in sorted((root / directory).rglob('*')):
            if path.is_symlink() or not path.is_file():
                continue                              # a link's target is looked at where it is
            if any((key.startswith('Exec') and LOGIN.search(value) and UNATTENDED.search(value))
                   or ('Credential' in key and CREDENTIAL.search(value)) for key, value in settings(path)):
                found.append(str(path.relative_to(root)))
        # A root shell on tty9, for debugging a boot.
        found += [str(p.relative_to(root)) for p in sorted((root / directory).glob('*.wants/debug-shell.service'))]
    for directory in CREDENTIALS:
        found += [str(p.relative_to(root)) for p in sorted((root / directory).glob('*')) if CREDENTIAL.search(p.name)]
    return found


def install(root):
    """Remove Armbian's automatic root login from an offline root; let the login prompts show the setup code."""
    root = Path(root)
    link = root / ISSUE
    link.parent.mkdir(parents=True, exist_ok=True)
    link.unlink(missing_ok=True)
    link.symlink_to(SETUP_ISSUE)
    (root / 'etc/issue').write_text(BANNER)
    for name in ARMBIAN:
        path = root / name
        path.unlink(missing_ok=True)
        if path.parent.is_dir() and not any(path.parent.iterdir()):
            path.parent.rmdir()
    validate(root)


def validate(root):
    """Raise unless every console asks for a password, and there is a console to ask."""
    root = Path(root)
    found = unattended(root)
    if found:
        raise ValueError('the image signs in on a console without a password: ' + ', '.join(found))
    for line in (root / 'etc/shadow').read_text().splitlines():
        name, password = line.split(':')[:2]
        if not password:
            raise ValueError(f'{name} has an empty password: a console would let anyone in')
        if name == 'root' and not password.startswith(('!', '*')):
            raise ValueError('root has a password: it would be the same on every sensor')
    for unit in ('getty@.service', 'serial-getty@.service'):
        if (root / SYSTEM / unit).is_symlink() or not (root / 'usr/lib/systemd/system' / unit).is_file():
            raise ValueError(f'{unit} is masked or missing: a sensor without a network could not be repaired')
    if not (root / SYSTEM / 'getty.target.wants/getty@tty1.service').is_symlink():
        raise ValueError('no login prompt on the screen: a sensor without a network could not be repaired')
    if not os.access(root / 'usr/lib/systemd/system-generators/systemd-getty-generator', os.X_OK):
        raise ValueError('no login prompt on the serial console: systemd-getty-generator is missing')
    if not (root / ISSUE).is_symlink() or os.readlink(root / ISSUE) != SETUP_ISSUE:
        raise ValueError('the login prompts would not show the setup code')


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('command', choices=['validate'], help='check a root; reads only')
    parser.add_argument('root', type=Path)
    args = parser.parse_args()
    try:
        validate(args.root)
    except (OSError, ValueError) as error:
        sys.exit(f'console_login: {error}')


if __name__ == '__main__':
    main()
