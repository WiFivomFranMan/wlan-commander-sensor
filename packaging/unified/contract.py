#!/usr/bin/env python3
"""Shared build/update compatibility contract; deliberately has no write operations."""
import hashlib
import json
import re
from pathlib import Path

PRODUCT = 'wlan-commander-sensor'
LAYOUT = 'unified-ab-v2'
BOOT_ABI = 'wc-ab-v2-2'
LEGACY_BOARDS = ('wlanpi-go', 'raspberry-pi-5', 'nanopi-zero2', 'wlanpi-pro')
# supported_boards in a manifest must equal one of these two lists exactly, in
# every validator already in the field, so it can never grow again without a
# bridge on every sensor.
MANIFEST_BOARDS = LEGACY_BOARDS + ('raspberry-pi-4',)
# Boards added after that, named in the manifest's added_boards. Validators that
# predate a board ignore the key; a board's own sensors ship with one that reads it.
# Frozen as well: 2.1.42 and 2.1.43 require added_boards to be a prefix of exactly
# this tuple, so a new entry here would refuse every update on those units.
ADDED_BOARDS = ('radxa-cubie-a7z',)
# Boards added from 2.1.44 on, named in later_boards. Every validator from 2.1.44
# accepts names it does not know in this list (they are simply not targetable), so
# it can grow without refusing anyone; older validators ignore the key entirely.
LATER_BOARDS = ('raspberry-pi-cm4', 'radxa-cubie-a7s', 'radxa-dragon-q8b')
BOARD_NAME = re.compile(r'[a-z0-9][a-z0-9-]{0,39}')
BOARDS = MANIFEST_BOARDS + ADDED_BOARDS + LATER_BOARDS
# Boards that start through a WLAN Commander loader and its slot record (redundant
# U-Boot environment at 16/17 MiB, wc_committed/wc_trial/bootcount) rather than Pi
# firmware. The Dragon Q8B has no U-Boot: its UEFI firmware starts uefi/loader.c,
# which keeps the same record by the same rules.
UBOOT_BOARDS = ('nanopi-zero2', 'radxa-cubie-a7z', 'radxa-cubie-a7s', 'radxa-dragon-q8b')
# Boot disk of each board: the running root's device pattern (disk, partition
# number) and the disk's logical sector size. Anything else is refused.
BOOT_DISK = {'radxa-cubie-a7z': (r'(/dev/sd[a-z])([56])', 4096)}
DEFAULT_BOOT_DISK = (r'(/dev/mmcblk[0-9]+)p([56])', 512)
KERNEL = '7.3.0+'
DISK_ID = '77637632'
# A release is 2.x.y, or since 2027 year.line.build: 27.1.4 is build 4 of the first line of 2027.
RELEASE = re.compile(r'(?:2|2[7-9]|[3-9][0-9])\.[0-9]{1,4}\.[0-9]{1,6}')


