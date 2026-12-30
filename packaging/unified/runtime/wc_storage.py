"""Storage health for the console: drive identity, wear and write rates.

Cheap by design. The 15 s health sampler calls sample(), which reads sysfs
at most once a minute and runs mmc or smartctl at most once an hour; results
live under /run. Nothing is written to /data except the lifetime write
counters and the measured write speed carried in the existing last-alive
breadcrumb. Values a drive does not report are None, never estimated.

Write speed is never tested: a test wears the card, and on a NanoPi Zero2 a
short read shows the card slot's 23 MB/s, not the card. The sensor writes
gigabytes anyway during an update or a long capture, and the kernel counts
how long the card was busy with it.
"""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import time

import wc_parts

SYS = Path('/sys')
PROC = Path('/proc')
RUNTIME = Path('/run/wc-storage')
MOUNTS = ('/', '/data', '/boot/firmware', '/boot')
SYSFS_SECONDS = 60
TOOL_SECONDS = 3600
RING_SECONDS = 25 * 3600
MIN_RATE_WINDOW = 600
# The steady daily rate ignores the first 20 min after boot: the journal
# flush and rotation, tmpfiles-clean and the like write tens of MB once per
# boot, and extrapolated to a day they read as wear that is not happening.
# The since-last-boot figure still includes them.
BOOT_SETTLE_SECONDS = 1200
# eMMC 5.0 DEVICE_LIFE_TIME_EST: 0x01-0x0A = 0-10% ... 90-100% used, 0x0B = exceeded.
LIFE = {i: f'{(i - 1) * 10}–{i * 10}% used' for i in range(1, 11)} | {11: 'Exceeded estimated life'}
# A minute counts when it wrote this much, in large pieces (many small ones are slow on any card), and
# mostly wrote. A verdict needs SPEED_MB in all.
SPEED_MINUTE_MB, SPEED_PIECE_MB, SPEED_MB, SPEED_WINDOWS = 32, 1 / 16, 200, 20
# What every card marked 10, U1 or V10 promises, and about what a full capture of a busy channel needs.
SLOW_MB_S = 10
PRE_EOL = {1: 'Normal', 2: 'Warning: 80% of reserved blocks used', 3: 'Urgent: 90% of reserved blocks used'}


def _read(path):
    try:
        return Path(path).read_text().strip()
    except OSError:
        return None


