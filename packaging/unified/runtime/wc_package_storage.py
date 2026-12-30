"""Per-slot writable Debian assets on DATA, with pre-unpack space checks.

Factory bundles remain verified compressed seeds. Mutable files belong to one
root generation and partition, never to both slots' independent dpkg databases.
"""
import fcntl
import fnmatch
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile

BASE = Path('/data/package-storage')
KIOSK = Path('/usr/share/wc-kiosk')
ASSETS = {'chromium': '/usr/lib/chromium'}
UNITS = {'chromium': 'usr-lib-chromium.mount'}
SLOT = re.compile(r'(.+)-([a-f0-9]{64})')
# dpkg path filters, evaluated in order with the last match winning, exactly as
# dpkg applies path-exclude/path-include. Copyright notices and Commander's own
# receipts and licences stay; nothing in the console or kiosk reads the rest
# (Chromium's UI strings live in /usr/lib/chromium/locales, not here).
PATH_FILTERS = (
    ('exclude', '/usr/share/doc/*'),
    ('include', '/usr/share/doc/*/copyright'),
    ('include', '/usr/share/doc/wc-*'),
    ('exclude', '/usr/share/man/*'),
    ('exclude', '/usr/share/info/*'),
    ('exclude', '/usr/share/locale/*'),
    ('include', '/usr/share/locale/locale.alias'),
    ('include', '/usr/share/locale/en*'),
)
# Grafana is the monitoring add-on (wc_monitoring): a pinned bundle on DATA.
# Installed as a package it would put about 1.3 GB on the root.
OTA_ONLY = {'grafana': 'Grafana is the monitoring add-on: install it from the console (Device, Advanced dashboards), not with APT'}
GENERATION = '.generation.json'
MIB = 1024**2
ROOT_RESERVE = 128 * MIB
DATA_RESERVE = 512 * MIB


