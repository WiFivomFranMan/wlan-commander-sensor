#!/usr/bin/env python3
"""Package reserve calculations and protection of the boot/kernel transaction."""
import io
from pathlib import Path
import sys
import tarfile
import unittest
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'packaging/unified/runtime'))
import wc_package_storage as assets


class Process:
    def __init__(self, path):
        self.stdout = io.BytesIO()
        with tarfile.open(fileobj=self.stdout, mode='w') as out:
            entry = tarfile.TarInfo(path); entry.size = 5
            out.addfile(entry, io.BytesIO(b'hello'))
        self.stdout.seek(0)
    def wait(self): return 0
    def poll(self): return 0


class PackageSpace(unittest.TestCase):
    def test_root_and_data_reserves_are_independent(self):
        assets.require_space(assets.ROOT_RESERVE+10, assets.DATA_RESERVE+20, 10, 20)
        for root, data in ((assets.ROOT_RESERVE+9, assets.DATA_RESERVE+20),
                           (assets.ROOT_RESERVE+10, assets.DATA_RESERVE+19)):
            with self.assertRaises(ValueError): assets.require_space(root, data, 10, 20)

    def test_large_package_assets_charge_data_not_root(self):
        with patch.object(assets.subprocess, 'Popen', return_value=Process('./usr/lib/chromium/chromium')):
            self.assertEqual(assets.package_bytes(['example.deb']), (0, 8192))
        with patch.object(assets.subprocess, 'Popen', return_value=Process('./usr/bin/tailscale')):
            self.assertEqual(assets.package_bytes(['tailscale.deb']), (8192, 0))

    def test_kernel_and_boot_files_are_refused_before_unpack(self):
        for path in ('./boot/Image', './usr/lib/modules/example/module.ko', './lib/modules/example/module.ko', '../etc/passwd'):
            with patch.object(assets.subprocess, 'Popen', return_value=Process(path)):
                with self.assertRaises(ValueError): assets.package_bytes(['unsafe.deb'])

    def test_files_of_the_image_firmware_are_refused_before_unpack(self):
        # Debian's firmware-iwlwifi ships the BE200 .pnvm that wc-firmware owns: dpkg
        # would stop half way with "trying to overwrite". Refuse before unpacking.
        import tempfile
        with tempfile.TemporaryDirectory() as info:
            Path(info, 'wc-firmware.list').write_text('/.\n/lib/firmware\n/lib/firmware/brcm/brcmfmac43455-sdio.bin\n'
                                                     '/usr/lib/firmware/iwlwifi-gl-c0-fm-c0.pnvm\n')
            Path(info, 'wc-kernel-7.3.list').write_text('/usr/lib/modules/7.3.0+/modules.dep\n')
            Path(info, 'iw.list').write_text('/usr/sbin/iw\n')
            owned = assets.image_files(info)
        self.assertEqual(owned['/usr/lib/firmware/brcm/brcmfmac43455-sdio.bin'], 'wc-firmware')
        self.assertNotIn('/usr/sbin/iw', owned)
        for path in ('./usr/lib/firmware/iwlwifi-gl-c0-fm-c0.pnvm', './lib/firmware/iwlwifi-gl-c0-fm-c0.pnvm',
                     './usr/lib/firmware/brcm/brcmfmac43455-sdio.bin'):
            with self.subTest(path=path), patch.object(assets.subprocess, 'Popen', return_value=Process(path)):
                with self.assertRaisesRegex(ValueError, 'which wc-firmware owns'):
                    assets.package_bytes(['firmware-iwlwifi.deb'], owned)
        with patch.object(assets.subprocess, 'Popen', return_value=Process('./usr/lib/firmware/iwlwifi-so-a0-gf-a0-89.ucode')):
            assets.package_bytes(['firmware-iwlwifi.deb'], owned)      # a file nobody owns is fine

    def test_every_board_binds_the_package_assets(self):
        # Only wc-kiosk pulled usr-lib-chromium.mount in, so on headless boards check()
        # refused every dpkg run ("Package assets are not mounted").
        unit = (Path(__file__).resolve().parents[1]/'packaging/unified/runtime/wc-package-storage.service').read_text()
        self.assertIn('Wants=usr-lib-chromium.mount', unit.splitlines())
        for name, mount in assets.UNITS.items():
            self.assertIn('Wants=' + mount, unit.splitlines(), name)

    def test_board_cache_override_is_left_to_the_board(self):
        def show(what):
            return patch.object(assets.subprocess, 'check_output', return_value=what + '\n')
        with show('/data/wc-kiosk-browser/current'):
            self.assertTrue(assets.board_managed('chromium'))
        with show('/data/package-storage/current/chromium'):
            self.assertFalse(assets.board_managed('chromium'))
        with show(''):
            self.assertFalse(assets.board_managed('chromium'))
        with patch.object(assets.subprocess, 'check_output', side_effect=FileNotFoundError()):
            self.assertFalse(assets.board_managed('chromium'))

    def test_read_only_board_cache_refuses_with_the_board_reason(self):
        def output(args, **_):
            if args[0] == 'systemctl':
                return '/data/wc-kiosk-browser/current\n'
            target = args[3]
            return target + '\n' if args[-1] == 'TARGET' else ('ro,nodev' if target == assets.ASSETS['chromium'] else 'rw,nodev')
        with patch.object(assets, 'booted', return_value=True), \
             patch.object(assets.os.path, 'ismount', return_value=True), \
             patch.object(assets.subprocess, 'check_output', side_effect=output):
            with self.assertRaisesRegex(ValueError, 'own read-only cache'):
                assets.check()

    def test_collection_keeps_only_active_and_rollback_generations(self):
        import json, tempfile
        a, b = '77637632-05', '77637632-06'
        g = lambda n: format(n, 'x').rjust(64, '0')
        with tempfile.TemporaryDirectory() as temp, patch.object(assets, 'BASE', Path(temp)):
            base = Path(temp)
            def slot(part, n, sequence, bundle):
                directory = base/f'{part}-{g(n)}'
                (directory/'chromium').mkdir(parents=True)
                (directory/assets.GENERATION).write_text(json.dumps(dict(sequence=sequence, bundles={'chromium': bundle})))
                (base/'factory').mkdir(exist_ok=True)
                (base/'factory'/f'{bundle}.squashfs').write_bytes(b'x')
                return directory.name
            old_a = slot(a, 1, 1, g(101))
            old_b = slot(b, 2, 2, g(102))
            rollback_b = slot(b, 3, 3, g(103))
            active = f'{a}-{g(4)}'
            (base/'factory'/'.copy-interrupted').write_bytes(b'x')
            removed = assets.collect(active, [g(104)])
            kept = sorted(p.name for p in base.iterdir() if p.name != 'factory')
            self.assertEqual(kept, [rollback_b])
            self.assertIn(old_a, removed); self.assertIn(old_b, removed)
            self.assertEqual(sorted(p.name for p in (base/'factory').iterdir()), [f'{g(103)}.squashfs'])
            # Repeating the collection is a no-op: nothing else is reachable.
            self.assertEqual(assets.collect(active, [g(104)]), [])

    def test_collection_keeps_unordered_generations_of_another_partition(self):
        import tempfile
        g = lambda n: format(n, 'x').rjust(64, '0')
        with tempfile.TemporaryDirectory() as temp, patch.object(assets, 'BASE', Path(temp)):
            base = Path(temp)
            for n in (1, 2):  # no generation records: never guess which one is the rollback
                (base/f'77637632-06-{g(n)}').mkdir()
            assets.collect(f'77637632-05-{g(3)}', [])
            self.assertEqual(len(list(base.iterdir())), 2)

    def test_offline_builders_are_not_held_to_device_checks(self):
        with patch.object(assets, 'booted', return_value=False), \
             patch.object(assets.os.path, 'ismount', return_value=False):
            assets.check(['grafana.deb'])
        with patch.object(assets, 'booted', return_value=True), \
             patch.object(assets.os.path, 'ismount', return_value=False), \
             patch.object(assets.subprocess, 'check_output', return_value='tshark\n'):
            with self.assertRaisesRegex(ValueError, 'DATA is not mounted'):
                assets.check(['tshark.deb'])

    def test_grafana_is_refused_as_the_monitoring_add_on_even_with_space(self):
        with patch.object(assets, 'booted', return_value=True), \
             patch.object(assets.subprocess, 'check_output', return_value='grafana\n'), \
             patch.object(assets.shutil, 'disk_usage', return_value=type('U', (), {'free': 1 << 40})()):
            with self.assertRaisesRegex(ValueError, 'monitoring add-on'):
                assets.check(['grafana_13.2.4_arm64.deb'])

    def test_filtered_paths_are_not_counted(self):
        cases = {'./usr/share/doc/tshark/changelog.Debian.gz': (0, 0), './usr/share/locale/de/LC_MESSAGES/x.mo': (0, 0),
                 './usr/share/man/man1/tshark.1.gz': (0, 0), './usr/share/doc/tshark/copyright': (8192, 0),
                 './usr/share/locale/locale.alias': (8192, 0)}
        for path, expected in cases.items():
            with patch.object(assets.subprocess, 'Popen', return_value=Process(path)):
                self.assertEqual(assets.package_bytes(['example.deb']), expected, path)
        config = assets.dpkg_filter_config()
        self.assertIn('path-exclude=/usr/share/doc/*\npath-include=/usr/share/doc/*/copyright\n', config)

    def test_installed_documentation_is_pruned_to_the_filters(self):
        import tempfile
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'packaging/unified'))
        import package_storage_runtime
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            files = ['/usr/share/doc/tshark/copyright', '/usr/share/doc/tshark/NEWS.gz', '/usr/share/man/man1/tshark.1.gz',
                     '/usr/share/locale/de/LC_MESSAGES/wireshark.mo', '/usr/share/locale/en_GB/LC_MESSAGES/x.mo',
                     '/usr/bin/tshark']
            for name in files:
                path = root/name.lstrip('/'); path.parent.mkdir(parents=True, exist_ok=True); path.write_text('x')
            (root/'usr/share/doc/wc-radius-toolkit').mkdir(parents=True)
            (root/'usr/share/doc/wc-radius-toolkit/build.json').write_text('{}')  # not dpkg-owned, a receipt
            info = root/'var/lib/dpkg/info'; info.mkdir(parents=True)
            (info/'tshark.list').write_text('\n'.join(['/usr/share/doc/tshark', *files]) + '\n')
            self.assertEqual(package_storage_runtime.prune_excluded(root), 3)
            remaining = sorted('/' + str(p.relative_to(root)) for p in root.rglob('*') if p.is_file() and 'dpkg' not in p.parts)
            self.assertEqual(remaining, ['/usr/bin/tshark', '/usr/share/doc/tshark/copyright',
                                         '/usr/share/doc/wc-radius-toolkit/build.json',
                                         '/usr/share/locale/en_GB/LC_MESSAGES/x.mo'])


if __name__ == '__main__': unittest.main()
