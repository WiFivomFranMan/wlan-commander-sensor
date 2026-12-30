"""Install APT-compatible per-slot assets without changing partition geometry."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE/'runtime'))
import wc_package_storage as storage


def prune_excluded(root):
    """Remove packaged files the dpkg path filters now exclude.

    The filters only act on later unpacks; this applies them to what is
    already installed. Only regular files and links listed by dpkg are
    removed, never directories or files dpkg does not own."""
    root = Path(root).resolve()
    removed = 0
    for listing in sorted((root/'var/lib/dpkg/info').glob('*.list')):
        for line in listing.read_text(errors='surrogateescape').splitlines():
            if not line.startswith('/') or not storage.excluded(line):
                continue
            path = root/line.lstrip('/')
            if path.is_symlink() or path.is_file():
                if not path.is_symlink():
                    removed += path.stat().st_size
                path.unlink()
    return removed


def install(root):
    root = Path(root).resolve()
    if root == Path('/') or not (root/'.wc-v2-offline-root').is_file():
        raise ValueError('Marked offline root required')
    # Prepared roots from older builders lack uncompressed-size receipts.
    # Extract into builder scratch, never into the small target root.
    for name in ('chromium',):
        bundle = root/f'usr/share/wc-kiosk/{name}.squashfs'
        receipt = bundle.with_suffix('.json')
        proof = json.loads(receipt.read_text())
        if type(proof.get('unpacked_bytes')) is not int:
            with tempfile.TemporaryDirectory(prefix='wc-asset-size-') as temp:
                directory = Path(temp)/'files'
                subprocess.run(['unsquashfs', '-no-progress', '-processors', '1', '-d', str(directory), str(bundle)], check=True)
                proof['unpacked_bytes'] = sum(p.stat().st_size for p in directory.rglob('*') if p.is_file() and not p.is_symlink())
            receipt.write_text(json.dumps(proof, indent=2) + '\n')
    for source, target, mode in (
        ('wc_package_storage.py', 'usr/local/lib/wc-unified/wc_package_storage.py', 0o644),
        ('wc-package-storage', 'usr/local/sbin/wc-package-storage', 0o755),
        ('wc-package-storage.service', 'etc/systemd/system/wc-package-storage.service', 0o644)):
        destination = root/target
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes((HERE/'runtime'/source).read_bytes())
        destination.chmod(mode)
    files = {
        'etc/apt/apt.conf.d/80wc-storage': '''// Downloads belong on DATA; dpkg state remains with its own root slot.
// Repository indices are not slot state either. On a 4.5 GiB root, lists
// plus the binary caches took 160 MB of ~580 MB free after apt-get update.
Dir::Cache::archives "/data/package-cache/archives/";
Dir::State::lists "/data/package-cache/lists/";
Dir::Cache::pkgcache "";
Dir::Cache::srcpkgcache "";
DPkg::Pre-Invoke { "/usr/local/sbin/wc-package-storage check"; };
DPkg::Pre-Install-Pkgs { "/usr/local/sbin/wc-package-storage check-packages"; };
// Record the owner's packages after each dpkg run so an update carries them.
// It never fails the owner's operation; problems are shown in the console.
DPkg::Post-Invoke { "/usr/local/sbin/wc-userlayer record || true"; };
''',
        'etc/apt/preferences.d/wc-boot': '''Package: linux-image* linux-dtb* linux-u-boot* u-boot* raspberrypi-bootloader raspi-firmware initramfs-tools initramfs-tools-core
Pin: version *
Pin-Priority: -1
''',
        # Firmware and Armbian's board package belong to the image, like the
        # kernel they were qualified with. armbian-firmware owns most of
        # /lib/firmware and dpkg silently replaces unowned files there, and the
        # board package installs system units and hooks. Both change by OTA.
        'etc/apt/preferences.d/wc-firmware': '''Package: armbian-firmware* armbian-bsp-cli-* armbian-bsp-desktop-*
Pin: version *
Pin-Priority: -1
''',
        # Armbian's archive also carries its own builds of Debian packages,
        # with higher versions (bluez 5.82-1.1+rpt2 over Debian's 5.82-1.1), so
        # a plain apt upgrade swapped them in. The image ships and qualifies
        # Debian's; Armbian's archive only fills in what Debian lacks.
        'etc/apt/preferences.d/wc-armbian-origin': '''Package: *
Pin: release o=Armbian
Pin-Priority: 100
''',
        # Grafana is the monitoring add-on. Repository installs are pinned
        # out; a local .deb is refused by check-packages.
        'etc/apt/preferences.d/wc-ota-only': '''Package: grafana
Pin: version *
Pin-Priority: -1
''',
        'etc/dpkg/dpkg.cfg.d/wc-path-filters': storage.dpkg_filter_config(),
        'usr/lib/tmpfiles.d/wc-package-cache.conf': '''d /data/package-cache 0755 root root -
d /data/package-cache/archives 0755 root root -
d /data/package-cache/archives/partial 0700 _apt root -
d /data/package-cache/lists 0755 root root -
d /data/package-cache/lists/partial 0700 _apt root -
''',
    }
    for name, value in files.items():
        destination = root/name
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(value)
        destination.chmod(0o644)
    subprocess.run(['chroot', str(root), 'systemctl', 'enable', 'wc-package-storage.service'], check=True)
    print('Pruned', prune_excluded(root), 'bytes of excluded documentation and translations')
