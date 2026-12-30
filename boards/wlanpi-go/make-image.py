#!/usr/bin/env python3
"""Make a smaller sensor image for a WLAN Pi Go with 8 GB, out of a published update file. Read README.md in this folder first.

    sudo python3 make-image.py wlan-commander-sensor-VERSION-ota.img.xz go.img

A community build: not tried on a real Go. It needs Linux, 12 GB of room, and: python3 openssl xz-utils e2fsprogs dosfstools mtools fdisk rsync.
The signature (the file with .sig at its end) must lie beside the update file. It only reads these two and only writes the new file.
It never touches a disk or a card, and no program out of the image runs on your computer.
"""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import types

MIB = 1024 * 1024
REPO = Path(__file__).resolve().parents[2]
KEY = REPO / 'vendor/wlanpiplus/source-codes/kali-arm/bsp/keys/trusted/01-release-2026.pub'
# The sizes, in MiB. Together with 1 GB for data they end at 6963 MiB; the smallest "8 GB" memory we planned for has 7168.
BOOT, ROOT, DATA = 128, 2816, 1024
# What a Go without a screen can do without. Take something else if you need these.
LEAVE_OUT = ['/usr/share/wc-kiosk/chromium.squashfs',              # the browser for a screen on the sensor
             '/usr/share/wc-recovery/*',                           # recovery for cards with the normal layout
             '/usr/share/wc-c5/c5-all-in-one-source.tar.xz',       # source of the ESP32-C5 firmware: whoever passes the image on must offer it
             '/usr/lib/firmware/qcom/*']                           # for other processors, not for Wi-Fi cards

# The same sizes in the sensor's own program for the layout: what stands there, and what it becomes.
SIZES = [('ROOT_BYTES = 4608 * MIB', f'ROOT_BYTES = {ROOT} * MIB'), ('ROOT_CAP = 8192 * MIB', f'ROOT_CAP = {ROOT} * MIB'),
         ('BOOT_BYTES = 512 * MIB', f'BOOT_BYTES = {BOOT} * MIB'), ("4096 * MIB, '83', 'WCDATA'", f"{DATA} * MIB, '83', 'WCDATA'")]

NO_BROWSER = [("ASSETS = {'chromium': '/usr/lib/chromium'}", 'ASSETS = {}'), ("UNITS = {'chromium': 'usr-lib-chromium.mount'}", 'UNITS = {}')]


def run(*command, **options):
    return subprocess.run([str(x) for x in command], check=True, **options)


def changed(name, text, pairs):
    for old, new in pairs:
        if text.count(old) != 1:
            sys.exit(f'{name} is not what this program knows: {old!r}. The image is newer; look at the file and change this program.')
        text = text.replace(old, new)
    return text


def inside(root, name):
    """A path in the new system. A link in the image must not lead this program, which runs as root, to a file of your computer."""
    path = root / name
    if not path.parent.resolve().is_relative_to(root.resolve()):
        sys.exit(f'{name} leads out of the image: stop')
    return path


def change(root, name, *pairs):
    path = inside(root, name)
    if path.is_symlink() or not path.is_file():
        sys.exit(f'{name} is not a normal file in the image: stop')
    path.write_text(changed(name, path.read_text(), pairs))


def ours(name, *pairs):
    """A program of the sensor, taken from this repository and never from the image."""
    module = types.ModuleType(name)
    sys.modules[name] = module
    exec(compile(changed(name, (REPO / f'packaging/unified/{name}.py').read_text(), pairs), name, 'exec'), module.__dict__)
    return module


def new_file(path, size):
    with open(path, 'xb') as f:
        f.truncate(size)


def copy_into(source, image, offset):
    with open(source, 'rb') as s, open(image, 'r+b') as d:
        d.seek(offset)
        while block := s.read(4 * MIB):
            d.seek(len(block), 1) if not any(block) else d.write(block)


def fat(path, size, label, serial, files):
    new_file(path, size)
    run('mkfs.vfat', '-F', '16' if size < 32 * MIB else '32', '-i', serial, '-n', label, path, stdout=subprocess.DEVNULL)
    if files:
        run('mcopy', '-i', path, '-s', *files, '::/')


