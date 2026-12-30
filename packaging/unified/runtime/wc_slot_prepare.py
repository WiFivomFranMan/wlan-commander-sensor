#!/usr/bin/python3
"""Prepare root slot B after a fresh-image/v4 first boot, then grow root A.

A 2.1.42 first boot formats DATA and publishes the sized map, but copies no
root: that took two thirds of a 19-minute NanoPi first boot. The factory root
B is still on the card at its old offset, now inside the A and B partitions
(beyond the end of A's filesystem, and in the head of the new B). This worker
copies its used blocks into the new B partition, checks them against B's
signed filesystem digest, grows and names B, and only then lets root A grow
online over the old copy.

The old and new B overlap: the new B starts (root_bytes - 4.5 GiB) after the
old one. Copying in DESCENDING block order is always safe for that shift,
because a write can only land on source blocks that were already read. After
a power cut the copy resumes from a durable cursor, never from the top: the
blocks above it may already be overwritten. Checkpoints are 64 MiB apart and
the shift is at least 1 GiB, so the blocks re-copied after the cursor are
never ones a later write has reached. The used-block list is taken once from
the pristine source and kept on /data, because the copy overwrites the
source's later block bitmaps.

Nothing is written unless all of this holds: the initramfs reported a v4
transaction, the map is the sized unified map, the board booted slot A, A's
filesystem is still the factory 4.5 GiB, and the source superblock is the
never-mounted factory B. If A has already grown, the source is gone: B stays
unprepared ('failed') and the next update writes it, exactly as it writes
any inactive slot. A wc-update stage marks this 'superseded'.
"""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import struct
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, '/usr/local/lib/wc-unified')
import layout  # noqa: E402

TRANSACTION = Path('/run/wc-fresh/transaction.json')
# Why the last run stopped before it could record a phase (for example an
# unverified board). Per boot, so the next boot tries again; read by wc-first-boot.
BLOCKED = Path('/run/wc-fresh/slot-prepare-blocked')
STATE_DIR = Path('/data/wlan-commander/slot-prepare')
LOCK = Path('/run/lock/wc-ab.lock')
CHUNK = 4 * 1024**2
CHECKPOINT = 64 * 1024**2
PENDING = ('copying', 'copied', 'verified')
FINAL = ('done', 'superseded', 'failed')
DIGEST = re.compile('[0-9a-f]{64}')


def _atomic(path, value):
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix='.' + path.name, dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as stream:
            stream.write(value)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def transaction(path=TRANSACTION):
    """The initramfs's v4 record, or None when this unit was not sized by v4."""
    try:
        value = json.loads(Path(path).read_text())
    except FileNotFoundError:
        return None
    source = value.get('slot_b_source')
    factory = layout.partitions()[5]
    if (value.get('protocol') != 'fresh-image/v4' or not isinstance(value.get('slot_b_sha256'), str)
            or not DIGEST.fullmatch(value['slot_b_sha256']) or source != [factory.start, factory.size]):
        raise ValueError('first-boot transaction record is not a fresh-image/v4 record')
    layout.validate_root_size(value.get('root_bytes'))
    return value


def state(directory=STATE_DIR):
    try:
        return json.loads((Path(directory) / 'state.json').read_text())
    except FileNotFoundError:
        return None


def save(value, directory=STATE_DIR):
    value = dict(value, updated=int(time.time()))
    _atomic(Path(directory) / 'state.json', json.dumps(value, sort_keys=True) + '\n')
    if value.get('phase') == 'done':
        # wc-prepare-slot.service skips on this, so later boots start no Python.
        _atomic(Path(directory) / 'done', '')
    return value


def pending(record_path=TRANSACTION, directory=STATE_DIR):
    """True while root A must not grow: B still depends on the old copy."""
    try:
        if transaction(record_path) is None:
            return False
    except (ValueError, OSError):
        return True
    try:
        current = state(directory)
    except (ValueError, OSError):
        return True
    return current is None or current.get('phase') in PENDING


def supersede(record_path=TRANSACTION, directory=STATE_DIR):
    """An update is about to write B itself; the factory copy is not needed."""
    if pending(record_path, directory):
        save(dict(phase='superseded', reason='an update wrote the inactive slot'), directory)


def superblock(fd, offset):
    sb = os.pread(fd, 1024, offset + 1024)
    if len(sb) != 1024 or struct.unpack_from('<H', sb, 0x38)[0] != 0xEF53:
        raise ValueError('no ext4 filesystem at the expected offset')
    u32 = lambda at: struct.unpack_from('<I', sb, at)[0]
    blocks = u32(4) | ((u32(0x150) if u32(0x60) & 0x80 else 0) << 32)
    return dict(bytes=blocks * (1024 << u32(24)), block=1024 << u32(24),
                label=sb[0x78:0x88].rstrip(b'\0').decode(errors='replace'),
                never_mounted=(u32(0x2C) == 0 and struct.unpack_from('<H', sb, 0x34)[0] == 0
                               and sb[0x88:0xC8] == bytes(64)))


