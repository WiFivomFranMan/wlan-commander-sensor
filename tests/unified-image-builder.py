#!/usr/bin/env python3
"""packaging/unified/image-builder: xz block splice, CONFIGFS writer, bundle schema, and the
sensor's first-boot consumer (runtime/wc_first_config.py).

Synthetic only: a 64 MiB stand-in image, a FAT16 volume made here, and a throwaway RSA
key generated per run. No release key, no real image, no device. Every refusal test
has a passing twin, so a checker that refused everything would fail this suite.
"""
import hashlib
import importlib.util
import io
import json
import lzma
import os
from pathlib import Path
import shutil
import stat
import struct
import subprocess
import sys
import tarfile
import tempfile
import unittest
import unittest.mock

ROOT = Path(__file__).resolve().parents[1]
# WC_IMAGE_BUILDER_DIR lets a mutation run point the suite at a modified copy.
BUILDER_DIR = Path(os.environ.get('WC_IMAGE_BUILDER_DIR', ROOT / 'packaging/unified/image-builder'))
sys.path.insert(0, str(ROOT / 'packaging/unified/runtime'))
sys.path.insert(0, str(BUILDER_DIR))
import fat16  # noqa: E402
import wc_config_bundle as bundle  # noqa: E402
import wc_identity  # noqa: E402
import xz_splice  # noqa: E402

spec = importlib.util.spec_from_file_location('wc_first_config', ROOT / 'packaging/unified/runtime/wc_first_config.py')
first = importlib.util.module_from_spec(spec)
spec.loader.exec_module(first)
CLI = BUILDER_DIR / 'wc-image-builder.py'
MIB = 1024 * 1024
KEY = 'ssh-ed25519 ' + 'A' * 68 + ' owner@laptop'


def make_fat16(label=b'NO NAME    '):
    # A boot-sector label without a root-directory label entry makes fsck.vfat exit 1.
    """A 16 MiB FAT16 like mkfs.vfat makes for CONFIGFS: 2 KiB clusters, 512 root entries."""
    image = bytearray(fat16.SIZE)
    image[0:3] = b'\xeb\x3c\x90'
    image[3:11] = b'mkfs.fat'
    struct.pack_into('<HBHBHHBHHHII', image, 11, 512, 4, 4, 2, 512, 32768, 0xf8, 32, 32, 64, 0, 0)
    image[38] = 0x29
    image[43:54] = label
    image[54:62] = b'FAT16   '
    image[510:512] = b'\x55\xaa'
    for copy in range(2):
        start = 4 * 512 + copy * 32 * 512
        struct.pack_into('<HH', image, start, 0xfff8, 0xffff)
    volume = fat16.Volume(image)
    volume.create('AUTOBOOT.TXT', b'[all]\ntryboot_a_b=1\nboot_partition=2\n')
    return volume.bytes()


def synthetic_image(path):
    """64 MiB: a pseudo-random 'bootloader' head, FAT16 at 32 MiB, varied data after 48 MiB."""
    data = bytearray(64 * MIB)
    seed = hashlib.sha256(b'head').digest()
    for offset in range(0, 2 * MIB, 32):
        seed = hashlib.sha256(seed).digest()
        data[offset:offset + 32] = seed
    data[32 * MIB:48 * MIB] = make_fat16()
    for offset in range(48 * MIB, 64 * MIB, 4096):
        data[offset:offset + 16] = struct.pack('<QQ', offset, offset * 7)
    path.write_bytes(data)
    subprocess.run(['xz', '-k', '-T2', '-3', '--block-size=12MiB', str(path)], check=True)
    return bytes(data)


