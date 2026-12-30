"""Finite portal capture on an idle radio, restoring interface state on exit."""
from contextlib import contextmanager
import filecmp
import json
import mmap
import os
import pwd
from pathlib import Path
import re
import shutil
import stat
import struct
import subprocess
import sys
import tempfile

SPOOL = Path('/data/capture-spool')
MAX_CAPTURE_FILE_BYTES = 64_000_000 + 1_048_576

def collect_capture(source, destination):
    """Copy bounded regular capture files; the packet parser owns the source."""
    for path in sorted(source.iterdir()):
        if not re.fullmatch(r'capture\.pcap[0-3]?', path.name):
            continue
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError:
            continue
        with os.fdopen(fd, 'rb') as incoming:
            metadata = os.fstat(incoming.fileno())
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1 or metadata.st_size > MAX_CAPTURE_FILE_BYTES:
                continue
            # Exclusive creation also protects a previous result from replacement.
            output = os.open(destination / path.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(output, 'wb') as outgoing:
                remaining = MAX_CAPTURE_FILE_BYTES
                while remaining:
                    block = incoming.read(min(1024 * 1024, remaining))
                    if not block:
                        break
                    outgoing.write(block)
                    remaining -= len(block)

@contextmanager
def capture_output(destination):
    """Let tcpdump drop privileges without granting access to protected Results."""
    account = pwd.getpwnam('tcpdump')
    if account.pw_uid == 0 or account.pw_shell not in ('/usr/sbin/nologin', '/sbin/nologin', '/bin/false'):
        raise ValueError('Capture requires the unprivileged tcpdump service account')
    if SPOOL.is_symlink():
        raise ValueError('Invalid capture spool')
    SPOOL.mkdir(mode=0o711, exist_ok=True)
    metadata = SPOOL.stat()
    if not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid != 0 or metadata.st_mode & 0o022:
        raise ValueError('Capture spool must be protected and root owned')
    SPOOL.chmod(0o711)
    # Named after its run: a sensor whose plug was pulled still has older ones.
    scratch = Path(tempfile.mkdtemp(prefix=f'run-{Path(destination).name}-', dir=SPOOL))
    os.chown(scratch, account.pw_uid, account.pw_gid)
    try:
        yield scratch, account.pw_name
    finally:
        try:
            collect_capture(scratch, destination)
        finally:
            shutil.rmtree(scratch)


# ---------------------------------------------------------------- captures that a power loss cut off
# capture_output() removes its folder when a capture ends. Without power it cannot, and what was recorded stayed in
# the spool: up to 256 MB, out of the owner's sight. At the next start it becomes a normal capture in Results.
KEEP_FREE = 300 * 1024 * 1024       # what saving leaves on the card, as for an automated capture

def set_aside():
    """At the sensor's start, before the web page: nothing captures yet, so every folder here is a leftover.
    Only renamed, which takes no time. From then on no running capture can be taken for one."""
    if not SPOOL.is_dir() or SPOOL.is_symlink():
        return 0
    for folder in SPOOL.glob('run-*'):
        if folder.is_dir() and not folder.is_symlink():
            folder.rename(SPOOL / ('left-' + folder.name.removeprefix('run-')))
    return sum(1 for _ in SPOOL.glob('left-*'))


def readable(path):
    """(bytes up to the last whole packet, packets) of a capture. A write that was cut off ends in half a packet, or in zeros."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        size = os.fstat(fd).st_size
        if not stat.S_ISREG(os.fstat(fd).st_mode) or size < 24:
            return 0, 0
        with mmap.mmap(fd, 0, access=mmap.ACCESS_READ) as data:
            order = {b'\xd4\xc3\xb2\xa1': '<', b'\x4d\x3c\xb2\xa1': '<', b'\xa1\xb2\xc3\xd4': '>', b'\xa1\xb2\x3c\x4d': '>'}.get(data[:4])
            if not order:
                return 0, 0
            head, end, packets = struct.Struct(order + '4I'), 24, 0
            while end + 16 <= size:
                seconds, _, length, original = head.unpack_from(data, end)
                if not seconds or not length or length > 262144 or original < length or end + 16 + length > size:
                    break
                end, packets = end + 16 + length, packets + 1
            return (end, packets) if packets else (0, 0)


def _keep(file, folder):
    """Give a finished copy its name in the result. Never over a file that is there; the same one again is no second one."""
    for name in (file.name, 'rest-' + file.name, *(f'rest{n}-' + file.name for n in range(2, 10))):
        target = folder / name
        try:
            os.link(file, target)
            return target
        except FileExistsError:
            if not target.is_symlink() and target.is_file() and filecmp.cmp(file, target, shallow=False):
                return target
    raise ValueError('No free name for a saved capture')


def _sync(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def save_leftovers():
    """Save first, then clear. A folder goes only when everything readable in it is safely in Results."""
    import wc_results
    for stale in SPOOL.glob('saving-*'):        # a copy that the next power loss cut off; its source is still there
        shutil.rmtree(stale)
    for left in sorted(SPOOL.glob('left-*')):
        try:
            if left.is_dir() and not left.is_symlink():
                _save(left, wc_results)
        except Exception as error:      # kept as it is, and tried again at the next start
            print(f'A capture that was cut off stays in {left}: {error}', file=sys.stderr, flush=True)


def _save(left, results):
    found = {}
    for path in sorted(left.iterdir()):
        if path.is_symlink() or not path.is_file():
            continue
        whole, packets = readable(path)
        if packets:
            found[path.name] = (whole, packets, path.stat().st_size, path.stat().st_mtime)
    if not found:       # nothing was recorded, or nothing of it can be read
        shutil.rmtree(left)
        return
    match = re.match(r'left-([0-9a-f]{32})-', left.name)
    run = match[1] if match else None
    made = min(value[3] for value in found.values())
    if not run or not results.known(run):       # from a version whose folders did not name their run, or a lost index
        run = results.create('capture', {'interface': None, 'frequency': None}, 'stopped', run)['id']
        results.made_at(run, made)
        if left.name != f'left-{run}-':     # the next start must find this run again, not make a second one
            left = left.rename(left.with_name(f'left-{run}-'))
    size = sum(value[2] for value in found.values())
    if shutil.disk_usage(SPOOL).free < size + KEEP_FREE:
        results.finish(run, 'stopped', {'cut_off': True, 'waiting_bytes': size})
        return
    saving = Path(tempfile.mkdtemp(prefix='saving-', dir=SPOOL))
    try:
        collect_capture(left, saving)
        folder = results.TOOLS / 'capture/runs' / run
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        for name, (whole, _, _, _) in found.items():
            copy = saving / name
            if not copy.is_file():
                raise ValueError(f'{name} could not be copied')
            os.truncate(copy, whole)
            os.utime(copy, (found[name][3], found[name][3]))
            _sync(copy)
            _keep(copy, folder)
        _sync(folder)
    finally:
        shutil.rmtree(saving)
    results.link_directory(run, folder, 'capture')
    results.finish(run, 'stopped', {'cut_off': True, 'packets': sum(value[1] for value in found.values())})
    shutil.rmtree(left)

def run(*args, check=True):
    return subprocess.run(args, check=check, capture_output=True, text=True, timeout=10)

def preflight(interface, network=Path('/sys/class/net')):
    phy = network / interface / 'phy80211'
    if not phy.exists():
        raise ValueError('Capture requires a verified Wi-Fi interface')
    interfaces = [p.name for p in network.iterdir() if (p / 'phy80211').exists() and (p / 'phy80211').resolve() == phy.resolve()]
    state = []
    for name in interfaces:
        match = re.search(r'^\s*type (\S+)\s*$', run('iw', 'dev', name, 'info').stdout, re.M)
        if not match or match[1] not in ('managed', 'monitor'):
            raise ValueError('This radio is in use for something else, such as a test network. Stop that first, or choose another radio.')
        if match[1] == 'managed' and 'Not connected.' not in run('iw', 'dev', name, 'link').stdout:
            raise ValueError('Associated station is protected: this radio is connected to a Wi-Fi network. Disconnect it first, or choose another radio.')
        flags = json.loads(run('ip', '-j', 'link', 'show', name).stdout)[0].get('flags', [])
        state.append((name, match[1], 'UP' in flags))
    return phy.resolve().name, state

def tune(interface, frequency):
    try:
        run('iw', 'dev', interface, 'set', 'freq', str(frequency))
    except subprocess.CalledProcessError:
        raise ValueError('The radio refused this channel. Choose another one.') from None


@contextmanager
def monitor(interface, frequency):
    phy, state = preflight(interface)
    monitors = [name for name, kind, _ in state if kind == 'monitor']
    if monitors:
        chosen = interface if interface in monitors else monitors[0]
        if next(up for name, _, up in state if name == chosen):
            if frequency is not None:    # somebody put it on a channel; never move it under them
                raise ValueError('This radio is already set to a channel for another use. Capture on its current channel, or restart the sensor to free it.')
            yield chosen
            return
        # The image makes a monitor on every radio at start and leaves it down. Nobody listens on that
        # one, so it can be tuned; refusing it meant that no channel could ever be chosen.
        # A managed interface that is up beside it makes some Intel firmware restart.
        managed = [name for name, kind, up in state if kind == 'managed' and up]
        try:
            for name in managed:
                run('ip', 'link', 'set', name, 'down')
            run('ip', 'link', 'set', chosen, 'up')
            if frequency is not None:
                tune(chosen, frequency)
            yield chosen
        finally:
            run('ip', 'link', 'set', chosen, 'down', check=False)
            for name in managed:
                run('ip', 'link', 'set', name, 'up', check=False)
        return
    if frequency is None:
        raise ValueError('Choose a channel for this radio.')
    name = 'wccap' + phy[3:]
    created = False
    try:
        for managed, kind, up in state:
            if kind == 'managed' and up:
                run('ip', 'link', 'set', managed, 'down')
        run('iw', 'phy', phy, 'interface', 'add', name, 'type', 'monitor')
        created = True
        run('ip', 'link', 'set', name, 'up')
        tune(name, frequency)
        yield name
    finally:
        try:
            if created:
                run('iw', 'dev', name, 'del', check=False)
        finally:
            for managed, kind, up in state:
                if kind == 'managed' and up:
                    run('ip', 'link', 'set', managed, 'up', check=False)
