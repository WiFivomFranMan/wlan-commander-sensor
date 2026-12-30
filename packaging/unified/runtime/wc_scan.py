"""Bounded active scans with process-owned reservations and interface restoration."""
from contextlib import contextmanager
import os
from pathlib import Path
import re
import signal
import subprocess
import sys

import wc_resources


def run(*args, **kwargs):
    return subprocess.run(list(args), check=True, text=True, capture_output=True, timeout=35, **kwargs)


@contextmanager
def managed_interface(interface, network=Path('/sys/class/net')):
    if not re.fullmatch(r'[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,14}', interface):
        raise ValueError('invalid interface')
    phy = (network / interface / 'phy80211').resolve(strict=True)
    leases = wc_resources.call(dict(op='status'))
    if not any(lease['pid'] == os.getpid() and phy.name in lease['resources'] for lease in leases):
        raise ValueError('Scanner must own its radio before interface preparation')
    originals = []
    for path in network.iterdir():
        if (path / 'phy80211').exists() and (path / 'phy80211').resolve() == phy:
            up = bool(int((path / 'flags').read_text().strip(), 16) & 1)
            originals.append((path.name, up))
    temporary = 'wcscan' + str(os.getpid())
    if (network / temporary).exists():
        raise ValueError('temporary scan interface already exists')
    created = False
    try:
        for name, up in originals:
            if up:
                run('ip', 'link', 'set', name, 'down')
        run('iw', 'phy', phy.name, 'interface', 'add', temporary, 'type', 'managed')
        created = True
        run('ip', 'link', 'set', temporary, 'up')
        yield temporary
    finally:
        errors = []
        if created:
            try:
                run('iw', 'dev', temporary, 'del')
            except (OSError, subprocess.SubprocessError) as error:
                errors.append(str(error))
        for name, up in originals:
            if up:
                try:
                    run('ip', 'link', 'set', name, 'up')
                except (OSError, subprocess.SubprocessError) as error:
                    errors.append(str(error))
        if errors:
            raise ValueError('Scanner could not restore radio interfaces: ' + '; '.join(errors))


def scan(interface):
    with managed_interface(interface) as prepared:
        return run('iw', 'dev', prepared, 'scan').stdout


if __name__ == '__main__':
    def interrupted(signum, frame):
        raise InterruptedError('Scan cancelled')
    signal.signal(signal.SIGTERM, interrupted)
    signal.signal(signal.SIGINT, interrupted)
    try:
        print(scan(sys.argv[1]), end='')
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        print(str(error), file=sys.stderr)
        sys.exit(1)