@unittest.skipUnless(shutil.which('xz'), 'xz is not installed')
class XzSplice(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='wc-xz-'))
        self.raw = synthetic_image(self.tmp / 'base.img')
        self.xz = self.tmp / 'base.img.xz'

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def test_layout_matches_xz_list(self):
        with open(self.xz, 'rb') as stream:
            layout = xz_splice.parse(stream.fileno())
        listed = subprocess.run(['xz', '--robot', '--list', str(self.xz)], capture_output=True, text=True,
                                check=True).stdout
        totals = [line.split('\t') for line in listed.splitlines() if line.startswith('totals')][0]
        self.assertEqual(int(totals[2]), len(layout.blocks))
        self.assertEqual(int(totals[4]), layout.uncompressed_size)
        self.assertEqual([b['uncompressed'] for b in layout.blocks[:5]], [12 * MIB] * 5)

    def test_splice_changes_only_the_patch(self):
        patch = bytes(range(256)) * (16 * MIB // 256)
        receipt = xz_splice.splice(self.xz, self.tmp / 'out.img.xz', 32 * MIB, patch)
        self.assertEqual(receipt['blocks_replaced'], [3, 4])
        out = lzma.decompress((self.tmp / 'out.img.xz').read_bytes())
        expected = self.raw[:32 * MIB] + patch + self.raw[48 * MIB:]
        self.assertEqual(out, expected)
        subprocess.run(['xz', '-t', str(self.tmp / 'out.img.xz')], check=True)
        # Blocks after the patch are byte-identical compressed data.
        with open(self.xz, 'rb') as a, open(self.tmp / 'out.img.xz', 'rb') as b:
            la, lb = xz_splice.parse(a.fileno()), xz_splice.parse(b.fileno())
            for old, new in zip(la.blocks[4:], lb.blocks[3:]):
                self.assertEqual(os.pread(a.fileno(), old['total'], old['offset']),
                                 os.pread(b.fileno(), new['total'], new['offset']))

    def test_patch_spanning_odd_boundaries(self):
        patch = b'\xa5' * 100
        xz_splice.splice(self.xz, self.tmp / 'odd.img.xz', 12 * MIB - 50, patch)
        out = lzma.decompress((self.tmp / 'odd.img.xz').read_bytes())
        self.assertEqual(out[12 * MIB - 50:12 * MIB + 50], patch)
        self.assertEqual(hashlib.sha256(out[:12 * MIB - 50] + out[12 * MIB + 50:]).digest(),
                         hashlib.sha256(self.raw[:12 * MIB - 50] + self.raw[12 * MIB + 50:]).digest())

    def test_refuses_corrupt_index_and_existing_output(self):
        data = bytearray(self.xz.read_bytes())
        data[-20] ^= 0xff
        bad = self.tmp / 'bad.img.xz'
        bad.write_bytes(data)
        with open(bad, 'rb') as stream, self.assertRaisesRegex(xz_splice.XzFormatError, 'index CRC'):
            xz_splice.parse(stream.fileno())
        two = self.tmp / 'two.img.xz'
        two.write_bytes(self.xz.read_bytes() + lzma.compress(b'second stream', format=lzma.FORMAT_XZ))
        with open(two, 'rb') as stream, self.assertRaisesRegex(xz_splice.XzFormatError, 'more than one stream'):
            xz_splice.parse(stream.fileno())
        with self.assertRaisesRegex(xz_splice.XzFormatError, 'outside the image'):
            xz_splice.splice(self.xz, self.tmp / 'past.img.xz', 64 * MIB - 1, b'xx')
        (self.tmp / 'exists.img.xz').write_bytes(b'')
        with self.assertRaises(FileExistsError):
            xz_splice.splice(self.xz, self.tmp / 'exists.img.xz', 32 * MIB, b'x')


class Fat(unittest.TestCase):
    def test_create_read_and_exclusive(self):
        volume = fat16.Volume(make_fat16())
        payload = os.urandom(5000)
        volume.create('WC-CONF.TXT', payload)
        volume.create('wc-wifi.txt', b'WLAN Commander Wi-Fi\nSSID: lab\n')
        again = fat16.Volume(volume.bytes())
        self.assertEqual(again.read('WC-CONF.TXT'), payload)
        self.assertEqual(again.read('wc-wifi.txt'), b'WLAN Commander Wi-Fi\nSSID: lab\n')
        self.assertEqual(again.names(), ['AUTOBOOT.TXT', 'WC-CONF.TXT', 'wc-wifi.txt'])
        with self.assertRaises(fat16.FatError):
            again.create('WC-CONF.TXT', b'again')
        with self.assertRaises(fat16.FatError):
            again.create('Mixed.TXT', b'x')

    @unittest.skipUnless(shutil.which('xz'), 'xz is not installed')
    def test_a_folder_is_told_apart_from_a_file(self):
        # The factory CONFIGFS has EFI/BOOT/BOOTAA64.EFI for boards that start by UEFI.
        volume = fat16.Volume(make_fat16())
        volume.create('EFI', b'entries of the folder')
        offset, _ = volume._find('EFI')
        volume.image[offset + 11] = 0x10
        volume = fat16.Volume(volume.bytes())
        volume.create('WC-CONF.TXT', b'after it')
        self.assertEqual(volume.names(), ['AUTOBOOT.TXT', 'EFI', 'WC-CONF.TXT'])
        self.assertEqual([volume.is_folder(name) for name in (*volume.names(), 'GONE.TXT')],
                         [False, True, False, False])
        with self.assertRaises(fat16.FatError):
            volume.read('EFI')
        image = Path(tempfile.mkdtemp(prefix='wc-folder-'))
        self.addCleanup(shutil.rmtree, image)
        (image / 'x.img').write_bytes(bytes(32 * MIB) + volume.bytes())
        subprocess.run(['xz', '-1', '--block-size=12MiB', str(image / 'x.img')], check=True)
        listing = json.loads(run_cli('inspect', '--image', image / 'x.img.xz').stdout)['files']
        self.assertEqual(listing['EFI'], {'folder': True})
        self.assertEqual(listing['WC-CONF.TXT']['bytes'], 8)

    @unittest.skipUnless(shutil.which('fsck.vfat'), 'dosfstools not installed')
    def test_fsck_accepts_written_volume(self):
        volume = fat16.Volume(make_fat16())
        before = volume.bytes()
        volume.create('WC-CONF.TXT', os.urandom(9000))
        volume.create('wc-wifi.txt', b'WLAN Commander Wi-Fi\nSSID: lab\n')
        for image in (before, volume.bytes()):   # the fixture alone must pass first
            with tempfile.NamedTemporaryFile() as handle:
                handle.write(image)
                handle.flush()
                result = subprocess.run(['fsck.vfat', '-n', handle.name], capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


def conf(**changes):
    value = dict(schema=bundle.SCHEMA, release='2.1.40', boards=['nanopi-zero2', 'raspberry-pi-5'],
                 hostname='survey-01', timezone='Europe/Berlin', regulatory_country='DE',
                 ssh_authorized_keys=[KEY])
    value.update(changes)
    return value


class Schema(unittest.TestCase):
    def test_valid_round_trip(self):
        data = bundle.seal(conf())
        self.assertEqual(bundle.load(data)['hostname'], 'survey-01')
        a7s_data = bundle.seal(conf(boards=['radxa-cubie-a7s']))
        self.assertEqual(bundle.load(a7s_data)['boards'], ['radxa-cubie-a7s'])
        self.assertIn('radxa-cubie-a7s', bundle.MANAGEMENT_WIFI_BOARDS)
        q8b_data = bundle.seal(conf(boards=['radxa-dragon-q8b']))
        self.assertEqual(bundle.load(q8b_data)['boards'], ['radxa-dragon-q8b'])
        self.assertIn('radxa-dragon-q8b', bundle.FACTORY_BOARDS)
        self.assertNotIn('radxa-dragon-q8b', bundle.MANAGEMENT_WIFI_BOARDS)
        bt_data = bundle.seal(conf(disable_onboard_bluetooth=True))
        self.assertTrue(bundle.load(bt_data)['disable_onboard_bluetooth'])

    def test_refusals(self):
        bad = [conf(run='rm -rf /'), conf(hostname='bad_name'), conf(hostname='-x'),
               conf(timezone='../../etc/shadow'), conf(regulatory_country='00'),
               conf(ssh_authorized_keys=['command="x" ' + KEY]), conf(ssh_authorized_keys=['ssh-dss ' + 'A' * 60]),
               conf(boards=['unknown-board']), conf(release='3.0'),
               conf(disable_onboard_bluetooth='yes'),
               conf(packages=[{'name': 'x', 'version': '1', 'sha256': '0' * 64, 'url': 'http://x'}])]
        for value in bad:
            with self.subTest(value=value), self.assertRaises(bundle.BundleError):
                bundle.seal(value)

    def test_integrity_catches_hand_edits(self):
        data = bundle.seal(conf())
        edited = data.replace(b'survey-01', b'survey-02')
        with self.assertRaises(bundle.BundleError):
            bundle.load(edited)

    def test_existing_card_formats(self):
        # Byte-for-byte what wc_identity and wc_management parse today.
        sys.path.insert(0, str(ROOT / 'packaging/unified/runtime'))
        import re
        self.assertRegex(bundle.seed_file('A' * 26).decode(), re.compile(r'WLAN Commander setup seed\nCode: [A-Z2-7]{26}\n'))
        self.assertEqual(bundle.wifi_file('Lab', 'secret-pass'),
                         b'WLAN Commander Wi-Fi\nSSID: Lab\nPassphrase: secret-pass\n')
        with self.assertRaises(bundle.BundleError):
            bundle.wifi_file('quote"d', 'secret-pass')


class Keys:
    def __init__(self, directory):
        self.directory = Path(directory)
        self.private = self.directory / 'test.key'
        self.public_dir = self.directory / 'trusted'
        self.public_dir.mkdir()
        self.public = self.public_dir / '01-test.pub'
        subprocess.run(['openssl', 'genpkey', '-algorithm', 'RSA', '-pkeyopt', 'rsa_keygen_bits:2048',
                        '-out', str(self.private)], check=True, capture_output=True)
        subprocess.run(['openssl', 'pkey', '-in', str(self.private), '-pubout', '-out', str(self.public)],
                       check=True, capture_output=True)

    def sign(self, path):
        subprocess.run(['openssl', 'dgst', '-sha256', '-sign', str(self.private), '-out', str(path) + '.sig',
                        str(path)], check=True)
        return Path(str(path) + '.sig')


def run_cli(*args, check=True):
    return subprocess.run([sys.executable, str(CLI), *map(str, args)], capture_output=True, text=True, check=check)


@unittest.skipUnless(shutil.which('xz'), 'xz is not installed')
class EndToEnd(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='wc-builder-'))
        self.keys = Keys(self.tmp)
        self.raw = synthetic_image(self.tmp / 'base.img')
        self.base = self.tmp / 'base.img.xz'
        self.sig = self.keys.sign(self.base)
        deb = b'!<arch>\nsynthetic test package\n'
        self.deb = self.tmp / 'tool.deb'
        self.deb.write_bytes(deb)
        catalogue = dict(schema=bundle.CATALOGUE_SCHEMA, release='2.1.40', packages=[
            dict(name='wc-test-tool', version='1.0', sha256=hashlib.sha256(deb).hexdigest(), bytes=len(deb),
                 boards=['nanopi-zero2', 'raspberry-pi-5'])])
        self.catalogue = self.tmp / 'catalogue.json'
        self.catalogue.write_bytes(bundle.canonical(catalogue))
        self.catalogue_sig = self.keys.sign(self.catalogue)
        request = dict(release='2.1.40', boards=['nanopi-zero2', 'raspberry-pi-5'], hostname='survey-01',
                       timezone='UTC', regulatory_country='DE', ssh_authorized_keys=[KEY],
                       packages=['wc-test-tool'], setup_code='generate')
        self.request = self.tmp / 'request.json'
        self.request.write_text(json.dumps(request))

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def build(self):
        card = self.tmp / 'card'
        run_cli('bundle', '--request', self.request, '--out-dir', card, '--catalogue', self.catalogue,
                '--catalogue-sig', self.catalogue_sig, '--deb', self.deb, '--code-record', self.tmp / 'code.txt')
        out = self.tmp / 'custom.img.xz'
        run_cli('assemble', '--base', self.base, '--base-sig', self.sig, '--public-key', self.keys.public,
                '--card-dir', card, '--release', '2.1.40', '--out', out, '--receipt', self.tmp / 'receipt.json')
        return card, out

    def test_assembled_image_differs_only_in_configfs(self):
        _, out = self.build()
        report = json.loads(run_cli('verify', '--base', self.base, '--assembled', out,
                                    '--expect-base-raw', hashlib.sha256(self.raw).hexdigest()).stdout)
        self.assertTrue(report['passed'])
        listing = json.loads(run_cli('inspect', '--image', out).stdout)['files']
        self.assertEqual(sorted(listing), ['AUTOBOOT.TXT', 'WC-CONF.TXT', 'WC-PKGS.TAR', 'WC-SEED.TXT'])
        receipt = json.loads((self.tmp / 'receipt.json').read_text())
        self.assertFalse(receipt['output_signed'])
        code = (self.tmp / 'code.txt').read_text().strip()
        self.assertNotIn(code, json.dumps(receipt))

    def test_assemble_refuses_bad_base_signature(self):
        card = self.tmp / 'card'
        run_cli('bundle', '--request', self.request, '--out-dir', card, '--catalogue', self.catalogue,
                '--catalogue-sig', self.catalogue_sig, '--deb', self.deb, '--code-record', self.tmp / 'code.txt')
        (self.tmp / 'other').mkdir()
        other = Keys(self.tmp / 'other')
        result = run_cli('assemble', '--base', self.base, '--base-sig', self.sig, '--public-key', other.public,
                         '--card-dir', card, '--release', '2.1.40', '--out', self.tmp / 'x.img.xz',
                         '--receipt', self.tmp / 'r.json', check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.tmp / 'x.img.xz').exists())

    def sandbox(self, *, pristine=True, board='nanopi-zero2', release='2.1.40'):
        root = self.tmp / 'root'
        (root / 'etc').mkdir(parents=True)
        (root / 'etc/wlan-commander-release').write_text(f'WC_PRODUCT=wlan-commander-sensor\nWC_VERSION={release}\n')
        (root / 'run/wc-board').mkdir(parents=True)
        (root / 'run/wc-board/board').write_text(board + '\n')
        (root / 'data/identity').mkdir(parents=True)
        if pristine:
            (root / 'data/identity/wc-factory-login').touch()
        else:
            (root / 'data/identity/wc-setup.json').write_text('{}')
        (root / 'usr/share/zoneinfo').mkdir(parents=True)
        (root / 'usr/share/zoneinfo/UTC').write_bytes(b'TZif')
        return root

    def card_from_image(self, image):
        """Pull the CONFIGFS files out of the assembled image, as the sensor's mount would see them."""
        volume = fat16.Volume(xz_splice.read_range(image, 32 * MIB, 16 * MIB))
        card = self.tmp / 'mounted'
        card.mkdir()
        for name in volume.names():
            (card / name).write_bytes(volume.read(name))
        return card

    def test_first_boot_applies_and_cleans_card(self):
        _, image = self.build()
        card = self.card_from_image(image)
        root = self.sandbox()
        state = first.unit_state(root, self.keys.public_dir)
        # The catalogue path is built and tested, but 2.1.42 does not switch it on.
        with unittest.mock.patch.object(first, 'PACKAGES_ENABLED', True):
            decision = first.plan(first.read_card_dir(card), state)
        self.assertEqual(decision['status'], 'APPLY', decision.get('reason'))
        # Zeroing is observable through a second link to the same clusters.
        witness = self.tmp / 'witness'
        os.link(card / 'WC-CONF.TXT', witness)
        first.apply(decision, root, card)
        self.assertEqual(witness.read_bytes(), bytes(len(witness.read_bytes())))
        self.assertEqual((root / 'data/settings/hostname').read_text(), 'survey-01\n')
        self.assertEqual((root / 'data/settings/timezone').read_text(), 'UTC\n')
        self.assertIn(KEY, (root / 'data/home/wlanpi/.ssh/authorized_keys').read_text())
        self.assertEqual(oct((root / 'data/home/wlanpi/.ssh/authorized_keys').stat().st_mode & 0o777), '0o600')
        self.assertEqual(len(list((root / 'data/package-cache/first-boot').glob('*.deb'))), 1)
        self.assertFalse((card / 'WC-CONF.TXT').exists())
        self.assertFalse((card / 'WC-PKGS.TAR').exists())
        self.assertTrue((card / 'WC-SEED.TXT').exists(), 'left for wc_identity')
        self.assertEqual(json.loads((card / 'WC-CONF.RES').read_text())['status'], 'APPLY')
        # Nothing outside /data in the sandbox root.
        self.assertEqual(sorted(p.name for p in root.iterdir()), ['data', 'etc', 'run', 'usr'])
        self.assertFalse((root / 'etc/hostname').exists())
        # Second boot: already applied, nothing happens.
        self.assertEqual(first.plan({'WC-CONF.TXT': b'{}'}, first.unit_state(root, self.keys.public_dir))['status'],
                         'IGNORED_NOT_PRISTINE')

    def test_packages_are_refused_in_this_release_and_the_card_is_consumed(self):
        _, image = self.build()
        card = self.card_from_image(image)
        root = self.sandbox()
        decision = first.plan(first.read_card_dir(card), first.unit_state(root, self.keys.public_dir))
        self.assertEqual(decision['status'], 'REFUSED')
        self.assertIn('packages cannot be installed from the card', decision['reason'])
        first.apply(decision, root, card)
        self.assertFalse((root / 'data/settings/hostname').exists(), 'a refusal writes nothing')
        self.assertFalse((root / 'data/identity/wc-first-config.json').exists())
        self.assertFalse((card / 'WC-CONF.TXT').exists())
        self.assertEqual(json.loads((card / 'WC-CONF.RES').read_text())['status'], 'REFUSED')

    def test_settings_are_on_data_before_the_bundle_leaves_the_card(self):
        done = []
        real, unlink = os.fsync, first._zero_and_unlink
        def fsync(descriptor):
            done.append('folder' if stat.S_ISDIR(os.fstat(descriptor).st_mode) else 'file')
            real(descriptor)
        root, card = self.tmp / 'data-first', self.tmp / 'card-first'
        card.mkdir()
        (card / 'WC-CONF.TXT').write_text('{}')
        decision = dict(status='APPLY', bundle_sha256='0' * 64, actions=[
            dict(kind='setting', path='data/settings/timezone', content='Europe/Berlin\n')])
        with unittest.mock.patch.object(first.os, 'fsync', side_effect=fsync), \
                unittest.mock.patch.object(first, '_zero_and_unlink', side_effect=lambda path: (done.append('card'), unlink(path))):
            first.apply(decision, root, card)
        self.assertEqual(done[:5], ['file', 'folder', 'file', 'folder', 'card'])    # the setting, then the record

    def test_settings_only_bundle_applies_without_packages(self):
        conf = bundle.seal(dict(schema=bundle.SCHEMA, release='2.1.40', boards=['raspberry-pi-5'], hostname='lab-pi5',
                                timezone='UTC', regulatory_country='GB', ssh_authorized_keys=[KEY]))
        root = self.sandbox(board='raspberry-pi-5')
        card = self.tmp / 'settings-card'
        card.mkdir()
        (card / 'WC-CONF.TXT').write_bytes(conf)
        decision = first.plan(first.read_card_dir(card), first.unit_state(root, self.keys.public_dir))
        self.assertEqual(decision['status'], 'APPLY', decision.get('reason'))
        calls = []
        etc = self.tmp / 'etc'
        etc.mkdir()
        (etc / 'hosts').write_text('127.0.0.1\tlocalhost\n127.0.1.1\tWC-pi5-abcdef\n')
        real = first.apply_hostname
        with unittest.mock.patch.object(first, 'apply_hostname',
                                        lambda name: real(name, run=lambda argv, **kw: calls.append(argv), etc=etc)):
            first.apply(decision, root, card, live=True)
        self.assertEqual((root / 'data/settings/regdomain.conf').read_text(), 'options cfg80211 ieee80211_regdom=GB\n')
        self.assertEqual((etc / 'hostname').read_text(), 'lab-pi5\n')
        self.assertIn('127.0.1.1\tlab-pi5', (etc / 'hosts').read_text())
        self.assertNotIn('WC-pi5-abcdef', (etc / 'hosts').read_text())
        self.assertEqual(calls, [['hostname', 'lab-pi5']])

    def test_disable_onboard_bluetooth_bundle_and_first_boot(self):
        req = self.tmp / 'bt-request.json'
        req.write_text(json.dumps(dict(release='2.1.40', boards=['raspberry-pi-4', 'raspberry-pi-cm4'])))
        card = self.tmp / 'bt-card'
        run_cli('bundle', '--request', req, '--out-dir', card, '--disable-onboard-bluetooth')
        conf_doc = bundle.load((card / 'WC-CONF.TXT').read_bytes())
        self.assertTrue(conf_doc['disable_onboard_bluetooth'])

        root = self.sandbox(board='raspberry-pi-cm4')
        boot = root / 'boot/firmware'
        boot.mkdir(parents=True)
        (boot / 'config.txt').write_text('[all]\narm_64bit=1\ninclude config-user.txt\n')
        sys.path.insert(0, str(ROOT / 'packaging/unified'))
        import contract
        (boot / 'wc-manifest.json').write_text(json.dumps(
            contract.manifest('2.1.40', contract.KERNEL, 'a' * 64, contract.tree_hash(boot)), indent=2) + '\n')
        decision = first.plan(first.read_card_dir(card), first.unit_state(root, self.keys.public_dir))
        self.assertEqual(decision['status'], 'APPLY', decision.get('reason'))
        first.apply(decision, root, card)
        self.assertEqual((root / 'data/settings/bluetooth-disabled').read_text(), '1\n')
        self.assertEqual((boot / 'config-user.txt').read_text(), 'dtoverlay=disable-bt\n')
        updated_manifest = json.loads((boot / 'wc-manifest.json').read_text())
        self.assertEqual(updated_manifest['boot_tree_sha256'], contract.tree_hash(boot))

    def test_apply_never_writes_outside_data(self):
        root = self.sandbox()
        bad = dict(status='APPLY', bundle_sha256='0' * 64,
                   actions=[dict(kind='setting', path='data/../etc/shadow', content='x\n')])
        with self.assertRaises(first.Refused):
            first.apply(bad, root, self.tmp)
        self.assertFalse((root / 'etc/shadow').exists())

    @unittest.mock.patch.object(first, 'PACKAGES_ENABLED', True)
    def test_first_boot_refusals(self):
        _, image = self.build()
        card = first.read_card_dir(self.card_from_image(image))
        cases = {
            'claimed unit': (dict(pristine=False), None, 'IGNORED_NOT_PRISTINE', 'set up already'),
            'other board': (dict(board='wlanpi-go'), None, 'REFUSED', 'this sensor is wlanpi-go'),
            'other release': (dict(release='2.1.41'), None, 'REFUSED', 'this sensor runs 2.1.41'),
            'catalogue key not pinned': ({}, 'release-only', 'REFUSED', 'signature does not verify'),
        }
        for name, (unit, keys, status, reason) in cases.items():
            with self.subTest(name):
                shutil.rmtree(self.tmp / 'root', ignore_errors=True)
                root = self.sandbox(**unit)
                key_dir = self.keys.public_dir
                if keys == 'release-only':
                    key_dir = ROOT / 'vendor/wlanpiplus/source-codes/kali-arm/bsp/keys/trusted'
                decision = first.plan(card, first.unit_state(root, key_dir))
                self.assertEqual(decision['status'], status, decision)
                self.assertIn(reason, decision['reason'])
                self.assertEqual(decision['actions'], [])
        # Tampered package bytes inside the tar.
        shutil.rmtree(self.tmp / 'root')
        root = self.sandbox()
        tar = io.BytesIO(card['WC-PKGS.TAR'])
        rebuilt = io.BytesIO()
        with tarfile.open(fileobj=tar) as src, tarfile.open(fileobj=rebuilt, mode='w', format=tarfile.USTAR_FORMAT) as dst:
            for member in src.getmembers():
                data = src.extractfile(member).read()
                if member.name.endswith('.deb'):
                    data = data[:-1] + b'X'
                dst.addfile(member, io.BytesIO(data))
        tampered = dict(card, **{'WC-PKGS.TAR': rebuilt.getvalue()})
        decision = first.plan(tampered, first.unit_state(root, self.keys.public_dir))
        self.assertEqual(decision['status'], 'REFUSED')
        self.assertIn('differ from the signed catalogue', decision['reason'])
        # Positive twin of the same sandbox: the untampered card applies.
        self.assertEqual(first.plan(card, first.unit_state(root, self.keys.public_dir))['status'], 'APPLY')


