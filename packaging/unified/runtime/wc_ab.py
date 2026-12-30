#!/usr/bin/python3
"""Common Pi/NanoPi A/B helpers used by the existing wc-update wire protocol."""
import configparser
from contextlib import contextmanager, ExitStack
import fcntl
import hashlib
import json
import lzma
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import struct
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
import contract
import layout
import board_profile
import wc_resources
import wc_eeprom_guard
import wc_eeprom_probe
import wc_storage_boot

STATE = Path('/data/wlan-commander')
STAGED = STATE / 'ab-staged.json'
VERIFIER = '/usr/local/bin/verify-artifact.sh'


def run(*args, **kwargs):
    return subprocess.run([str(x) for x in args], check=True, **kwargs)


def output(*args):
    return run(*args, capture_output=True, text=True).stdout.strip()


def atomic(path, value):
    path = Path(path)
    fd, name = tempfile.mkstemp(prefix='.' + path.name, dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as stream:
            stream.write(value)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def slot_preparation_pending():
    """True while a 2.1.42 first boot's slot B copy is unfinished (wc_slot_prepare)."""
    import wc_slot_prepare
    return wc_slot_prepare.pending()


def inactive_root_ready(state):
    """Whether the inactive slot holds a root anyone may mount and read.

    False while slot B is still being copied after a 2.1.42 first boot, or
    when it was left unprepared for the next update to write. Readers of the
    previous slot (Orb migration, EEPROM maintenance, boot-info) skip it then.
    """
    if state['inactive_set'] == 'B' and slot_preparation_pending():
        return False
    try:
        _root_superblock(state['inactive_root'])
    except (OSError, ValueError):
        return False
    return True


@contextmanager
def mounted(device, filesystem, writable=False):
    if subprocess.run(['findmnt', '-rn', '-S', str(device)], stdout=subprocess.DEVNULL).returncode == 0:
        raise ValueError(f'refusing a device already mounted: {device}')
    with tempfile.TemporaryDirectory(prefix='wc-ab-', dir='/run') as tmp:
        options = 'rw' if writable else ('ro,noload' if filesystem == 'ext4' else 'ro')
        run('mount', '-t', filesystem, '-o', options, device, tmp)
        try:
            yield Path(tmp)
        finally:
            run('umount', tmp)


def board():
    if Path('/run/wc-board/error').exists():
        raise ValueError('hardware profile failed; inspect /run/wc-board/error')
    compatibles = Path('/proc/device-tree/compatible').read_bytes().decode().strip('\0').split('\0')
    product = None
    info = Path('/run/wc-board/productid')
    if info.is_file():
        product = info.read_text().strip()
    detected = contract.board_from_identity(compatibles, product, board_profile.pro_identity(),
                                            carrier=board_profile.carrier())
    if Path('/run/wc-board/board').read_text().strip() != detected:
        raise ValueError('live hardware does not match the initialized board profile')
    return detected


def mount_sources(path):
    """The devices findmnt reports for a mount point, as a set.

    A unit with ProtectSystem=full (wc-update.service) sees /boot/firmware twice: the
    real mount and systemd's read-only rebind of the same device, one per line. Read
    as one string, that never equals the boot partition, and every catalogue check the
    daemon ran with a kernel_bridge present failed as "mixed root and boot slots"
    . Identical lines are one mount; anything
    else still refuses, because the caller compares against exactly one device.
    """
    return {os.path.realpath(line.strip())
            for line in output('findmnt', '-n', '-o', 'SOURCE', path).splitlines() if line.strip()}


def device_state(*, allow_pending_data_growth=False):
    model = board()  # Unknown hardware never reaches block-device operations.
    root = os.path.realpath(output('findmnt', '-n', '-o', 'SOURCE', '/'))
    pattern, sector = contract.boot_disk(model)
    match = re.fullmatch(pattern, root)
    if not match:
        raise ValueError('unsupported root device; v2 reinstallation required')
    disk, number = match.groups()
    contract.validate_partition_table(json.loads(output('sfdisk', '--json', disk)), disk,
                                      allow_pending_data_growth=allow_pending_data_growth, sector=sector)
    node = lambda n: layout.partition_node(disk, n)
    active = 'A' if number == '5' else 'B'
    inactive = 'B' if active == 'A' else 'A'
    boot = node(2 if active == 'A' else 3)
    if mount_sources('/boot/firmware') != {boot}:
        raise ValueError('mixed root and boot slots')
    if mount_sources('/data') != {node(7)}:
        raise ValueError('persistent data is not mounted from this disk')
    if Path('/etc/wc-bootloader-abi').read_text().strip() != contract.BOOT_ABI:
        raise ValueError('bootloader ABI requires reinstallation')
    return dict(board=model, disk=disk, sector=sector, active_set=active, inactive_set=inactive,
                inactive_root=node(5 if inactive == 'A' else 6),
                inactive_boot=node(2 if inactive == 'A' else 3),
                active_boot_partition=2 if active == 'A' else 3,
                ab=True, ab_reason=contract.LAYOUT, mixed=False)


@contextmanager
def env_config(state):
    with tempfile.TemporaryDirectory(prefix='wc-env-', dir='/run') as tmp:
        path = Path(tmp) / 'fw_env.config'
        path.write_text(''.join(f'{state["disk"]} 0x{offset:x} 0x{layout.ENV_BYTES:x}\n'
                                for offset in layout.ENV_OFFSETS))
        yield path


def read_environment(state):
    with env_config(state) as config:
        values = dict(line.split('=', 1) for line in output('fw_printenv', '-c', config).splitlines() if '=' in line)
    if values.get('wc_bootloader_abi') != contract.BOOT_ABI:
        raise ValueError('redundant U-Boot environment has an incompatible ABI')
    if values.get('wc_committed') not in ('A', 'B'):
        raise ValueError('invalid committed U-Boot slot')
    return values


def write_environment(state, values):
    read_environment(state)
    with env_config(state) as config:
        script = config.parent / 'changes'
        script.write_text(''.join(f'{key}={value}\n' for key, value in values.items()))
        run('fw_setenv', '-c', config, '-s', script)
    actual = read_environment(state)
    if any(actual.get(key) != value for key, value in values.items()):
        raise ValueError('U-Boot environment readback failed')


def boot_state():
    import wc_slate7pro
    if wc_slate7pro.installed():return wc_slate7pro.boot_state()
    state = device_state()
    if state['board'] in contract.UBOOT_BOARDS:
        env = read_environment(state)
        state['default_set'] = env['wc_committed']
        state['is_tryboot'] = (env.get('upgrade_available') == '1' and
                               env.get('wc_trial') == state['active_set'] and
                               env.get('bootcount') == '1')
        args = dict(item.split('=', 1) for item in Path('/proc/cmdline').read_text().split() if '=' in item)
        if args.get('wc.slot') != state['active_set'] or args.get('wc.bootloader') != contract.BOOT_ABI:
            raise ValueError('running boot does not match the v2 U-Boot ABI')
    else:
        with mounted(layout.partition_node(state['disk'], 1), 'vfat') as config:
            values = configparser.ConfigParser()
            values.read(config / 'autoboot.txt')
        committed = values.get('all', 'boot_partition')
        if values.get('all', 'tryboot_a_b') != '1' or committed not in ('2', '3'):
            raise ValueError('invalid Pi default slot')
        state['default_set'] = 'A' if committed == '2' else 'B'
        props = Path('/proc/device-tree/chosen/bootloader')
        partition = int.from_bytes((props / 'partition').read_bytes(), 'big')
        if partition != state['active_boot_partition']:
            raise ValueError('firmware boot partition does not match mounted slot')
        state['is_tryboot'] = int.from_bytes((props / 'tryboot').read_bytes(), 'big') == 1
        try:
            pi_eeprom_check()
        except ValueError as error:
            state.update(ab=False, ab_reason=str(error))
    state['default_boot_partition'] = 2 if state['default_set'] == 'A' else 3
    return state


def write_pi_selection(state, committed, trial):
    number = lambda slot: 2 if slot == 'A' else 3
    text = f'[all]\ntryboot_a_b=1\nboot_partition={number(committed)}\n[tryboot]\nboot_partition={number(trial)}\n'
    with mounted(layout.partition_node(state['disk'], 1), 'vfat', writable=True) as config:
        record = config / 'autoboot.txt'
        if record.is_file() and record.stat().st_size == len(text):
            # Over the old text, in its own sector. FAT has no journal: a new file and a
            # rename touch its table, its folder and the freed block, and a power cut
            # between those left the only boot record pointing at a freed block
            # (33 of 113 cuts in a test).
            with open(record, 'r+b', buffering=0) as stream:
                stream.write(text.encode())
                os.fsync(stream.fileno())
        else:
            atomic(record, text)
        if record.read_text() != text:
            raise ValueError('Pi boot selection readback failed')


def partition_digest(path, length):
    digest = hashlib.sha256()
    with open(path, 'rb') as stream:
        while length:
            block = stream.read(min(length, 4 * layout.MIB))
            if not block:
                raise ValueError('short partition read')
            digest.update(block)
            length -= len(block)
    return digest.hexdigest()


def clear_leftovers(targets):
    """What a stage that was killed or lost power left behind: mounts, loop devices, 1.5 GB of copies.

    The caller holds the A/B lock, so none of it belongs to a running stage.
    """
    for target in targets:
        for point in subprocess.run(['findmnt', '-rn', '-S', target, '-o', 'TARGET'],
                                    capture_output=True, text=True).stdout.split():
            if not re.fullmatch(r'/run/wc-ab-[^/]+', point):
                raise ValueError('inactive partition is already mounted')
            run('umount', '-R', point)
            os.rmdir(point)
    for scratch in STATE.glob('.ota-*'):
        for loop in subprocess.run(['losetup', '-n', '-O', 'NAME', '-j', scratch / 'boot.fat'],
                                   capture_output=True, text=True).stdout.split():
            run('losetup', '-d', loop)
        shutil.rmtree(scratch)
    import wc_userlayer
    for scratch in wc_userlayer.scratch():
        shutil.rmtree(scratch)


def copy_partition(image, offset, length, target):
    if int(output('blockdev', '--getsize64', target)) != length:
        raise ValueError('inactive partition size changed')
    with image.open('rb') as src, open(target, 'r+b', buffering=0) as dst:
        src.seek(offset)
        remaining = length
        while remaining:
            block = src.read(min(remaining, 4 * layout.MIB))
            if not block:
                raise ValueError('truncated update image')
            view = memoryview(block)
            while view:
                count = dst.write(view)
                if not count:
                    raise ValueError('short partition write')
                view = view[count:]
            remaining -= len(block)
        os.fsync(dst.fileno())
    # fsync makes writes durable but leaves block-device pages cached. Boot
    # verification must read the device, not the pages we just wrote.
    run('blockdev', '--flushbufs', target)


def install_boot(boot_image, target, sector, label):
    """Write the signed boot FAT (512-byte sectors, as every OTA carries it).

    Linux cannot mount a FAT with sectors smaller than the disk's, so on a 4 KiB
    disk the same files go into a FAT made in the disk's own sectors. The signed
    tree hash binds names and bytes, not the filesystem, and the caller checks it
    on the result exactly as after a byte copy.
    """
    if sector == layout.SECTOR:
        copy_partition(boot_image, 0, layout.BOOT_BYTES, target)
        return
    if int(output('blockdev', '--getsize64', target)) != layout.BOOT_BYTES:
        raise ValueError('inactive partition size changed')
    run('mkfs.vfat', '-F', '32', '-S', str(layout.validate_sector(sector)), '-s', '1', '-n', label,
        target, stdout=subprocess.DEVNULL)
    loop = output('losetup', '--find', '--show', '--read-only', boot_image)
    try:
        with mounted(loop, 'vfat') as source, mounted(target, 'vfat', writable=True) as boot:
            for path in sorted(source.rglob('*')):
                name = path.relative_to(source)
                if path.is_symlink() or not (path.is_dir() or path.is_file()):
                    raise ValueError(f'boot tree contains a special file: {name}')
                if path.is_dir():
                    (boot / name).mkdir()
                else:
                    shutil.copyfile(path, boot / name)
            run('sync', '-f', boot)
    finally:
        run('losetup', '-d', loop)
    run('blockdev', '--flushbufs', target)


def private_copy(source, target, limit):
    """Snapshot untrusted upload bytes before verification; bound every copy."""
    total = 0
    with open(source, 'rb') as src, open(target, 'xb') as dst:
        while block := src.read(4 * layout.MIB):
            total += len(block)
            if total > limit:
                raise ValueError('upload or signature exceeds its size limit')
            dst.write(block)
    return total


def consume(stream, length, target=None, digest=None):
    while length:
        block = stream.read(min(length, 4 * layout.MIB))
        if not block:
            raise ValueError('truncated OTA image')
        if digest is not None:
            digest.update(block)
        if target is not None:
            view = memoryview(block)
            while view:
                count = target.write(view)
                if not count:
                    raise ValueError('short OTA write')
                view = view[count:]
        length -= len(block)


def validate_ota_header(header):
    if len(header) != 512 or header[510:] != b'\x55\xaa':
        raise ValueError('OTA MBR is missing')
    if int.from_bytes(header[440:444], 'little') != int(contract.DISK_ID, 16):
        raise ValueError('OTA disk identifier is incompatible')
    expected = [(layout.RESERVED, layout.BOOT_BYTES, 0x0c),
                (layout.RESERVED + layout.BOOT_BYTES, layout.ROOT_BYTES, 0x83)]
    for index, (start, length, kind) in enumerate(expected):
        entry = header[446 + index * 16:462 + index * 16]
        sector, count = struct.unpack('<II', entry[8:16])
        if entry[4] != kind or sector * 512 != start or count * 512 != length:
            raise ValueError('OTA partition geometry is incompatible')
    if any(header[478:510]):
        raise ValueError('OTA contains unexpected partitions')


def inspect_ota(artifact, boot_image):
    """Validate the entire decompressed stream, retaining only its FAT partition.

    A minimum-size data partition cannot hold a second unpacked 5.1 GiB image.
    Two bounded streaming passes preserve pre-write validation without that
    storage requirement. The signed private compressed snapshot stays unchanged.
    """
    digest = hashlib.sha256()
    with lzma.open(artifact, 'rb') as src, boot_image.open('xb') as boot:
        header = src.read(512)
        validate_ota_header(header)
        consume(src, layout.RESERVED - 512)
        consume(src, layout.BOOT_BYTES, target=boot)
        consume(src, layout.ROOT_BYTES, digest=digest)
        if src.read(1):
            raise ValueError('OTA image exceeds permitted geometry')
    return digest.hexdigest()


def write_ota_root(artifact, target, expected_hash):
    layout.validate_root_size(int(output('blockdev', '--getsize64', target)))
    digest = hashlib.sha256()
    with lzma.open(artifact, 'rb') as src, open(target, 'r+b', buffering=0) as dst:
        consume(src, layout.RESERVED + layout.BOOT_BYTES)
        consume(src, layout.ROOT_BYTES, target=dst, digest=digest)
        if src.read(1) or digest.hexdigest() != expected_hash:
            raise ValueError('private OTA snapshot changed while staging')
        os.fsync(dst.fileno())
    # The caller hashes this payload before growth or owner-layer changes.
    # Evict cached writes first so that readback can detect device I/O faults.
    run('blockdev', '--flushbufs', target)


def persist_login():
    run('/usr/local/sbin/wc-persist-login')


def grow_root(target):
    capacity = layout.validate_root_size(int(output('blockdev', '--getsize64', target)))
    with open(target, 'rb', buffering=0) as stream:
        stream.seek(1024)
        sb = stream.read(1024)
    if len(sb) != 1024 or sb[56:58] != b'\x53\xef':
        raise ValueError('root does not contain an ext4 filesystem')
    blocks = int.from_bytes(sb[4:8], 'little')
    if int.from_bytes(sb[96:100], 'little') & 0x80:
        blocks += int.from_bytes(sb[336:340], 'little') << 32
    shift = int.from_bytes(sb[24:28], 'little')
    if shift > 6 or not blocks:
        raise ValueError('invalid root filesystem size')
    used = blocks * (1024 << shift)
    if not layout.ROOT_BYTES <= used <= capacity:
        raise ValueError('root filesystem exceeds its validated slot or is too small')
    if used == capacity:
        return
    checked = subprocess.run(['e2fsck', '-f', '-p', str(target)])
    if checked.returncode not in (0, 1):
        raise ValueError('inactive root filesystem check failed')
    run('resize2fs', target)


# Booting selects a root by PARTUUID, never by these. Published roots carry A's
# value, so staging gives each slot its own and the two stop colliding in
# blkid, udisks and /dev/disk/by-uuid.
ROOT_UUIDS = {'A': '77637632-0000-4000-8000-000000000001',
              'B': '77637632-0000-4000-8000-000000000002'}


def _root_superblock(target):
    with open(target, 'rb', buffering=0) as stream:
        stream.seek(1024)
        sb = stream.read(1024)
    if len(sb) != 1024 or sb[56:58] != b'\x53\xef':
        raise ValueError('root does not contain an ext4 filesystem')
    return sb


def _superblock_uuid(sb):
    value = sb[104:120].hex()
    return '-'.join((value[:8], value[8:12], value[12:16], value[16:20], value[20:]))


def name_root(target, slot):
    """Give an unmounted, verified root its slot's filesystem UUID.

    metadata_csum_seed pins the checksum seed to the old UUID, so tune2fs
    rewrites the superblock copies only, not every metadata checksum.
    """
    wanted = ROOT_UUIDS[slot]
    sb = _root_superblock(target)
    if _superblock_uuid(sb) == wanted:
        return
    argv = ['tune2fs', '-U', wanted, target]
    if int.from_bytes(sb[100:104], 'little') & 0x400:  # metadata_csum
        argv[1:1] = ['-O', 'metadata_csum_seed']
    run(*argv, stdout=subprocess.DEVNULL)
    run('e2fsck', '-f', '-n', target, stdout=subprocess.DEVNULL)
    if _superblock_uuid(_root_superblock(target)) != wanted:
        raise ValueError('inactive root UUID did not take')


def require_recovery_idle(transactions=Path('/data/wc-recovery/transactions')):
    """Only completed recovery transactions release the inactive boot for OTA.

    Staging-only jobs live elsewhere and do not block normal updates. Callers
    hold the normal maintenance lease; recovery dispatch uses the same lease.
    Absence of the recovery anchor is the legacy/no-pending-operation case.
    """
    import wc_storage_transaction as journal
    def unique(pairs):
        result={}
        for key,value in pairs:
            if key in result:raise ValueError('Duplicate recovery state field')
            result[key]=value
        return result
    with ExitStack() as stack:
        try:parent=stack.enter_context(journal._directory(transactions))
        except FileNotFoundError:return
        names=os.listdir(parent)
        if len(names)>128:raise ValueError('Update held: recovery history requires inspection')
        for name in sorted(names):
            if not re.fullmatch('[0-9a-f]{32}',name):raise ValueError('Update held: unexpected recovery entry')
            child=os.open(name,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=parent)
            try:
                directory=os.fstat(child)
                if directory.st_uid!=os.geteuid() or stat.S_IMODE(directory.st_mode)!=0o700:
                    raise ValueError('Update held: unsafe recovery directory')
                fd=os.open('state.json',os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=child)
                try:
                    journal._check_file(fd);before=os.fstat(fd)
                    if not 0<before.st_size<=1024**2:raise ValueError('Update held: invalid recovery record size')
                    with os.fdopen(fd,'rb',closefd=False) as stream:raw=stream.read(1024**2+1)
                    fingerprint=lambda info:(info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns,info.st_ctime_ns)
                    if len(raw)!=before.st_size or any(fingerprint(info)!=fingerprint(before) for info in
                            (os.fstat(fd),os.stat('state.json',dir_fd=child,follow_symlinks=False))):
                        raise ValueError('Update held: recovery state changed')
                finally:os.close(fd)
            finally:os.close(child)
            record=json.loads(raw,object_pairs_hook=unique)
            if (type(record) is not dict or type(record.get('schema')) is not int or record['schema']!=1
                    or record.get('mode') not in ('read-only-backup','pi-read-only-backup')
                    or record.get('phase')!='restored'
                    or type(record.get('prefix_bytes')) is not int or record['prefix_bytes']!=48*1024**2
                    or any(not isinstance(record.get(key),str) or not re.fullmatch('[0-9a-f]{64}',record[key])
                           for key in ('prefix_sha256','backup_sha256'))):
                raise ValueError('Update held: finish pending storage recovery first')


def stage(artifact):
    require_recovery_idle()
    wc_eeprom_guard.require_clear()
    state = boot_state()
    if state.get('ab') is False:
        raise ValueError(state['ab_reason'])
    # An uncommitted trial runs from the non-default set. A trial committed
    # earlier in this boot does not block: on a Pi the firmware's tryboot flag
    # describes this boot only and stays set after commit(), and the U-Boot
    # path clears is_tryboot at commit. active == default is what "committed"
    # means on both, and it is what wc-update's confirm already relies on.
    if state['active_set'] != state['default_set']:
        raise ValueError('finish or revert the current trial before staging')
    # Keep the committed rollback path recovery-capable before replacing its
    # alternate. Legacy loaders retain their existing compatibility policy.
    if wc_storage_boot.required(state):
        wc_storage_boot.require_candidate(Path('/boot/firmware'),state)
    artifact = Path(artifact).resolve(strict=True)
    if not artifact.is_file():
        raise ValueError('update artifact is not a regular file')
    limit = layout.RESERVED + layout.BOOT_BYTES + layout.ROOT_BYTES
    if artifact.stat().st_size > limit:
        raise ValueError('compressed update exceeds its size limit')
    clear_leftovers((state['inactive_root'], state['inactive_boot']))
    needed, free = layout.BOOT_BYTES + artifact.stat().st_size + 512 * layout.MIB, shutil.disk_usage(STATE).free
    if free < needed:
        raise ValueError(f'the data partition has {free // layout.MIB} MB free and preparing this update needs '
                         f'{needed // layout.MIB} MB; delete some captures and try again')
    with tempfile.TemporaryDirectory(prefix='.ota-', dir=STATE) as tmp:
        snapshot = Path(tmp) / 'candidate.img.xz'
        private_copy(artifact, snapshot, limit)
        private_copy(str(artifact) + '.sig', str(snapshot) + '.sig', 16384)
        if Path(str(artifact) + '.p7').is_file():
            private_copy(str(artifact) + '.p7', str(snapshot) + '.p7', layout.MIB)
        # Direct invocations get the same signature boundary. Root-owned 0700
        # storage prevents a mutable upload from changing after verification.
        run(VERIFIER, snapshot, str(snapshot) + '.sig')
        artifact = snapshot
        boot_image = Path(tmp) / 'boot.fat'
        root_hash = inspect_ota(artifact, boot_image)
        loop = output('losetup', '--find', '--show', '--read-only', boot_image)
        try:
            with mounted(loop, 'vfat') as boot:
                metadata = contract.load_manifest(boot / 'wc-manifest.json', board=state['board'])
                if contract.tree_hash(boot) != metadata['boot_tree_sha256']:
                    raise ValueError('signed boot tree hash mismatch')
                recovery = wc_storage_boot.require_candidate(boot,state)
                # The signed description of the new base, for the user-layer preflight.
                for name in ('wc-base-index.json.gz', 'wc-base-manifest.json.gz'):
                    if (boot / name).is_file():
                        shutil.copyfile(boot / name, Path(tmp) / name)
                candidate_boot_info = dict(
                    kernel=metadata.get('kernel'),
                    config_txt=(boot / 'config.txt').read_text() if (boot / 'config.txt').is_file() else None,
                    dtbs=sorted(p.name for p in boot.glob('*.dtb') if p.is_file()),
                    dtbos=sorted(p.name for p in (boot / 'overlays').glob('*.dtbo') if p.is_file())
                    if (boot / 'overlays').is_dir() else [],
                )
        finally:
            run('losetup', '-d', loop)
        if root_hash != metadata['root_sha256']:
            raise ValueError('signed root filesystem hash mismatch')
        # The owner's changes must reach the new slot or the update does not
        # proceed: resolve them against the new base before writing anything.
        import wc_userlayer
        index_path, manifest_path = Path(tmp) / 'wc-base-index.json.gz', Path(tmp) / 'wc-base-manifest.json.gz'
        if not (index_path.is_file() and manifest_path.is_file()):
            raise ValueError('this update does not describe its base image; it cannot carry your changes')
        import gzip
        index = json.loads(gzip.decompress(index_path.read_bytes()))
        index.setdefault('boot', candidate_boot_info)
        slot_bytes = layout.validate_root_size(int(output('blockdev', '--getsize64', state['inactive_root'])))
        # Leave five percent of added capacity for ext4 growth metadata;
        # this estimate must not promise every raw byte to owner packages.
        index['root_free_bytes'] += (slot_bytes - layout.ROOT_BYTES) * 95 // 100
        plan = wc_userlayer.preflight(index,
                                      json.loads(gzip.decompress(manifest_path.read_bytes())),
                                      contract.sha256(artifact))
        if plan['report']['state'] != 'ready':
            raise ValueError('update held: ' + '; '.join(c['reason'] for c in plan['report']['conflicts']
                                                          if c['id'] not in plan['report']['dropped']))
        # Only now, after signature/board/layout/ABI/content validation, write B/A.
        persist_login()
        STAGED.unlink(missing_ok=True)
        # On the card before the first write: a power cut must not bring back the
        # record of an earlier update for a slot that no longer holds it.
        run('sync', '-f', STATE)
        # A first-boot copy of the factory B is no longer wanted once an
        # update writes B; root A may then grow at the next boot.
        import wc_slot_prepare
        wc_slot_prepare.supersede()
        write_ota_root(artifact, state['inactive_root'], metadata['root_sha256'])
        if partition_digest(state['inactive_root'], layout.ROOT_BYTES) != metadata['root_sha256']:
            raise ValueError('inactive root readback mismatch')
        # Hash the signed 4.5 GiB payload before changing its ext4 metadata.
        # Growing before user-layer application makes the full physical slot
        # available to carried packages; legacy slots remain supported.
        grow_root(state['inactive_root'])
        name_root(state['inactive_root'], state['inactive_set'])
        # The base is verified; now add the owner's layer. root_sha256 stays the
        # generation's identity and nothing re-hashes the slot after this point.
        with mounted(state['inactive_root'], 'ext4', writable=True) as slot:
            receipt = wc_userlayer.apply(plan, slot, contract.sha256(artifact), metadata['root_sha256'])
            wc_storage_boot.require_root(slot,recovery)
        install_boot(boot_image, state['inactive_boot'], state.get('sector', layout.SECTOR),
                     'BOOT1FS' if state['inactive_set'] == 'A' else 'BOOT2FS')
        with mounted(state['inactive_boot'], 'vfat', writable=True) as boot:
            if contract.tree_hash(boot) != metadata['boot_tree_sha256']:
                raise ValueError('inactive boot readback mismatch')
            root_num = 5 if state['inactive_set'] == 'A' else 6
            text = (boot / 'cmdline.txt').read_text()
            text, roots = re.subn(r'root=PARTUUID=[0-9a-f]{8}-0[56]',
                                 f'root=PARTUUID={contract.DISK_ID}-{root_num:02d}', text)
            text, slots = re.subn(r'wc.slot=[AB]', f'wc.slot={state["inactive_set"]}', text)
            if roots != 1 or slots != 1:
                raise ValueError('invalid slot-specific Pi boot command line')
            atomic(boot / 'cmdline.txt', text)
            if state['board'] in board_profile.TREES:
                board_profile.personalize(boot, state['board'], board_profile.serial())
            import wc_display
            if state['board'] == 'raspberry-pi-5':
                wc_display.personalize(boot)
            boot_receipt = wc_userlayer.apply_boot(plan, boot, generation=metadata['root_sha256'])
            if any(boot_receipt.get(k) for k in ('config_user', 'dtbs', 'dtbos')) or boot_receipt.get('config_txt') != 'unchanged':
                receipt['boot'] = boot_receipt
            (boot / 'wc-user-layer.json').write_text(json.dumps(receipt, indent=1, sort_keys=True) + '\n')
            installed_boot_hash = contract.tree_hash(boot)
            installed_metadata = dict(metadata, boot_tree_sha256=installed_boot_hash)
            atomic(boot / 'wc-manifest.json', json.dumps(installed_metadata, indent=2) + '\n')
        record = dict(version=contract.release_of(metadata), target=state['inactive_set'],
                      board=state['board'], artifact_sha256=contract.sha256(artifact),
                      root_sha256=metadata['root_sha256'], boot_tree_sha256=installed_boot_hash,
                      source_boot_tree_sha256=metadata['boot_tree_sha256'], bootloader_abi=contract.BOOT_ABI,
                      user_layer=dict(dpkg_status_sha256=receipt['dpkg_status_sha256'], packages=receipt['packages'],
                                      dropped=receipt['dropped']))
        atomic(STAGED, json.dumps(record, indent=2) + '\n')
    print('Verified update staged in slot ' + state['inactive_set'])


def pi_eeprom_check(tree=Path('/proc/device-tree')):
    # The 2022-10-18 build was promoted unchanged to stable on 2022-10-20.
    # Require its exact revision and capability bits at that boundary.
    try:
        loader = tree / 'chosen/bootloader'
        raw = (loader / 'build-timestamp').read_bytes()
    except OSError as error:
        raise ValueError('Pi EEPROM version unavailable; cannot verify safe A/B boot') from error
    if len(raw) != 4:
        raise ValueError('Pi EEPROM timestamp is invalid; cannot verify safe A/B boot')
    version_file = loader / 'version'
    capabilities_file = loader / 'capabilities'
    version = version_file.read_bytes().rstrip(b'\0').decode('ascii', errors='replace') if version_file.exists() else None
    capabilities_raw = capabilities_file.read_bytes() if capabilities_file.exists() else None
    capabilities = int.from_bytes(capabilities_raw, 'big') if capabilities_raw is not None and len(capabilities_raw) == 4 else None
    if not wc_eeprom_probe.supports_ab(int.from_bytes(raw, 'big'), version, capabilities):
        raise ValueError('Pi EEPROM lacks verified A/B support; update before OTA')


def pi_reboot_mode(tree=Path('/proc/device-tree')):
    """Mainline reboot-mode matches 'tryboot', not downstream's '0 tryboot'."""
    try:
        name = (tree / '__symbols__/firmware').read_bytes().rstrip(b'\0').decode()
        node = tree / name.lstrip('/')
        compatible = (node / 'compatible').read_bytes().split(b'\0')
        if (b'raspberrypi,bcm2835-firmware' not in compatible or
                (node / 'mode-tryboot').read_bytes() != b'\0\0\0\1'):
            raise ValueError('Pi firmware trial boot mode is unavailable')
    except OSError as error:
        raise ValueError('running Pi kernel/DT lacks trial boot support; update boot assets first') from error
    pi_eeprom_check(tree)
    return 'tryboot'


def trial(check=False):
    require_recovery_idle()
    wc_eeprom_guard.require_clear()
    state = boot_state()
    if not state['ab']:raise ValueError(state['ab_reason'])
    staged = json.loads(STAGED.read_text())
    if state['active_set'] != state['default_set']:          # as in stage()
        raise ValueError('a trial is already active')
    if staged.get('target') != state['inactive_set'] or staged.get('board') != state['board']:
        raise ValueError('staged update does not match this device/slot')
    with mounted(state['inactive_boot'], 'vfat') as boot:
        metadata = contract.load_manifest(boot / 'wc-manifest.json', board=state['board'])
        if contract.release_of(metadata) != staged.get('version') or metadata['root_sha256'] != staged.get('root_sha256'):
            raise ValueError('staged root metadata changed')
        if contract.tree_hash(boot) != staged.get('boot_tree_sha256'):
            raise ValueError('staged boot files changed')
        wc_storage_boot.require_candidate(boot,state)
    if wc_storage_boot.required(state):
        wc_storage_boot.require_candidate(Path('/boot/firmware'),state)
    reboot_mode = pi_reboot_mode() if (state['board'] not in contract.UBOOT_BOARDS and state['board'] != 'glinet-gl-be10000') else None
    if check:
        print('Trial preflight passed')
        return
    persist_login()
    if state['board'] == 'glinet-gl-be10000':
        import wc_slate7pro
        wc_slate7pro.set_trial(state['inactive_set'])
        run('sync')
        run('/usr/sbin/reboot')
    elif state['board'] in contract.UBOOT_BOARDS:
        write_environment(state, dict(wc_trial=state['inactive_set'], upgrade_available='1', bootcount='0', bootlimit='1'))
        run('sync')
        run('/usr/sbin/reboot')
    else:
        write_pi_selection(state, state['default_set'], state['inactive_set'])
        run('sync')
        run('/usr/sbin/reboot', reboot_mode)


def commit():
    require_recovery_idle()
    wc_eeprom_guard.require_clear()
    state = boot_state()
    if not state['ab']:raise ValueError(state['ab_reason'])
    staged = json.loads(STAGED.read_text())
    if not state['is_tryboot'] or state['active_set'] == state['default_set']:
        raise ValueError('not running an uncommitted trial')
    if staged.get('target') != state['active_set'] or staged.get('board') != state['board']:
        raise ValueError('running trial does not match the staged update')
    if wc_storage_boot.required(state):
        recovery=wc_storage_boot.require_candidate(Path('/boot/firmware'),state)
        wc_storage_boot.require_root(Path('/'),recovery)
        # The previous default remains the rollback slot until this commit.
        with mounted(state['inactive_boot'],'vfat') as fallback:
            wc_storage_boot.require_candidate(fallback,state)
    if state['board'] == 'glinet-gl-be10000':
        import wc_slate7pro
        wc_slate7pro.commit_slot(state['active_set'])
    elif state['board'] in contract.UBOOT_BOARDS:
        write_environment(state, dict(wc_committed=state['active_set'], upgrade_available='0', bootcount='0'))
    else:
        write_pi_selection(state, state['active_set'], state['inactive_set'])
    # It watches a trial, and this no longer is one.
    subprocess.run(['systemctl', '--no-block', 'stop', 'wc-trial-guard.service'])
    print('Committed slot ' + state['active_set'])


def reserve_maintenance():
    """Refuse staging or reboot while a panel/API/SSH job owns any resource."""
    lease = wc_resources.call(dict(op='acquire', resources=['maintenance'],
                                   owner='Commander system update'))
    try:
        wc_resources.call(dict(op='attach', token=lease['token']))
    except BaseException:
        wc_resources.call(dict(op='release', token=lease['token']))
        raise
    # The broker tracks this helper's PID, including errors and abrupt exits.


def lock_slots(lock, wait=0, pause=lambda: time.sleep(10)):
    """One user of the slots at a time. With `wait`, a first start may finish preparing slot B.

    That copy takes up to 20 minutes and an owner updates a new sensor at once.
    """
    end = time.monotonic() + wait
    while True:
        try:
            return fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if time.monotonic() >= end or not slot_preparation_pending():
                raise ValueError('another update or a first start is still working on this sensor; '
                                 'try again when it has finished') from None
        pause()


def reason(error):
    """One line for the owner: wc-update shows the last one this program prints."""
    if not isinstance(error, subprocess.CalledProcessError):
        return str(error)
    said = error.stderr or error.stdout or ''
    lines = (said.decode(errors='replace') if isinstance(said, bytes) else said).strip().splitlines()
    return f'{Path(str(error.cmd[0])).name} failed (exit {error.returncode})' + (': ' + lines[-1] if lines else '')


def main():
    if os.geteuid() != 0:
        raise ValueError('root required')
    name = Path(sys.argv[0]).name
    args = sys.argv[1:]
    if name == 'boot-info':
        state = boot_state()
        if args == ['--inactive-release']:
            if not inactive_root_ready(state):
                # Exit 2 is "no release marker on the spare" to wc-update.
                print('wc-ab: the inactive slot holds no root yet (first-boot preparation or next update)',
                      file=sys.stderr)
                sys.exit(2)
            with mounted(state['inactive_root'], 'ext4') as root:
                print((root / 'etc/wlan-commander-release').read_text(), end='')
        elif args in ([], ['--json']):
            print(json.dumps(state, indent=2))
        else:
            raise ValueError('unsupported boot-info arguments')
        return
    with open('/run/lock/wc-ab.lock', 'a') as lock:
        lock_slots(lock, wait=1800 if name == 'update-alternate-partition' and args != ['--clean'] else 0)
        # Stopped, or its SSH session ended: unmount and delete the copies on the way out.
        for number in (signal.SIGTERM, signal.SIGHUP):
            signal.signal(number, lambda *_: sys.exit('wc-ab: stopped before it was finished'))
        if name == 'update-alternate-partition' and args == ['--clean']:
            clear_leftovers(())
        elif name == 'update-alternate-partition' and len(args) == 1:
            reserve_maintenance()
            stage(args[0])
        elif name == 'tryboot-alternate' and args in ([], ['--check']):
            reserve_maintenance()
            trial(check=bool(args))
        elif name == 'commit-current-partition' and not args:
            commit()
        else:
            raise ValueError('unsupported A/B helper invocation')


if __name__ == '__main__':
    try:
        main()
    except (ValueError, OSError, KeyError, subprocess.CalledProcessError, configparser.Error, lzma.LZMAError) as error:
        print(f'wc-ab: {reason(error)}', file=sys.stderr)
        sys.exit(1)