def sha(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def private(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o077:
        raise ValueError('Unsafe package storage directory: ' + str(path))


def slot_key():
    source = subprocess.check_output(['findmnt', '-n', '-o', 'SOURCE', '/'], text=True).strip()
    if not re.fullmatch(r'/dev/(mmcblk[0-9]+p[56]|sd[a-z]+[56])', os.path.realpath(source)):
        raise ValueError('Cannot identify an independent A/B root slot')
    partition = subprocess.check_output(['blkid', '-s', 'PARTUUID', '-o', 'value', source], text=True).strip()
    if not re.fullmatch(r'[a-fA-F0-9-]{8,64}', partition):
        raise ValueError('Cannot identify root partition')
    manifest = Path('/boot/firmware/wc-manifest.json')
    if manifest.is_file():
        generation = json.loads(manifest.read_text())['root_sha256']
        if not re.fullmatch('[a-f0-9]{64}', generation):
            raise ValueError('Invalid root image generation')
    else:
        receipt = Path('/usr/share/wc-unified/slate7pro-provenance.json')
        if not receipt.is_file():
            raise ValueError('Missing immutable root generation receipt')
        generation = sha(receipt)
    return partition.lower() + '-' + generation


def board_managed(name):
    """True when a board drop-in mounts its own cache over this asset path.

    A board's own USB browser cache overrides What= for the Chromium mount. Its
    verified read-only files are not ours to seed or to hand to dpkg.
    """
    try:
        what = subprocess.check_output(['systemctl', 'show', '-P', 'What', UNITS[name]],
                                       text=True, stderr=subprocess.DEVNULL).strip()
    except (OSError, subprocess.SubprocessError):
        return False
    return bool(what) and what != str(BASE/'current'/name)


def require_space(root_free, data_free, root_needed=0, data_needed=0):
    for name, free, needed, reserve in (('root', root_free, root_needed, ROOT_RESERVE),
                                       ('DATA', data_free, data_needed, DATA_RESERVE)):
        if free < needed + reserve:
            shortfall = needed + reserve - free
            raise ValueError(f'Insufficient {name} space: free at least {(shortfall + MIB - 1)//MIB} MiB before installing packages')


def verify_seed(directory, proof):
    records = proof.get('files', proof.get('entries'))
    if not isinstance(records, dict):
        raise ValueError('Missing factory file inventory')
    files_only = 'files' in proof
    actual = {str(p.relative_to(directory)) for p in directory.rglob('*')
              if not files_only or p.is_symlink() or not p.is_dir()}
    expected = set(records) - {'.'}
    if actual != expected:
        raise ValueError('Factory asset inventory differs')
    for name, record in records.items():
        path = PurePosixPath(name)
        if path.is_absolute() or '..' in path.parts:
            raise ValueError('Invalid factory asset path')
        target = directory/name
        info = target.lstat()
        if info.st_uid != record.get('uid', 0) or info.st_gid != record.get('gid', 0):
            raise ValueError('Factory asset owner differs')
        if stat.S_IMODE(info.st_mode) != record['mode']:
            raise ValueError('Factory asset permissions differ')
        kind = record.get('kind', 'file')
        if kind == 'file' and (not stat.S_ISREG(info.st_mode) or sha(target) != record['sha256']):
            raise ValueError('Factory asset content differs')
        if kind == 'directory' and not stat.S_ISDIR(info.st_mode):
            raise ValueError('Factory asset directory differs')
        if kind == 'link' and (not stat.S_ISLNK(info.st_mode) or os.readlink(target) != record['target']):
            raise ValueError('Factory asset link differs')


def relocate_bundle(source, digest):
    """Reclaim root bytes only after a durable, verified DATA copy exists."""
    destination = BASE/'factory'/f'{digest}.squashfs'
    private(destination.parent)
    if not destination.exists():
        with tempfile.NamedTemporaryFile(prefix='.copy-', dir=destination.parent, delete=False) as out:
            temporary = Path(out.name)
            try:
                with source.open('rb') as stream:
                    shutil.copyfileobj(stream, out)
                out.flush(); os.fsync(out.fileno())
                if sha(temporary) != digest:
                    raise ValueError('Factory bundle copy differs')
                os.replace(temporary, destination)
            finally:
                temporary.unlink(missing_ok=True)
    if destination.is_symlink() or sha(destination) != digest:
        raise ValueError('Stored factory bundle differs')
    os.sync()
    if not source.is_symlink():
        temporary = source.with_name(source.name + '.data-next')
        temporary.unlink(missing_ok=True)
        temporary.symlink_to(destination)
        os.replace(temporary, source)
        os.sync()
    elif source.resolve() != destination:
        raise ValueError('Unexpected factory bundle selector')
    return destination


def generation(slot):
    """Sequence and referenced factory bundles of one slot generation."""
    try:
        value = json.loads((slot/GENERATION).read_text())
    except (OSError, ValueError):
        value = {}
    sequence = value.get('sequence') if isinstance(value, dict) else None
    bundles = value.get('bundles') if isinstance(value, dict) else None
    digests = {d for d in (bundles or {}).values() if isinstance(d, str)}
    for ready in slot.glob('*.ready'):
        try:
            digests.add(ready.read_text().strip())
        except OSError:
            pass
    return (sequence if type(sequence) is int else 0), digests


def collect(active, needed):
    """Keep the active generation and the newest generation of each other root
    partition (the rollback set); remove the rest and unreferenced bundles.

    A root partition holds one generation at a time, so an older generation of
    the same partition can never boot again. Ordering uses a sequence written
    when a generation is first prepared, never the clock: sensors boot without
    a trusted one. Runs only from prepare(), once per boot.
    """
    slots = {}
    for entry in BASE.iterdir():
        match = SLOT.fullmatch(entry.name)
        if match and entry.is_dir() and not entry.is_symlink():
            slots[entry.name] = (match[1], *generation(entry))
    partition = SLOT.fullmatch(active)[1]
    keep = {active}
    newest = {}
    for name, (part, sequence, _) in slots.items():
        if part != partition:
            newest[part] = max(newest.get(part, sequence), sequence)
    keep.update(name for name, (part, sequence, _) in slots.items()
                if part != partition and sequence == newest[part])
    referenced = set(needed)
    for name in keep & slots.keys():
        referenced |= slots[name][2]
    removed = []
    for name in sorted(slots.keys() - keep):
        shutil.rmtree(BASE/name)
        removed.append(name)
    factory = BASE/'factory'
    if factory.is_dir():
        for bundle in sorted(factory.iterdir()):
            if bundle.name.startswith('.copy-') or (
                    bundle.name.endswith('.squashfs') and bundle.name.removesuffix('.squashfs') not in referenced):
                bundle.unlink()
                removed.append('factory/' + bundle.name)
    if (BASE/active).is_dir():
        for stale in (BASE/active).glob('.unpack-*'):
            shutil.rmtree(stale)
            removed.append(active + '/' + stale.name)
    if removed:
        os.sync()
    return removed


def prepare():
    if os.geteuid() != 0 or not os.path.ismount('/data'):
        raise ValueError('Root and mounted persistent DATA required')
    private(BASE)
    with (BASE/'prepare.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        key = slot_key()
        if not SLOT.fullmatch(key):
            raise ValueError('Invalid root slot key')
        managed = [name for name in ASSETS if not board_managed(name)]
        needed = {name: json.loads((KIOSK/f'{name}.json').read_text())['sha256'] for name in managed}
        slot = BASE/key
        if not (slot/GENERATION).is_file():
            sequence = max([generation(p)[0] for p in BASE.iterdir()
                            if SLOT.fullmatch(p.name) and p.is_dir() and not p.is_symlink()] + [0]) + 1
        # Reclaim unreachable generations before seeding, when DATA is tightest.
        collect(key, needed.values())
        private(slot)
        if not (slot/GENERATION).is_file():
            (slot/GENERATION).write_text(json.dumps(dict(sequence=sequence, bundles=needed)) + '\n')
        for name in managed:
            source = KIOSK/f'{name}.squashfs'
            proof = json.loads(source.with_suffix('.json').read_text())
            digest = proof['sha256']
            if not re.fullmatch('[a-f0-9]{64}', digest) or sha(source) != digest:
                raise ValueError('Factory bundle hash mismatch')
            target = slot/name
            ready = slot/f'{name}.ready'
            if ready.is_file() and ready.read_text().strip() == digest and target.is_dir() and not target.is_symlink():
                # APT may legitimately have replaced the factory files. Do not
                # reset those files behind the active slot's package database.
                continue
            if target.exists() and not target.is_symlink():
                verify_seed(target, proof)
                ready.write_text(digest + '\n')
                os.sync()
                continue
            if target.is_symlink():
                raise ValueError('Package storage cannot be a symlink')
            required = proof.get('unpacked_bytes')
            if type(required) is not int or required <= 0:
                raise ValueError('Rebuild factory bundle with unpacked-size metadata')
            require_space(shutil.disk_usage('/').free + source.stat().st_size,
                          shutil.disk_usage(BASE).free, data_needed=required + source.stat().st_size + 16*MIB)
            bundle = relocate_bundle(source, digest)
            with tempfile.TemporaryDirectory(prefix='.unpack-', dir=slot) as temp:
                staged = Path(temp)/'files'
                subprocess.run(['unsquashfs', '-no-progress', '-processors', '1', '-d', str(staged), str(bundle)], check=True)
                verify_seed(staged, proof)
                os.sync()
                os.replace(staged, target)
                ready.write_text(digest + '\n')
                os.sync()
        current = BASE/'current'
        temporary = BASE/'.current-next'
        temporary.unlink(missing_ok=True)
        temporary.symlink_to(slot.name)
        os.replace(temporary, current)
        os.sync()


def excluded(name):
    """True when dpkg's path filters keep this path out of the root."""
    result = False
    for kind, pattern in PATH_FILTERS:
        if fnmatch.fnmatchcase(name, pattern):
            result = kind == 'exclude'
    return result


def dpkg_filter_config():
    return ''.join(f'path-{kind}={pattern}\n' for kind, pattern in PATH_FILTERS)


DPKG_INFO = Path('/var/lib/dpkg/info')


def merged(path):
    """The /usr spelling of a path under merged /usr."""
    for top in ('bin', 'sbin', 'lib', 'lib32', 'lib64'):
        if path == '/' + top or path.startswith('/' + top + '/'):
            return '/usr' + path
    return path


def image_files(info=DPKG_INFO):
    """Files the image's own firmware and kernel packages own.

    Another package shipping one would make dpkg stop half way with "trying to
    overwrite"; refusing first leaves nothing to repair."""
    owned = {}
    for listing in sorted(Path(info).glob('*.list')):
        name = listing.name[:-len('.list')].split(':')[0]
        if name == 'wc-firmware' or name.startswith('wc-kernel-'):
            for line in listing.read_text(errors='surrogateescape').splitlines():
                # .list names directories too; sharing a directory is normal.
                if line.startswith('/') and not os.path.isdir(line):
                    owned[merged(line)] = name
    return owned


def package_bytes(packages, owned=None):
    root_bytes = data_bytes = 0
    owned = image_files() if owned is None else owned
    for package in packages:
        process = subprocess.Popen(['dpkg-deb', '--fsys-tarfile', str(package)], stdout=subprocess.PIPE)
        try:
            with tarfile.open(fileobj=process.stdout, mode='r|') as archive:
                for entry in archive:
                    path = PurePosixPath(entry.name)
                    if path.is_absolute() or '..' in path.parts:
                        raise ValueError('Invalid package path')
                    name = '/' + str(path).removeprefix('./')
                    if any(name == p or name.startswith(p + '/') for p in ('/boot', '/lib/modules', '/usr/lib/modules')):
                        raise ValueError('Kernel and boot updates must use a compatible signed firmware image')
                    if not entry.isdir() and merged(name) in owned:
                        raise ValueError(f'{package} would replace {name}, which {owned[merged(name)]} owns: '
                                         + IMAGE_OWNED_REASON)
                    if excluded(name):
                        continue
                    amount = ((entry.size + 4095)//4096)*4096 + 4096
                    if any(name == p or name.startswith(p + '/') for p in [*ASSETS.values(), '/data']):
                        data_bytes += amount
                    else:
                        root_bytes += amount
            if process.wait():
                raise ValueError('Cannot inspect the package before unpacking')
        finally:
            if process.poll() is None:
                process.kill(); process.wait()
            process.stdout.close()
    return root_bytes, data_bytes


IMAGE_OWNED_PREFIXES = ('armbian-firmware', 'armbian-bsp-cli-', 'armbian-bsp-desktop-',
                        'wc-firmware', 'wc-kernel-')
IMAGE_OWNED_REASON = ('The kernel, firmware and board support package are part of the sensor image and change only '
                      'with an image update; installing them with APT could replace firmware the kernel was qualified with')


def refuse_ota_only(packages):
    for package in packages:
        name = subprocess.check_output(['dpkg-deb', '--field', str(package), 'Package'], text=True).strip()
        if name in OTA_ONLY:
            raise ValueError(OTA_ONLY[name])
        if name.startswith(IMAGE_OWNED_PREFIXES):
            raise ValueError(IMAGE_OWNED_REASON)


def booted():
    return os.path.isdir('/run/systemd/system')


def check(packages=()):
    # An offline image builder's chroot has no booted systemd, no DATA and no
    # asset mounts; build-image.py owns its space gate. Without this, every
    # build derived from a root carrying these hooks refused its first apt run.
    if not booted():
        return
    refuse_ota_only(packages)
    if not os.path.ismount('/data'):
        raise ValueError('Persistent DATA is not mounted; package installation refused')
    for name, target in ASSETS.items():
        mounted = subprocess.check_output(['findmnt', '-n', '-T', target, '-o', 'TARGET'], text=True).strip()
        if mounted != target:
            raise ValueError('Package assets are not mounted; complete storage preparation before installing packages')
        source = subprocess.check_output(['findmnt', '-n', '-T', target, '-o', 'OPTIONS'], text=True).strip()
        if 'ro' in source.split(','):
            if board_managed(name):
                raise ValueError(f'This board mounts {target} from its own read-only cache; Debian package changes are not supported on it yet')
            raise ValueError('Read-only package assets remain mounted; complete the image upgrade and restart first')
    require_space(shutil.disk_usage('/').free, shutil.disk_usage('/data').free, *package_bytes(packages))


def main():
    if sys.argv[1:] == ['prepare']:
        prepare()
    elif sys.argv[1:] == ['check']:
        check()
    elif sys.argv[1:] == ['check-packages']:
        check([line.rstrip('\n') for line in sys.stdin if line.strip()])
    else:
        raise ValueError('usage: wc-package-storage prepare|check|check-packages')


if __name__ == '__main__':
    try:
        main()
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        raise SystemExit(str(error))