def sha256(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


# The carrier the running device tree was built for: 'bootstrap' (the neutral factory
# tree every CM4 starts on) or a carrier that bootstrap() personalized it to.
NEUTRAL_CARRIERS = ('', 'bootstrap')


def board_from_identity(compatibles, go_product=None, pro_gauge=False, *, experimental_slate=False,
                        carrier='bootstrap'):
    """A CM4 alone is not evidence of a Go; require the live MCU product ID.

    A CM4 with neither the Go's MCU nor the Pro's live gauge is a generic carrier
    (the Raspberry Pi CM4 IO board and the like): it keeps the neutral bootstrap
    tree and gets no carrier personalization. That is only decided while the unit
    still runs the neutral tree. A unit already personalized as a Go or a Pro whose
    identity stops answering (MCU read failure, Pro battery unplugged) is refused,
    never silently demoted to a generic carrier.
    """
    compatible = set(compatibles)
    if experimental_slate and 'glinet,gl-be10000' in compatible:
        return 'glinet-gl-be10000'
    if 'raspberrypi,4-model-b' in compatible:
        return 'raspberry-pi-4'
    if 'raspberrypi,5-model-b' in compatible:
        return 'raspberry-pi-5'
    if 'friendlyarm,nanopi-zero2' in compatible:
        return 'nanopi-zero2'
    if 'radxa,cubie-a7z' in compatible:
        return 'radxa-cubie-a7z'
    if 'radxa,cubie-a7s' in compatible:
        return 'radxa-cubie-a7s'
    if 'radxa,dragon-q8b' in compatible:
        return 'radxa-dragon-q8b'
    if 'raspberrypi,4-compute-module' in compatible:
        if str(go_product) == '14' and pro_gauge:
            raise ValueError('conflicting CM4 carrier identities')
        if str(go_product) == '14':
            return 'wlanpi-go'
        if pro_gauge is True:
            return 'wlanpi-pro'
        if go_product is None and pro_gauge is False and carrier in NEUTRAL_CARRIERS:
            return 'raspberry-pi-cm4'
    raise ValueError('unsupported or unverified sensor hardware')


def label(release):
    """The manifest's `version` for a release.

    Every sensor up to 2.1.62 refuses an update whose manifest does not say 2.x.y there. A year number
    is therefore written as 2.<year * 100 + line>.<build>, 27.1.4 as 2.2701.4, and the manifest's
    `release` carries the number itself. Nobody sees the label: WC_VERSION, the file names and the
    catalogue all say 27.1.4, and that is what an old updater compares.
    """
    if not isinstance(release, str) or not RELEASE.fullmatch(release):
        raise ValueError('invalid release version')
    year, line, build = map(int, release.split('.'))
    if year == 2:
        if line >= 2700:
            raise ValueError('invalid release version')
        return release
    if f'{year}.{line}.{build}' != release or not 1 <= line <= 99:
        raise ValueError('invalid release version')
    return f'2.{year * 100 + line}.{build}'


def release_of(value):
    """The release a validated manifest describes: what the sensor calls itself."""
    return value.get('release', value['version'])


def manifest(version, kernel_release, root_hash, boot_hash):
    result = dict(schema=2, product=PRODUCT, version=label(version), layout=LAYOUT,
                  bootloader_abi=BOOT_ABI, supported_boards=list(MANIFEST_BOARDS),
                  added_boards=list(ADDED_BOARDS), later_boards=list(LATER_BOARDS),
                  architecture='arm64', page_size=4096, kernel_release=kernel_release,
                  root_sha256=root_hash, boot_tree_sha256=boot_hash)
    if result['version'] != version:
        result['release'] = version
    validate_manifest(result)
    return result


def validate_manifest(value, board=None, layout=LAYOUT, bootloader_abi=BOOT_ABI):
    if not isinstance(value, dict):
        raise ValueError('manifest must be an object')
    exact = dict(schema=2, product=PRODUCT, layout=LAYOUT, bootloader_abi=BOOT_ABI,
                 architecture='arm64', page_size=4096, kernel_release=KERNEL)
    for key, expected in exact.items():
        if type(value.get(key)) is not type(expected) or value[key] != expected:
            raise ValueError(f'incompatible manifest {key}')
    if layout != LAYOUT:
        raise ValueError('reinstallation required: incompatible installed partition layout')
    if bootloader_abi != BOOT_ABI:
        raise ValueError('reinstallation required: incompatible installed bootloader')
    if value.get('supported_boards') not in (list(MANIFEST_BOARDS), list(LEGACY_BOARDS)):
        raise ValueError('artifact does not cover the unified board set')
    added = value.get('added_boards', [])
    # A prefix: an artifact built before a later addition still covers the earlier ones.
    if type(added) is not list or added != list(ADDED_BOARDS[:len(added)]):
        raise ValueError('artifact names unknown added boards')
    later = value.get('later_boards', [])
    if (type(later) is not list or len(later) > 64 or len(set(later)) != len(later)
            or any(type(name) is not str or not BOARD_NAME.fullmatch(name) for name in later)):
        raise ValueError('invalid later_boards')
    if board is not None and (board not in BOARDS or board not in value['supported_boards'] + added + later):
        raise ValueError('unsupported or unverified sensor hardware')
    if not isinstance(value.get('version'), str) or not re.fullmatch(r'2\.\d+\.\d+', value['version']):
        raise ValueError('invalid v2 release version')
    if label(value.get('release', value['version'])) != value['version']:
        raise ValueError('the release and its label in the manifest disagree')
    for key in ('root_sha256', 'boot_tree_sha256'):
        if not isinstance(value.get(key), str) or not re.fullmatch('[0-9a-f]{64}', value[key]):
            raise ValueError(f'invalid {key}')
    return value


def load_manifest(path, **compatibility):
    path = Path(path)
    if path.stat().st_size > 16384:
        raise ValueError('oversized manifest')
    return validate_manifest(json.loads(path.read_text()), **compatibility)


# What a Mac or a Windows PC writes to every drive the moment it opens one. Nothing starts from
# them, and no image has them, so no signed hash depends on this.
FOREIGN = {'.fseventsd', '.spotlight-v100', '.trashes', '.temporaryitems', '.ds_store',
           'system volume information', '$recycle.bin'}


def tree_hash(directory):
    """Hash path, length and bytes; exclude the manifest to avoid recursion."""
    directory = Path(directory)
    digest = hashlib.sha256()
    for path in sorted(directory.rglob('*')):
        relative = path.relative_to(directory)
        name = relative.as_posix()
        if (name == 'wc-manifest.json' or relative.parts[0].lower() in FOREIGN or
                path.name.startswith('._') or path.name == '.DS_Store'):
            continue
        if path.is_symlink():
            raise ValueError(f'boot tree contains symlink: {name}')
        if path.is_dir():
            continue
        if not path.is_file():
            raise ValueError(f'boot tree contains special file: {name}')
        digest.update(name.encode() + b'\0' + str(path.stat().st_size).encode() + b'\0')
        digest.update(bytes.fromhex(sha256(path)))
    return digest.hexdigest()


def boot_disk(board):
    """(root device pattern, logical sector size) of a board's boot disk."""
    return BOOT_DISK.get(board, DEFAULT_BOOT_DISK)


def validate_partition_table(table, disk, *, allow_pending_data_growth=False, sector=None):
    """Require equal supported slots and exact derived offsets before writes.

    sector is the boot disk's logical sector size (contract.boot_disk); the
    table must be in exactly those units.
    """
    from layout import partition_node, partitions, validate_sector, SECTOR
    SECTOR = validate_sector(SECTOR if sector is None else sector)
    table = table.get('partitiontable', {})
    if table.get('label') != 'dos' or table.get('sectorsize') != SECTOR:
        raise ValueError('reinstallation required: unsupported partition table')
    if table.get('id', '').lower() != '0x' + DISK_ID:
        raise ValueError('reinstallation required: unexpected disk identifier')
    actual = table.get('partitions', [])
    if len(actual) != 7 or type(actual[4].get('size')) is not int:
        raise ValueError('reinstallation required: incomplete A/B partition layout')
    expected = partitions(actual[4]['size'] * SECTOR)
    if len(actual) != len(expected):
        raise ValueError('reinstallation required: incomplete A/B partition layout')
    for found, wanted in zip(actual, expected):
        if found.get('node') != partition_node(disk, wanted.number):
            raise ValueError('partition device does not match the running disk')
        if found.get('start') != wanted.start // SECTOR:
            raise ValueError('partition offset differs from unified-ab-v2')
        if wanted.number in (4, 7):
            valid_size = found.get('size', 0) >= wanted.size // SECTOR
        else:
            valid_size = found.get('size') == wanted.size // SECTOR
        if not valid_size or int(found.get('type', '0'), 16) != int(wanted.type, 16):
            raise ValueError('partition size/type differs from unified-ab-v2')
    # The grow-data service must extend the container with the last partition.
    ext, data = actual[3], actual[-1]
    ext_end, data_end = ext['start'] + ext['size'], data['start'] + data['size']
    if ext_end != data_end and not (allow_pending_data_growth and ext_end > data_end):
        raise ValueError('data partition and extended container disagree')
    return True