def _live_write(path, value):
    """Runtime state only: tmpfs, no fsync."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_name('.' + path.name + '.new')
    temporary.write_text(json.dumps(value))
    os.replace(temporary, path)  # RUNTIME is patched in tests, so not wc_runtime


def _load():
    try:
        return json.loads((RUNTIME / 'state.json').read_text())
    except (OSError, ValueError):
        return {}


def mounts():
    """Block-backed mounts of interest: mount point, device, fs, ro state."""
    found = {}
    for line in (_read(PROC / 'self/mountinfo') or '').splitlines():
        left, _, right = line.partition(' - ')
        fields, tail = left.split(), right.split()
        if len(fields) < 6 or len(tail) < 3 or fields[4] not in MOUNTS or fields[4] in found:
            continue
        device = SYS / 'dev/block' / fields[2]
        if not device.exists():
            continue
        mount_ro = 'ro' in fields[5].split(',')
        super_ro = 'ro' in tail[2].split(',')
        found[fields[4]] = {'mount': fields[4], 'devnum': fields[2], 'fstype': tail[0],
                            'partition': device.resolve().name, 'read_only': super_ro,
                            # errors=remount-ro flips the superblock to read-only
                            # while the mount itself was made read-write.
                            'remounted_read_only': super_ro and not mount_ro}
    return list(found.values())


def _disk(partition):
    node = (SYS / 'class/block' / partition).resolve()
    return node.parent.name if (node / 'partition').exists() else node.name


def _identity(disk):
    base = SYS / 'block' / disk
    device = base / 'device'
    path = str(base.resolve())
    if disk.startswith('mmcblk'):
        kind = {'MMC': 'eMMC', 'SD': 'SD card'}.get(_read(device / 'type'), 'MMC')
        model = _read(device / 'name')
    elif disk.startswith('nvme'):
        kind, model = 'NVMe', _read(device / 'model')
    else:
        kind = 'USB' if '/usb' in path else 'SATA/SCSI'
        model = _read(device / 'model')
    size = _read(base / 'size')
    return {'name': disk, 'kind': kind, 'vendor': _read(device / 'vendor'), 'model': model,
            'size_bytes': int(size) * 512 if size and size.isdigit() else None}


def sd_label(disk):
    """The speed classes an SD card says it has (its SD Status register), as printed on it, and the MB/s they promise."""
    text = _read(SYS / 'block' / disk / 'device/ssr') or ''
    if not re.fullmatch(r'[0-9a-fA-F]{128}', text):
        return None
    status = bytes.fromhex(text)
    speed = {1: 2, 2: 4, 3: 6, 4: 10}.get(status[8], 0)
    uhs, video, application = status[14] >> 4, status[15], status[21] & 15
    marks = [f'Class {speed}'] * bool(speed) + [f'U{uhs}'] * (uhs in (1, 3)) + [f'V{video}'] * bool(video) + [f'A{application}'] * (application in (1, 2))
    return {'marks': marks, 'promised_mb_s': max(speed, {1: 10, 3: 30}.get(uhs, 0), video)} if marks else None


def _written(disk, state):
    """Minutes of heavy writing: [[MB, seconds the drive was busy], ...], newest last."""
    before, minutes = (state.get('writes') or {}).get(disk) or (None, [])
    fields = (_read(SYS / 'block' / disk / 'stat') or '').split()
    if len(fields) < 10:
        return [None, minutes]
    current = [int(fields[i]) for i in (2, 6, 9, 4)]
    if before and current[1] >= before[1]:
        read, written, busy, pieces = ((now_ - then) / unit for now_, then, unit in zip(current, before, (2048, 2048, 1000, 1)))
        if written >= SPEED_MINUTE_MB and written >= pieces * SPEED_PIECE_MB and read <= written / 4 and busy >= 1:
            minutes = [*minutes, [round(written, 1), round(busy, 2)]][-SPEED_WINDOWS:]
    return [current, minutes]


def write_speeds():
    """{disk: [MB, busy seconds]} measured in this start, for the breadcrumb."""
    return {disk: [round(sum(column), 1) for column in zip(*minutes)]
            for disk, (_, minutes) in (_load().get('writes') or {}).items() if minutes}


def _write_speed(disk, minutes, previous):
    """Of this start, and of the one before it while this one has written too little."""
    megabytes, busy = [sum(column) for column in zip(*minutes)] if minutes else (0, 0)
    if megabytes < SPEED_MB:
        earlier = ((previous or {}).get('write_speed') or {}).get(disk) or (0, 0)
        megabytes, busy = megabytes + earlier[0], busy + earlier[1]
    if megabytes < SPEED_MB or not busy:
        return None
    return {'mb_per_second': round(megabytes / busy, 1), 'measured_mb': round(megabytes), 'slow': megabytes / busy < SLOW_MB_S}


def _emmc_sysfs(disk):
    life = _read(SYS / 'block' / disk / 'device/life_time')
    eol = _read(SYS / 'block' / disk / 'device/pre_eol_info')
    if not life and not eol:
        return None
    values = [int(v, 16) for v in (life or '').split()] + [None, None]
    return {'life_time_a': values[0], 'life_time_b': values[1],
            'pre_eol': int(eol, 16) if eol else None, 'source': 'sysfs'}


def _emmc_tool(disk):
    mmc = shutil.which('mmc')
    if not mmc:
        return None
    try:
        out = subprocess.run([mmc, 'extcsd', 'read', '/dev/' + disk], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    def field(name):
        match = re.search(re.escape(name) + r'\]?:\s*(0x[0-9a-fA-F]+)', out)
        return int(match.group(1), 16) if match else None
    value = {'life_time_a': field('EXT_CSD_DEVICE_LIFE_TIME_EST_TYP_A'),
             'life_time_b': field('EXT_CSD_DEVICE_LIFE_TIME_EST_TYP_B'),
             'pre_eol': field('EXT_CSD_PRE_EOL_INFO'), 'source': 'mmc extcsd'}
    return value if any(v is not None for k, v in value.items() if k != 'source') else None


def _smart(disk, kind):
    # Not sent to USB bridges: SAT passthrough to an unknown thumb-drive
    # controller can hang or reset it, and they rarely answer anyway.
    smartctl = shutil.which('smartctl')
    if not smartctl or kind not in ('NVMe', 'SATA/SCSI'):
        return None
    try:
        out = subprocess.run([smartctl, '-j', '-H', '-A', '/dev/' + disk], capture_output=True, text=True, timeout=15).stdout
        data = json.loads(out)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    value = {'passed': (data.get('smart_status') or {}).get('passed')}
    nvme = data.get('nvme_smart_health_information_log') or {}
    if 'percentage_used' in nvme:
        value['percentage_used'] = nvme['percentage_used']
    for row in (data.get('ata_smart_attributes') or {}).get('table', []):
        if row.get('id') in (177, 202, 231, 233):
            value.setdefault('wear_attributes', []).append(
                {'id': row['id'], 'name': row.get('name'), 'normalized': row.get('value')})
    return value if len(value) > 1 or value['passed'] is not None else None


def counters():
    """ext4 lifetime write counters (KiB) per mounted partition."""
    value = {}
    for mount in mounts():
        written = _read(SYS / 'fs/ext4' / mount['partition'] / 'lifetime_write_kbytes')
        if written and written.isdigit():
            value[mount['partition']] = int(written)
    return value


def sample(now=None, wall=None):
    """Refresh the /run state: sysfs at most once a minute, tools hourly."""
    now = time.monotonic() if now is None else now
    state = _load()
    if now - state.get('read_at', -1e12) < SYSFS_SECONDS:
        return False
    found = mounts()
    disks = state.get('disks') or {}
    for mount in found:
        disk = _disk(mount['partition'])
        if disk not in disks:
            disks[disk] = _identity(disk) | {'emmc': None, 'smart': None, 'tools_at': None}
        mount['errors_count'] = (lambda v: int(v) if v and v.isdigit() else None)(
            _read(SYS / 'fs/ext4' / mount['partition'] / 'errors_count'))
        mount['disk'] = disk
    for disk, info in disks.items():
        if info['kind'] == 'eMMC':
            info['emmc'] = _emmc_sysfs(disk) or info['emmc']
        if info['tools_at'] is None or now - info['tools_at'] >= TOOL_SECONDS:
            if info['kind'] == 'eMMC' and not (info['emmc'] or {}).get('source') == 'sysfs':
                info['emmc'] = _emmc_tool(disk)
            info['smart'] = _smart(disk, info['kind'])
            info['tools_at'] = now
    writes = {'writes': {disk: _written(disk, state) for disk in disks}} if wc_parts.WRITE_SPEED else {}
    ring = [entry for entry in state.get('ring', []) if now - entry[0] <= RING_SECONDS]
    ring.append([now, time.time() if wall is None else wall, counters()])
    _live_write(RUNTIME / 'state.json', {'read_at': now, 'mounts': found, 'disks': disks, 'ring': ring, **writes})
    return True


def _daily(ring, partition):
    points = [(entry[0], entry[2][partition]) for entry in ring if partition in entry[2] and entry[0] >= BOOT_SETTLE_SECONDS]
    if len(points) < 2 or points[-1][0] - points[0][0] < MIN_RATE_WINDOW:
        return None, None
    span = points[-1][0] - points[0][0]
    return round((points[-1][1] - points[0][1]) * 1024 * 86400 / span), round(span)


def _since_last_boot(previous, current, partition, wall):
    """Across a reboot only when both records had a trusted clock."""
    if not previous or not (previous.get('clock') or {}).get('certificate_ready') or not current.get('trusted'):
        return None
    before = (previous.get('storage_kbytes') or {}).get(partition)
    span = wall - (previous.get('time') or 0)
    if before is None or span < MIN_RATE_WINDOW or partition not in current['kbytes']:
        return None
    return round((current['kbytes'][partition] - before) * 1024 * 86400 / span)


def report(previous=None, clock_trusted=False, now=None):
    state = _load()
    if not state:
        return None
    now = time.monotonic() if now is None else now
    ring = state.get('ring', [])
    latest = ring[-1] if ring else [now, time.time(), {}]
    drives = {}
    for disk, info in (state.get('disks') or {}).items():
        drives[disk] = {k: info.get(k) for k in ('name', 'kind', 'vendor', 'model', 'size_bytes')}
        emmc = info.get('emmc')
        drives[disk]['emmc'] = None if not emmc else {
            'life_time_a': emmc.get('life_time_a'), 'life_time_a_text': LIFE.get(emmc.get('life_time_a')),
            'life_time_b': emmc.get('life_time_b'), 'life_time_b_text': LIFE.get(emmc.get('life_time_b')),
            'pre_eol': emmc.get('pre_eol'), 'pre_eol_text': PRE_EOL.get(emmc.get('pre_eol')), 'source': emmc.get('source')}
        drives[disk]['smart'] = info.get('smart')
        if wc_parts.WRITE_SPEED:
            drives[disk]['label'] = sd_label(disk) if info.get('kind') == 'SD card' else None
            drives[disk]['write_speed'] = _write_speed(disk, ((state.get('writes') or {}).get(disk) or (None, []))[1], previous)
        drives[disk]['smart_checked'] = info.get('kind') in ('NVMe', 'SATA/SCSI') and shutil.which('smartctl') is not None
        drives[disk]['partitions'] = []
    for mount in state.get('mounts', []):
        partition = mount['partition']
        daily, window = _daily(ring, partition)
        written = latest[2].get(partition)
        drives.setdefault(mount['disk'], {'partitions': []})['partitions'].append({
            'partition': partition, 'mount': mount['mount'], 'fstype': mount['fstype'],
            'lifetime_written_bytes': written * 1024 if written is not None else None,
            'daily_written_bytes': daily, 'daily_window_seconds': window,
            'daily_since_last_boot_bytes': _since_last_boot(previous, {'kbytes': latest[2], 'trusted': clock_trusted}, partition, latest[1]),
            'errors_count': mount.get('errors_count'), 'read_only': mount['read_only'],
            'remounted_read_only': mount['remounted_read_only']})
    return {'schema': 1, 'sampled_seconds_ago': round(now - state.get('read_at', now)), 'drives': list(drives.values())}
