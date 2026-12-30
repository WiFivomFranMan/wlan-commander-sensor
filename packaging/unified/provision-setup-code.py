#!/usr/bin/env python3
"""Record a per-card setup code during a verified factory flash.

Run as root only after the image has been written and read back. Mount its
CONFIGFS partition read/write, then pass that mount and an off-card record
path. The first boot consumes this code instead of generating an unknown one.
Neither the generic image nor a published artifact contains the secret.
"""
import argparse
import json
import os
from pathlib import Path
import plistlib
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent / 'runtime'))
import wc_identity


def output(*args):
    return subprocess.check_output(args, text=True, timeout=10).strip()


def macos_volume(mount):
    details = plistlib.loads(subprocess.check_output(
        ['diskutil', 'info', '-plist', str(mount)], timeout=10))
    if (details.get('MountPoint') != str(mount) or
            details.get('VolumeName') != 'CONFIGFS' or
            not details.get('RemovableMedia') or
            not details.get('ParentWholeDisk')):
        raise ValueError('target is not the mounted removable CONFIGFS partition')
    return details['DeviceNode'], '/dev/' + details['ParentWholeDisk']


def macos_parent_disk(path):
    usage = subprocess.check_output(['df', '-P', str(path)], text=True, timeout=10)
    device = usage.splitlines()[-1].split()[0]
    details = plistlib.loads(subprocess.check_output(
        ['diskutil', 'info', '-plist', device], timeout=10))
    if not details.get('ParentWholeDisk'):
        raise ValueError('cannot establish off-card record location')
    return '/dev/' + details['ParentWholeDisk']


def provision(mount, record, *, inspect=output, secret=wc_identity.new_secret,
              expected_disk=None):
    mount = Path(mount).resolve(strict=True)
    record = Path(record).resolve(strict=False)
    if not mount.is_dir() or not record.parent.is_dir():
        raise ValueError('mount and record parent must exist')
    if mount == record or mount in record.parents:
        raise ValueError('record must be stored off the card')
    if sys.platform == 'darwin' and inspect is output:
        source, whole_disk = macos_volume(mount)
        if expected_disk is None:
            raise ValueError('--expected-disk is required on macOS')
        if whole_disk != expected_disk:
            raise ValueError('CONFIGFS belongs to a different whole disk')
        if macos_parent_disk(record.parent) == whole_disk:
            raise ValueError('record must be stored on a different disk')
    else:
        source = inspect('findmnt', '-n', '-o', 'SOURCE', '--target', str(mount))
        if not source.startswith('/dev/') or inspect('blkid', '-s', 'LABEL', '-o', 'value', source) != 'CONFIGFS':
            raise ValueError('target is not a mounted CONFIGFS partition')
    seed = mount / wc_identity.SEED_NAME
    if seed.exists() or (mount / wc_identity.SETUP_NAME).exists() or record.exists():
        raise ValueError('card or record already has a setup code')
    code = secret()
    wc_identity.parse_preprovisioned_code('WLAN Commander setup seed\nCode: ' + code + '\n')
    body = 'WLAN Commander setup seed\nCode: ' + code + '\n'
    fd = os.open(seed, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, 'w') as stream:
            stream.write(body)
            stream.flush()
            os.fsync(stream.fileno())
        record_fd = os.open(record, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(record_fd, 'w') as stream:
            json.dump({'schema': 1, 'code': code, 'configfs_source': source,
                       'created_at': int(time.time())}, stream)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        seed.unlink(missing_ok=True)
        raise
    return source


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--configfs-mount', type=Path, required=True)
    parser.add_argument('--record', type=Path, required=True,
                        help='private off-card file; must not already exist')
    parser.add_argument('--expected-disk', help='required on macOS; e.g. /dev/disk16')
    args = parser.parse_args()
    if sys.platform != 'darwin' and os.geteuid() != 0:
        parser.error('root is required')
    try:
        source = provision(args.configfs_mount, args.record,
                           expected_disk=args.expected_disk)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        parser.exit(1, f'provision-setup-code: {error}\n')
    print(f'Per-card setup code saved to {args.record} (mode 0600); CONFIGFS {source} seeded.')


if __name__ == '__main__':
    main()