def main():
    if len(sys.argv) != 3 or sys.platform != 'linux' or os.geteuid():
        sys.exit(__doc__)
    source, target = Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve()
    if target.exists():
        sys.exit(f'{target} exists already')
    signature = source.with_name(source.name + '.sig')
    if not signature.is_file():
        sys.exit(f'{signature.name} is missing. Download it from the same release and put it beside the update file.')
    if subprocess.run(['openssl', 'dgst', '-sha256', '-verify', KEY, '-signature', signature, source], stdout=subprocess.DEVNULL).returncode:
        sys.exit('The signature does not fit: this is not the published file, or it is damaged. Nothing was unpacked.')
    layout, contract = ours('layout', *SIZES), ours('contract')
    with tempfile.TemporaryDirectory(prefix='go-', dir=target.parent) as folder:
        work = Path(folder)
        old, root, boot = work / 'old', work / 'root', work / 'boot'
        old.mkdir(), root.mkdir(), boot.mkdir()
        print('unpacking'), sys.stdout.flush()
        with open(work / 'ota.img', 'wb') as f:
            run('xz', '-dc', source, stdout=f)
        parts = json.loads(run('sfdisk', '--json', work / 'ota.img', capture_output=True).stdout)['partitiontable']['partitions']
        run('mcopy', '-i', f'{work}/ota.img@@{parts[0]["start"] * 512}', '-s', '::/*', boot, stdout=subprocess.DEVNULL)
        new_file(work / 'root.ext4', ROOT * MIB)
        run('mkfs.ext4', '-q', '-F', '-L', 'WCROOT', '-m', '0', '-U', '77637632-0000-4000-8000-000000000001', work / 'root.ext4')
        mounted = []
        try:
            run('mount', '-o', f'ro,loop,noload,nodev,nosuid,noexec,offset={parts[1]["start"] * 512},sizelimit={parts[1]["size"] * 512}', work / 'ota.img', old); mounted.append(old)
            run('mount', '-o', 'loop,nodev,nosuid,noexec', work / 'root.ext4', root); mounted.append(root)
            print('copying the system'), sys.stdout.flush()
            run('rsync', '-aHAX', '--numeric-ids', *('--exclude=' + x for x in LEAVE_OUT), f'{old}/', f'{root}/')
            code = 'usr/local/lib/wc-unified/'
            change(root, code + 'layout.py', *SIZES)
            change(root, code + 'wc_package_storage.py', *NO_BROWSER)
            for name in ('layout', 'wc_package_storage'):
                for stale in inside(root, code + '__pycache__/x').parent.glob(name + '.*'):
                    stale.unlink()
            # Our updates are made for the normal layout. This sensor must not load them: a new version is a new image.
            for unit in ('wc-update.service', 'wc-kiosk.service', 'usr-lib-chromium.mount'):
                link = inside(root, 'etc/systemd/system/' + unit)
                if link.exists() or link.is_symlink():
                    link.unlink()
                link.symlink_to('/dev/null')
            note = inside(root, 'etc/wlan-commander-community-build')
            note.unlink(missing_ok=True)
            note.write_text('Made with boards/wlanpi-go/make-image.py. Not built, tested or supported by WLAN Commander.\n')
            free = shutil.disk_usage(root).free // MIB
            print(f'the system has {free} MiB free')
            if free < 400:
                sys.exit('too little room for the system: leave more out, or make ROOT bigger')
        finally:
            left = [str(x) for x in reversed(mounted) if subprocess.run(['umount', x]).returncode]
            if left:                                                                    # the clean-up must not run through a mounted folder
                print('Still mounted: ' + ' '.join(left) + '. Take it off with umount, then delete the folder.', file=sys.stderr, flush=True)
                os._exit(1)
        run('e2fsck', '-fn', work / 'root.ext4', stdout=subprocess.DEVNULL)
        version = contract.release_of(contract.load_manifest(boot / 'wc-manifest.json'))
        for name in ('wc-base-index.json.gz', 'wc-base-manifest.json.gz'):          # they describe the normal image
            (boot / name).unlink(missing_ok=True)
        (boot / 'wc-storage.json').unlink(missing_ok=True)
        digest = hashlib.file_digest(open(work / 'root.ext4', 'rb'), 'sha256').hexdigest()
        (boot / 'wc-manifest.json').write_text(json.dumps(contract.manifest(version, contract.KERNEL, digest, contract.tree_hash(boot)), indent=2) + '\n')
        (work / 'autoboot.txt').write_text('[all]\ntryboot_a_b=1\nboot_partition=2\n[tryboot]\nboot_partition=3\n')
        fat(work / 'p1', 16 * MIB, 'CONFIGFS', '77630001', [work / 'autoboot.txt'])
        fat(work / 'p2', BOOT * MIB, 'BOOT1FS', '77630002', sorted(boot.iterdir()))
        fat(work / 'p3', BOOT * MIB, 'BOOT2FS', '77630003', [])
        new_file(work / 'p7', DATA * MIB)
        run('mkfs.ext4', '-q', '-F', '-L', 'WCDATA', '-m', '0', work / 'p7')
        print('putting it together'), sys.stdout.flush()
        image = work / 'image'
        places = {p.number: p for p in layout.partitions()}
        new_file(image, places[7].end)
        run('sfdisk', '-q', image, input=layout.sfdisk(contract.DISK_ID).encode())
        for number, name in ((1, 'p1'), (2, 'p2'), (3, 'p3'), (5, 'root.ext4'), (7, 'p7')):         # the second system half (6) stays empty
            copy_into(work / name, image, places[number].start)
        table = json.loads(run('sfdisk', '--json', image, capture_output=True).stdout)
        contract.validate_partition_table(table, str(image))                                           # the sensor's own check
        os.replace(image, target)
    print(f'{target}: {target.stat().st_size} bytes, sensor {version}, community build')


if __name__ == '__main__':
    main()
