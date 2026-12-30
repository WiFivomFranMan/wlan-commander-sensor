#!/usr/bin/env python3
"""Exact unified-ab-v2 disk geometry. No device writes occur in this module."""
import argparse
import json
from dataclasses import asdict, dataclass
from pathlib import Path

MIB = 1024 * 1024
SECTOR = 512
# Factory images and OTA artifacts are always 512-byte; a board whose boot disk
# has 4 KiB logical sectors (UFS on the Cubie A7Z) gets the same byte geometry
# in 4 KiB units. Every boundary is MiB-aligned, so both are exact.
SECTORS = (512, 4096)
RESERVED = 32 * MIB
ROOT_BYTES = 4608 * MIB
ROOT_CAP = 8192 * MIB
ROOT_QUANTUM = 256 * MIB
BOOT_BYTES = 512 * MIB
MIN_ROOT_FREE = 512 * MIB
ENV_BYTES = 128 * 1024
ENV_OFFSETS = (16 * MIB, 17 * MIB)


@dataclass(frozen=True)
class Partition:
    number: int
    start: int
    size: int
    type: str
    label: str

    @property
    def end(self):
        return self.start + self.size


def validate_root_size(size):
    if type(size) is not int or not ROOT_BYTES <= size <= ROOT_CAP or size % ROOT_QUANTUM:
        raise ValueError('root slots must be equal, 4608–8192 MiB in 256 MiB increments')
    return size


def partitions(root_bytes=ROOT_BYTES):
    validate_root_size(root_bytes)
    config = Partition(1, RESERVED, 16 * MIB, '0e', 'CONFIGFS')
    a = Partition(2, config.end, BOOT_BYTES, '0c', 'BOOT1FS')
    b = Partition(3, a.end, BOOT_BYTES, '0c', 'BOOT2FS')
    ra = Partition(5, b.end + MIB, root_bytes, '83', 'ROOT1FS')
    rb = Partition(6, ra.end + MIB, root_bytes, '83', 'ROOT2FS')
    data = Partition(7, rb.end + MIB, 4096 * MIB, '83', 'WCDATA')
    ext = Partition(4, b.end, data.end - b.end, '0f', 'extended')
    return [config, a, b, ext, ra, rb, data]


def partition_node(disk, number):
    """The kernel's name: /dev/mmcblk0 -> /dev/mmcblk0p5, /dev/sda -> /dev/sda5."""
    return f'{disk}{"p" if disk[-1:].isdigit() else ""}{number}'


def validate_sector(sector):
    if sector not in SECTORS:
        raise ValueError(f'unsupported {sector}-byte logical sector')
    return sector


def validate_media(size, sector=SECTOR):
    required = partitions()[-1].end
    if size < required:
        raise ValueError(f'media has {size} bytes; factory image requires {required}')
    if size % validate_sector(sector):
        raise ValueError(f'media size must be an exact number of {sector}-byte sectors')
    return required


def validate_root(used_bytes):
    if used_bytes < 0 or used_bytes > ROOT_BYTES - MIN_ROOT_FREE:
        raise ValueError('root contents exceed fixed 4608 MiB slot with 512 MiB headroom')


def validate_raw(blobs):
    """Validate actual loader lengths against reserved raw ranges before writing.

    blobs maps idbloader, uboot and optional trust to byte lengths. Environment
    offsets must also be compiled into the pinned U-Boot and fw_env.config.
    """
    if not {'idbloader', 'uboot'} <= blobs.keys() or blobs.keys() - {'idbloader', 'uboot', 'trust'}:
        raise ValueError('require idbloader and uboot; only trust is optional')
    offsets = {'idbloader': 64 * SECTOR, 'uboot': 16384 * SECTOR, 'trust': 24576 * SECTOR}
    regions = [('MBR', 0, SECTOR)]
    for name, size in blobs.items():
        if not isinstance(size, int) or size <= 0:
            raise ValueError(f'{name}: empty or invalid loader size')
        regions.append((name, offsets[name], offsets[name] + size))
    for i, offset in enumerate(ENV_OFFSETS):
        regions.append((f'environment-{i}', offset, offset + ENV_BYTES))
    regions.sort(key=lambda item: item[1])
    for name, start, end in regions:
        if start < 0 or end > RESERVED:
            raise ValueError(f'{name} crosses reserved boot area')
    for previous, current in zip(regions, regions[1:]):
        if previous[2] > current[1]:
            raise ValueError(f'raw overlap: {previous[0]} and {current[0]}')
    return regions


def sfdisk(disk_id, root_bytes=ROOT_BYTES, sector=SECTOR):
    if len(disk_id) != 8 or any(c not in '0123456789abcdef' for c in disk_id) or int(disk_id, 16) == 0:
        raise ValueError('disk ID must be eight lowercase hex digits, nonzero')
    validate_sector(sector)
    lines = ['label: dos', f'label-id: 0x{disk_id}', 'unit: sectors', f'sector-size: {sector}', '']
    for p in partitions(root_bytes):
        lines.append(f'start={p.start // sector}, size={p.size // sector}, type={p.type}' +
                     (', bootable' if p.number == 2 else ''))
    return '\n'.join(lines) + '\n'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--sfdisk-id', help='emit sfdisk input for this disk ID')
    parser.add_argument('--media-bytes', type=int)
    parser.add_argument('--root-used-bytes', type=int)
    parser.add_argument('--idbloader', type=Path)
    parser.add_argument('--uboot', type=Path)
    parser.add_argument('--trust', type=Path)
    args = parser.parse_args()
    try:
        if args.media_bytes is not None:
            validate_media(args.media_bytes)
        if args.root_used_bytes is not None:
            validate_root(args.root_used_bytes)
        raw = None
        if args.idbloader or args.uboot or args.trust:
            raw = validate_raw({key: path.stat().st_size for key, path in
                               [('idbloader', args.idbloader), ('uboot', args.uboot), ('trust', args.trust)] if path})
        if args.sfdisk_id:
            print(sfdisk(args.sfdisk_id), end='')
        else:
            print(json.dumps({'layout': 'unified-ab-v2', 'image_bytes': partitions()[-1].end,
                              'partitions': [asdict(p) for p in partitions()], 'raw_regions': raw}, indent=2))
    except (ValueError, OSError) as error:
        parser.error(str(error))


if __name__ == '__main__':
    main()