def used_extents(dumpe2fs_text, block):
    """[(offset, bytes)] in ascending order: every block not listed free."""
    extents = []
    group = None
    for line in dumpe2fs_text.splitlines():
        match = re.match(r'Group \d+: \(Blocks (\d+)-(\d+)\)', line)
        if match:
            group = (int(match[1]), int(match[2]) + 1)
            continue
        stripped = line.strip()
        if group and stripped.startswith('Free blocks:'):
            cursor = group[0]
            listed = stripped[len('Free blocks:'):].strip()
            for item in [part.strip() for part in listed.split(',') if part.strip()]:
                low, _, high = item.partition('-')
                low, high = int(low), int(high or low) + 1
                if not group[0] <= low < high <= group[1] or low < cursor:
                    raise ValueError('unexpected free-block listing')
                if low > cursor:
                    extents.append((cursor, low - cursor))
                cursor = high
            if cursor < group[1]:
                extents.append((cursor, group[1] - cursor))
            group = None
    merged = []
    for start, count in extents:
        if merged and merged[-1][0] + merged[-1][1] == start:
            merged[-1] = (merged[-1][0], merged[-1][1] + count)
        else:
            merged.append((start, count))
    return [(start * block, count * block) for start, count in merged]


def copy_descending(source_fd, source_offset, target_fd, extents, cursor, checkpoint, chunk=CHUNK):
    """Copy every extent byte below cursor, highest first; checkpoint(cursor) is durable."""
    last = cursor
    for start, count in sorted(extents, reverse=True):
        high = min(start + count, cursor)
        while high > start:
            low = max(start, high - chunk)
            if last - low >= CHECKPOINT:
                os.fsync(target_fd)
                checkpoint(high)
                last = high
            data = os.pread(source_fd, high - low, source_offset + low)
            if len(data) != high - low:
                raise OSError('short read from the factory copy')
            view = memoryview(data)
            where = low
            while view:
                written = os.pwrite(target_fd, view, where)
                if not written:
                    raise OSError('short write to the new slot')
                where += written
                view = view[written:]
            high = low
    os.fsync(target_fd)
    checkpoint(0)


def filesystem_sha256(device, expected_bytes, run=subprocess.Popen):
    """sha256 of e2image's raw stream: used blocks verbatim, free ones as zeros.

    The same digest fresh-payload/v3 signs for each root, so the copy is
    checked against the release signature, not against itself."""
    digest = hashlib.sha256()
    total = 0
    with tempfile.TemporaryFile() as errors:
        process = run(['e2image', '-ra', str(device), '-'], stdout=subprocess.PIPE, stderr=errors)
        try:
            for block in iter(lambda: process.stdout.read(4 * 1024**2), b''):
                digest.update(block)
                total += len(block)
            code = process.wait(timeout=3600)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
            process.stdout.close()
        if code:
            errors.seek(0)
            raise ValueError('filesystem digest failed: ' + errors.read()[-300:].decode(errors='replace'))
    if total != expected_bytes:
        raise ValueError('filesystem digest length mismatch')
    return digest.hexdigest()


def drop_cache(fd):
    os.fsync(fd)
    os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)


