#!/usr/bin/env python3
"""Bounded, read-only EEPROM probe. Also embedded in the phone's SSH client."""
import datetime
import json
from pathlib import Path
import subprocess

MIN_AB_TIMESTAMP = 1666224000
PROMOTED_AB_TIMESTAMP = 1666090664
PROMOTED_AB_VERSION = '23aa699d0e70ed543c1ddcd17bed6446bfb6866e'


def supports_ab(stamp, version, capabilities):
    """Accept the Oct 18 image promoted unchanged to stable on Oct 20."""
    if capabilities is not None and capabilities & 12 != 12:
        return False
    if stamp >= MIN_AB_TIMESTAMP:
        return True
    return (stamp == PROMOTED_AB_TIMESTAMP and version == PROMOTED_AB_VERSION
            and capabilities is not None and capabilities & 12 == 12)


def inspect(root=Path('/'), fallback=True):
    def read(name):
        try:
            with (root / name.lstrip('/')).open('rb') as stream:
                value = stream.read(4097)
            return value if len(value) <= 4096 else None
        except OSError:
            return None

    def text(name):
        value = read(name)
        return value.rstrip(b'\0\n').decode('utf-8', errors='replace') if value else None

    def number(name):
        value = read(name)
        return int.from_bytes(value, 'big') if value is not None and len(value) == 4 else None

    tree = '/proc/device-tree/'
    loader = tree + 'chosen/bootloader/'
    compatible = (text(tree + 'compatible') or '').split('\0')
    pi = any(c.startswith('raspberrypi,') for c in compatible)
    eeprom = any(c in compatible for c in ('raspberrypi,4-model-b', 'raspberrypi,5-model-b',
                'raspberrypi,4-compute-module', 'raspberrypi,5-compute-module',
                'raspberrypi,400', 'raspberrypi,500'))
    stamp = number(loader + 'build-timestamp')
    version = text(loader + 'version')
    # This command only queries firmware. Never invoke rpi-eeprom-update as a probe.
    if eeprom and stamp is None and fallback:
        try:
            result = subprocess.run(['vcgencmd', 'bootloader_version'], capture_output=True,
                                    text=True, timeout=5)
            if result.returncode == 0 and len(result.stdout) <= 4096:
                import re
                for line in result.stdout.splitlines():
                    if re.fullmatch(r'version [0-9a-f]{7,64}', line):
                        version = line.split()[1]
                    match = re.fullmatch(r'timestamp ([0-9]{9,10})', line)
                    if match:
                        stamp = int(match[1])
        except (OSError, subprocess.SubprocessError):
            pass
    caps = number(loader + 'capabilities')
    if not eeprom:
        state, reason = ('not_applicable', 'This device does not use a supported Raspberry Pi EEPROM')
    elif stamp is None or not 946684800 <= stamp <= 4102444800:
        state, reason = ('unknown', 'EEPROM version could not be verified')
    elif not supports_ab(stamp, version, caps):
        state, reason = ('update_required', 'EEPROM does not support the required A/B trial boot')
    else:
        state, reason = ('compatible', 'EEPROM supports the required A/B trial boot')
    revision = number(tree + 'system/linux,revision')
    release = text('/etc/wlan-commander-release') or ''
    return dict(schema=1, model=text(tree + 'model'), revision=f'{revision:08x}' if revision is not None else None,
                serial=text(tree + 'serial-number'), boot_id=text('/proc/sys/kernel/random/boot_id'),
                compatible=compatible, is_pi=pi, has_eeprom=eeprom, timestamp=stamp, version=version,
                date=datetime.datetime.fromtimestamp(stamp, datetime.timezone.utc).strftime('%Y-%m-%d')
                     if stamp is not None and 946684800 <= stamp <= 4102444800 else None,
                capabilities=caps, signed=number(loader + 'signed'), boot_mode=number(loader + 'boot-mode'),
                minimum_manufacture_version=number(tree + 'chosen/rpi-min-boot-ver'),
                compatibility=state, reason=reason,
                commander='WC_LAYOUT=unified-ab-v2' in release.splitlines(),
                maintenance_installed=False,
                update_available=False, update_reason='Guided EEPROM maintenance is not installed',
                target=None, operation=None)


if __name__ == '__main__':
    print(json.dumps(inspect(), separators=(',', ':')))