class WhichCard(unittest.TestCase):
    """A USB stick named CONFIGFS can take /dev/disk/by-label/CONFIGFS. The bundle can add an SSH key."""

    def sensor(self, own_card):
        calls = []
        with tempfile.TemporaryDirectory() as directory, \
                unittest.mock.patch.object(wc_identity, 'own_card', return_value=own_card, create=True), \
                unittest.mock.patch.object(first, 'CARD_MOUNT', Path(directory) / 'card'), \
                unittest.mock.patch.object(first, 'plan', return_value=dict(status='NO_BUNDLE', actions=[])) as plan:
            try:
                first.sensor(run=lambda command, **_: calls.append(command))
            except OSError as error:
                return calls, plan.called, error
        return calls, plan.called, None

    def test_only_the_card_this_sensor_runs_from_is_read(self):
        calls, planned, error = self.sensor('/dev/mmcblk0p1')
        self.assertEqual([call[0] for call in calls], ['mount', 'umount'])
        self.assertEqual(calls[0][-2], '/dev/mmcblk0p1')
        self.assertTrue(planned)
        self.assertIsNone(error)

    def test_the_owner_reads_why_the_settings_were_not_used_beside_the_setup_code(self):
        conf = dict(schema='wc-config/1', release='2.1.61', boards=['raspberry-pi-4'], hostname='lab')
        cut_short = bundle.seal(conf)[:-20]
        for card, reason in (({'WC-CONF.TXT': bundle.seal(conf)}, 'they are for raspberry-pi-4, and this sensor is nanopi-zero2'),
                             ({'WC-CONF.TXT': cut_short}, 'the file is damaged or was changed by hand')):
            with self.subTest(reason), tempfile.TemporaryDirectory() as directory:
                refused, folder = Path(directory) / 'run/refused', Path(directory) / 'card'
                state = dict(release='2.1.61', board='nanopi-zero2', pristine=True, already_applied=False, trusted_keys=[],
                             zoneinfo=Path(directory), boot_dir=Path(directory))
                with unittest.mock.patch.object(wc_identity, 'own_card', return_value='/dev/mmcblk0p1'), \
                        unittest.mock.patch.object(wc_identity, 'CONFIG_REFUSED', refused), \
                        unittest.mock.patch.object(first, 'CARD_MOUNT', folder), \
                        unittest.mock.patch.object(first, 'read_card_dir', return_value=card), \
                        unittest.mock.patch.object(first, 'unit_state', return_value=state), \
                        unittest.mock.patch('pwd.getpwnam'), unittest.mock.patch.object(first, 'apply'):
                    self.assertEqual(first.sensor(run=lambda command, **_: None)['status'], 'REFUSED')
                    self.assertIn(reason, wc_identity._refused_settings())
                    refused.unlink()
                    self.assertEqual(wc_identity._refused_settings(), '')

    def test_an_unknown_card_is_not_replaced_by_another_disk(self):
        calls, planned, error = self.sensor(None)
        self.assertEqual((calls, planned), ([], False))
        self.assertIsInstance(error, OSError)


if __name__ == '__main__':
    unittest.main()