def prepare(record, device, *, directory=STATE_DIR, ab=None, run=subprocess.run, log=print):
    """Run or resume the preparation. device: wc_ab.device_state() of the running unit."""
    if ab is None:
        import wc_ab as ab
    disk = device['disk']
    node = lambda number: layout.partition_node(disk, number)
    current = state(directory)
    if current and current.get('phase') in FINAL:
        if current['phase'] in ('superseded', 'failed'):
            grow_active(device, ab, run, log)
            if current['phase'] == 'superseded':
                current = save(dict(current, phase='done', b_prepared_by='update'), directory)
        return current
    if current and current.get('phase') == 'prepared':
        # B is verified, grown and named; only A's online growth remains.
        grow_active(device, ab, run, log)
        return save(dict(current, phase='done', finished=int(time.time())), directory)
    if device['active_set'] != 'A':
        return save(dict(phase='failed', reason='the unit is not running slot A'), directory)
    source_offset, source_bytes = record['slot_b_source']
    partitions = {p['number']: p for p in layout_partitions(record['root_bytes'])}
    target_start = partitions[6]['start']
    shift = target_start - source_offset
    if not (CHECKPOINT * 2 <= shift and partitions[5]['start'] < source_offset
            and source_offset + source_bytes <= partitions[6]['start'] + partitions[6]['size']):
        raise ValueError('factory copy and new slot geometry do not match a v4 transaction')
    with open(disk, 'rb', buffering=0) as source:
        active = superblock(source.fileno(), partitions[5]['start'])
        if active['bytes'] != layout.ROOT_BYTES:
            # A grew before B was copied; its new groups overwrote the source.
            return save(dict(phase='failed', reason='root A grew before slot B was prepared; the next update writes B'),
                        directory)
        extents_file = Path(directory) / 'extents.json'
        if current is None:
            factory = superblock(source.fileno(), source_offset)
            if factory['bytes'] != source_bytes or factory['label'] != 'WCROOT' or not factory['never_mounted']:
                return save(dict(phase='failed', reason='the factory copy of slot B is not pristine'), directory)
            loop = run(['losetup', '--find', '--show', '--read-only', '--offset', str(source_offset),
                        '--sizelimit', str(source_bytes), disk], capture_output=True, text=True, check=True).stdout.strip()
            try:
                listing = run(['dumpe2fs', loop], capture_output=True, text=True, check=True).stdout
            finally:
                run(['losetup', '-d', loop], check=True)
            extents = used_extents(listing, factory['block'])
            text = json.dumps(extents) + '\n'
            _atomic(extents_file, text)
            current = save(dict(phase='copying', cursor=source_bytes, extents_sha256=hashlib.sha256(text.encode()).hexdigest(),
                                used_bytes=sum(count for _, count in extents), started=int(time.time())), directory)
            log(f'wc-prepare-slot: copying {current["used_bytes"]} bytes of the factory slot B')
        text = extents_file.read_text()
        if hashlib.sha256(text.encode()).hexdigest() != current['extents_sha256']:
            raise ValueError('slot preparation extent list changed')
        extents = [tuple(item) for item in json.loads(text)]
        if current['phase'] == 'copying':
            drop_cache(source.fileno())
            target = os.open(node(6), os.O_RDWR | os.O_EXCL | os.O_CLOEXEC)
            try:
                drop_cache(target)
                def checkpoint(cursor):
                    nonlocal current
                    current = save(dict(current, cursor=cursor), directory)
                copy_descending(source.fileno(), source_offset, target, extents, current['cursor'], checkpoint)
                drop_cache(target)
            finally:
                os.close(target)
            current = save(dict(current, phase='copied', cursor=0), directory)
    if current['phase'] == 'copied':
        run(['blockdev', '--flushbufs', node(6)], check=True)
        if filesystem_sha256(node(6), source_bytes) != record['slot_b_sha256']:
            return save(dict(current, phase='failed', reason='the copied slot B does not match its signed digest'),
                        directory)
        # Growing changes the filesystem the digest is of. A power cut during it resumes here: checking
        # again could only fail, and the preparation then stopped at every later start.
        current = save(dict(current, phase='verified'), directory)
    ab.grow_root(node(6))
    ab.name_root(node(6), 'B')
    current = save(dict(current, phase='prepared'), directory)
    log('wc-prepare-slot: slot B verified against its signed digest, grown and named')
    grow_active(device, ab, run, log)
    return save(dict(current, phase='done', finished=int(time.time())), directory)


def layout_partitions(root_bytes):
    from dataclasses import asdict
    return [asdict(p) for p in layout.partitions(root_bytes)]


def grow_active(device, ab, run, log):
    """Online growth of the mounted root to its partition: ext4's own journaled resize."""
    if device['active_set'] != 'A':
        return
    root = layout.partition_node(device['disk'], 5)
    with open(root, 'rb', buffering=0) as stream:
        size = superblock(stream.fileno(), 0)['bytes']
    if size < int(ab.output('blockdev', '--getsize64', root)):
        run(['resize2fs', root], check=True, capture_output=True, text=True)
        log('wc-prepare-slot: root A grown online to its partition')


def main():
    if os.geteuid() != 0:
        sys.exit('wc-prepare-slot requires root')
    record = transaction()
    if record is None:
        return
    BLOCKED.unlink(missing_ok=True)
    import wc_ab
    with open(LOCK, 'a') as lock:
        # Boot-time holders (wc-grow-data) are brief; an update stage waits for us.
        deadline = time.monotonic() + 600
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() > deadline:
                    sys.exit('wc-prepare-slot: the A/B lock stayed busy')
                time.sleep(5)
        result = prepare(record, wc_ab.device_state(), ab=wc_ab)
        print('wc-prepare-slot: ' + result['phase'] + (': ' + result['reason'] if 'reason' in result else ''))


if __name__ == '__main__':
    try:
        main()
    except (ValueError, OSError, subprocess.CalledProcessError) as error:
        print(f'wc-prepare-slot: {error}', file=sys.stderr)
        try:
            BLOCKED.write_text(str(error)[:300] + '\n')
        except OSError:
            pass
        sys.exit(1)
