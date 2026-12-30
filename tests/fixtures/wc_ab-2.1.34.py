#!/usr/bin/python3
"""Common Pi/NanoPi A/B helpers used by the existing wc-update wire protocol."""
import configparser
from contextlib import contextmanager
import fcntl
import hashlib
import json
import lzma
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
import contract
import layout
import board_profile
import wc_resources
import wc_eeprom_guard
import wc_eeprom_probe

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
    detected = contract.board_from_identity(compatibles, product, board_profile.pro_identity())
    if Path('/run/wc-board/board').read_text().strip() != detected:
        raise ValueError('live hardware does not match the initialized board profile')
    return detected


def device_state():
    model = board()  # Unknown hardware never reaches block-device operations.
    root = os.path.realpath(output('findmnt', '-n', '-o', 'SOURCE', '/'))
    match = re.fullmatch(r'(/dev/mmcblk[0-9]+)p([56])', root)
    if not match:
        raise ValueError('unsupported root device; v2 MMC reinstallation required')
    disk, number = match.groups()
    contract.validate_partition_table(json.loads(output('sfdisk', '--json', disk)), disk)
    active = 'A' if number == '5' else 'B'
    inactive = 'B' if active == 'A' else 'A'
    boot = disk + ('p2' if active == 'A' else 'p3')
    if os.path.realpath(output('findmnt', '-n', '-o', 'SOURCE', '/boot/firmware')) != boot:
        raise ValueError('mixed root and boot slots')
    if os.path.realpath(output('findmnt', '-n', '-o', 'SOURCE', '/data')) != disk + 'p7':
        raise ValueError('persistent data is not mounted from this disk')
    if Path('/etc/wc-bootloader-abi').read_text().strip() != contract.BOOT_ABI:
        raise ValueError('bootloader ABI requires reinstallation')
    return dict(board=model, disk=disk, active_set=active, inactive_set=inactive,
                inactive_root=disk + ('p5' if inactive == 'A' else 'p6'),
                inactive_boot=disk + ('p2' if inactive == 'A' else 'p3'),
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
    state = device_state()
    if state['board'] == 'nanopi-zero2':
        env = read_environment(state)
        state['default_set'] = env['wc_committed']
        state['is_tryboot'] = (env.get('upgrade_available') == '1' and
                               env.get('wc_trial') == state['active_set'] and
                               env.get('bootcount') == '1')
        args = dict(item.split('=', 1) for item in Path('/proc/cmdline').read_text().split() if '=' in item)
        if args.get('wc.slot') != state['active_set'] or args.get('wc.bootloader') != contract.BOOT_ABI:
            raise ValueError('running boot does not match the v2 U-Boot ABI')
    else:
        with mounted(state['disk'] + 'p1', 'vfat') as config:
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
    with mounted(state['disk'] + 'p1', 'vfat', writable=True) as config:
        atomic(config / 'autoboot.txt', text)
        if (config / 'autoboot.txt').read_text() != text:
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
    if int(output('blockdev', '--getsize64', target)) != layout.ROOT_BYTES:
        raise ValueError('inactive root size changed')
    digest = hashlib.sha256()
    with lzma.open(artifact, 'rb') as src, open(target, 'r+b', buffering=0) as dst:
        consume(src, layout.RESERVED + layout.BOOT_BYTES)
        consume(src, layout.ROOT_BYTES, target=dst, digest=digest)
        if src.read(1) or digest.hexdigest() != expected_hash:
            raise ValueError('private OTA snapshot changed while staging')
        os.fsync(dst.fileno())


def persist_login():
    run('/usr/local/sbin/wc-persist-login')


def stage(artifact):
    wc_eeprom_guard.require_clear()
    state = boot_state()
    if state.get('ab') is False:
        raise ValueError(state['ab_reason'])
    if state['active_set'] != state['default_set'] or state['is_tryboot']:
        raise ValueError('finish or revert the current trial before staging')
    artifact = Path(artifact).resolve(strict=True)
    if not artifact.is_file():
        raise ValueError('update artifact is not a regular file')
    limit = layout.RESERVED + layout.BOOT_BYTES + layout.ROOT_BYTES
    if artifact.stat().st_size > limit:
        raise ValueError('compressed update exceeds its size limit')
    if shutil.disk_usage(STATE).free < layout.BOOT_BYTES + artifact.stat().st_size + 512 * layout.MIB:
        raise ValueError('insufficient persistent storage to validate OTA image')
    for target in (state['inactive_root'], state['inactive_boot']):
        if subprocess.run(['findmnt', '-rn', '-S', target], stdout=subprocess.DEVNULL).returncode == 0:
            raise ValueError('inactive partition is already mounted')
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
        finally:
            run('losetup', '-d', loop)
        if root_hash != metadata['root_sha256']:
            raise ValueError('signed root filesystem hash mismatch')
        # Only now, after signature/board/layout/ABI/content validation, write B/A.
        persist_login()
        STAGED.unlink(missing_ok=True)
        write_ota_root(artifact, state['inactive_root'], metadata['root_sha256'])
        if partition_digest(state['inactive_root'], layout.ROOT_BYTES) != metadata['root_sha256']:
            raise ValueError('inactive root readback mismatch')
        copy_partition(boot_image, 0, layout.BOOT_BYTES, state['inactive_boot'])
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
            installed_boot_hash = contract.tree_hash(boot)
            installed_metadata = dict(metadata, boot_tree_sha256=installed_boot_hash)
            atomic(boot / 'wc-manifest.json', json.dumps(installed_metadata, indent=2) + '\n')
        record = dict(version=metadata['version'], target=state['inactive_set'],
                      board=state['board'], artifact_sha256=contract.sha256(artifact),
                      root_sha256=metadata['root_sha256'], boot_tree_sha256=installed_boot_hash,
                      source_boot_tree_sha256=metadata['boot_tree_sha256'], bootloader_abi=contract.BOOT_ABI)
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
    wc_eeprom_guard.require_clear()
    state = boot_state()
    staged = json.loads(STAGED.read_text())
    if state['active_set'] != state['default_set'] or state['is_tryboot']:
        raise ValueError('a trial is already active')
    if staged.get('target') != state['inactive_set'] or staged.get('board') != state['board']:
        raise ValueError('staged update does not match this device/slot')
    with mounted(state['inactive_boot'], 'vfat') as boot:
        metadata = contract.load_manifest(boot / 'wc-manifest.json', board=state['board'])
        if metadata['version'] != staged.get('version') or metadata['root_sha256'] != staged.get('root_sha256'):
            raise ValueError('staged root metadata changed')
        if contract.tree_hash(boot) != staged.get('boot_tree_sha256'):
            raise ValueError('staged boot files changed')
    reboot_mode = pi_reboot_mode() if state['board'] != 'nanopi-zero2' else None
    if check:
        print('Trial preflight passed')
        return
    persist_login()
    if state['board'] == 'nanopi-zero2':
        write_environment(state, dict(wc_trial=state['inactive_set'], upgrade_available='1', bootcount='0', bootlimit='1'))
        run('sync')
        run('/usr/sbin/reboot')
    else:
        write_pi_selection(state, state['default_set'], state['inactive_set'])
        run('sync')
        run('/usr/sbin/reboot', reboot_mode)


def commit():
    wc_eeprom_guard.require_clear()
    state = boot_state()
    staged = json.loads(STAGED.read_text())
    if not state['is_tryboot'] or state['active_set'] == state['default_set']:
        raise ValueError('not running an uncommitted trial')
    if staged.get('target') != state['active_set'] or staged.get('board') != state['board']:
        raise ValueError('running trial does not match the staged update')
    if state['board'] == 'nanopi-zero2':
        write_environment(state, dict(wc_committed=state['active_set'], upgrade_available='0', bootcount='0'))
    else:
        write_pi_selection(state, state['active_set'], state['inactive_set'])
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


def main():
    if os.geteuid() != 0:
        raise ValueError('root required')
    name = Path(sys.argv[0]).name
    args = sys.argv[1:]
    if name == 'boot-info':
        state = boot_state()
        if args == ['--inactive-release']:
            with mounted(state['inactive_root'], 'ext4') as root:
                print((root / 'etc/wlan-commander-release').read_text(), end='')
        elif args in ([], ['--json']):
            print(json.dumps(state, indent=2))
        else:
            raise ValueError('unsupported boot-info arguments')
        return
    with open('/run/lock/wc-ab.lock', 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if name == 'update-alternate-partition' and len(args) == 1:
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
        print(f'wc-ab: {error}', file=sys.stderr)
        sys.exit(1)
