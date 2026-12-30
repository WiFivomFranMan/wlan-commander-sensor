#!/usr/bin/env python3
"""Year numbers (27.1.4) on sensors that only know 2.x.y, and the stable and beta lines.

`fixtures/updaters/` holds contract.py of released versions, byte for byte: the program on an
installed sensor that decides whether it takes an update. Their wc-update is taken from the git
tags where those are at hand (an exported source tree has none).
"""
import copy
import hashlib
import importlib.util
from importlib.machinery import SourceFileLoader
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / 'packaging/unified'
UPDATER = 'vendor/wlanpiplus/source-codes/kali-arm/bsp/scripts/wc-update'
OLD = ROOT / 'tests/fixtures/updaters'
RELEASED = ('2.1.42', '2.1.43', '2.1.50', '2.1.51', '2.1.54', '2.1.60', '2.1.61', '2.1.62')
sys.path[:0] = [str(BASE), str(BASE / 'image-builder')]
import contract as c  # noqa: E402
import wc_config_bundle as bundle  # noqa: E402


def load(name, path):
    spec = importlib.util.spec_from_loader(name, SourceFileLoader(name, str(path)))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def image(version):
    return c.manifest(version, c.KERNEL, 'a' * 64, 'b' * 64)


def entry(version, channel):
    return dict(version=version, channel=channel, sha256='0' * 64,
                download_url=f'https://example.invalid/wlan-commander-sensor-{version}-ota.img.xz')


class Numbers(unittest.TestCase):
    def test_labels(self):
        for release, label in (('2.1.62', '2.1.62'), ('27.1.0', '2.2701.0'), ('27.1.4', '2.2701.4'), ('27.3.12', '2.2703.12'), ('28.1.0', '2.2801.0')):
            self.assertEqual(c.label(release), label)
            self.assertEqual(c.release_of(image(release)), release)
        # A label rises with its release, and every year is above every 2.x.
        order = ['2.1.62', '2.2.0', '27.1.0', '27.1.10', '27.2.0', '27.12.0', '28.1.0']
        labels = [tuple(map(int, c.label(r).split('.'))) for r in order]
        self.assertEqual(labels, sorted(labels))

    def test_what_is_no_release_is_refused(self):
        for bad in ('1.0.13', '3.0.0', '26.1.0', '27.0.1', '27.100.0', '27.01.0', '27.1', '27.1.0-beta', '2.2701.0', 'v27.1.0', '27.1.0\n', '2026.12.23', '', None, 27):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                image(bad)

    def test_a_label_that_does_not_belong_to_its_release_is_refused(self):
        for change in (dict(release='27.1.1'), dict(release='27.2.0'), dict(release='2.1.62'), dict(version='2.1.62'), dict(release=None), dict(release=27)):
            with self.subTest(change=change), self.assertRaises(ValueError):
                c.validate_manifest({**image('27.1.0'), **change})
        # A year label without its release would be shown to the owner as 2.2701.0.
        bare = image('27.1.0')
        del bare['release']
        with self.assertRaises(ValueError):
            c.validate_manifest(bare)

    def test_an_image_of_2_x_is_described_as_before(self):
        self.assertNotIn('release', image('2.1.63'))
        self.assertEqual(image('2.1.63')['version'], '2.1.63')

    def test_a_card_prepared_for_a_year_release_is_accepted(self):
        for release, good in (('2.1.62', True), ('27.1.0', True), ('27.1.0-x', False), ('26.1.0', False), ('../27.1.0', False)):
            self.assertEqual(bool(bundle.RELEASE.fullmatch(release)), good, release)


class SensorsInTheField(unittest.TestCase):
    """The programs of released sensors, unchanged."""
    def test_every_released_contract_takes_a_year_image_for_each_of_its_boards(self):
        for version in RELEASED:
            old = load('contract_' + version.replace('.', '_'), OLD / f'contract-{version}.py')
            for release in ('27.1.0', '27.1.1', '27.2.0', '28.3.40'):
                for board in old.BOARDS:
                    with self.subTest(version=version, release=release, board=board):
                        value = image(release)
                        self.assertEqual(old.validate_manifest(copy.deepcopy(value), board=board), value)
            # Without the label it would have been refused: the reason for all this.
            with self.subTest(version=version), self.assertRaisesRegex(ValueError, 'invalid v2 release version'):
                old.validate_manifest({**image('27.1.0'), 'version': '27.1.0'})

    def test_the_released_contracts_are_the_published_ones(self):
        known = json.loads((OLD / 'sha256.json').read_text())
        self.assertEqual({v: hashlib.sha256((OLD / f'contract-{v}.py').read_bytes()).hexdigest() for v in RELEASED}, known)

    def test_released_updaters_are_offered_the_stable_version_only_under_the_word_beta(self):
        tags = 0
        for version in RELEASED:
            got = subprocess.run(['git', '-C', str(ROOT), 'show', f'unified-v{version}:{UPDATER}'], capture_output=True)
            if got.returncode:
                continue
            tags += 1
            with self.subTest(version=version), tempfile.TemporaryDirectory() as folder:
                script = Path(folder) / 'updater.py'
                script.write_bytes(got.stdout)
                old = load('updater_' + version.replace('.', '_'), script)
                (Path(folder) / 'etc').mkdir()
                (Path(folder) / 'etc/wlan-commander-release').write_text(f'WC_PRODUCT=wlan-commander-sensor\nWC_VERSION={version}\n')
                env = old.Env(root=folder, environ={'WC_UPDATE_CHANNEL': 'beta'})      # what install-runtime.py wrote then
                lists = {'wlan-commander-sensor': entry('27.1.4', 'beta'), 'wlan-commander-sensor-beta': entry('27.2.0', 'beta')}
                found = old.check(env, catalogue=lists)
                self.assertEqual((found['comparison'], found['latest']), ('update_available', '27.1.4'))
                self.assertTrue(old.downgrade_guard(env, version, '27.1.4')[0])
                self.assertEqual(old.filename_version('wlan-commander-sensor-27.1.4-ota.img.xz'), '27.1.4')
                lists['wlan-commander-sensor']['channel'] = 'stable'
                self.assertEqual(old.check(env, catalogue=lists)['comparison'], 'unknown')
        if not tags:
            self.skipTest('no release tags in this source tree')


class Lines(unittest.TestCase):
    """The stable and the beta line in this version's updater."""
    def setUp(self):
        self.wc = load('wc_update_now', ROOT / UPDATER)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        (self.root / 'etc').mkdir()
        self.image('27.1.0', 'stable')
        self.lists = {'wlan-commander-sensor': entry('27.1.4', 'beta'), 'wlan-commander-sensor-beta': entry('27.2.0', 'beta')}

    def image(self, version, line):
        (self.root / 'etc/wlan-commander-release').write_text(f'WC_PRODUCT=wlan-commander-sensor\nWC_VERSION={version}\nWC_CHANNEL={line}\n')

    def env(self, **settings):
        return self.wc.Env(root=self.root, environ=settings)

    def choose(self, line):
        path = self.env().state_dir / 'line.json'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({'line': line}))

    def look(self, **settings):
        found = self.wc.check(self.env(**settings), catalogue=self.lists)
        return found['comparison'], found['latest']

    def test_a_stable_sensor_never_sees_a_beta(self):
        self.assertEqual(self.look(), ('update_available', '27.1.4'))
        # Not even with the setting that every image up to 2.1.62 had, in a file its owner edited.
        self.assertEqual(self.look(WC_UPDATE_CHANNEL='beta'), ('update_available', '27.1.4'))
        self.image('27.1.4', 'stable')
        self.assertEqual(self.look(), ('up_to_date', '27.1.4'))

    def test_a_beta_sensor_gets_the_higher_of_both(self):
        self.choose('beta')
        self.assertEqual(self.look(), ('update_available', '27.2.0'))
        self.lists['wlan-commander-sensor-beta'] = entry('27.1.3', 'beta')
        self.assertEqual(self.look(), ('update_available', '27.1.4'))
        del self.lists['wlan-commander-sensor-beta']
        self.assertEqual(self.look(), ('update_available', '27.1.4'))
        for broken in ('27.2', None, [], {'version': 'soon'}, {'version': None}, {}):
            self.lists['wlan-commander-sensor-beta'] = broken
            with self.subTest(broken=broken):
                self.assertEqual(self.look(), ('update_available', '27.1.4'))
        self.lists = {'wlan-commander-sensor-beta': entry('27.2.0', 'beta')}
        self.assertEqual(self.look(), ('update_available', '27.2.0'))

    def test_the_choice_then_the_setting_then_the_image_decide(self):
        self.assertEqual(self.wc.update_line(self.env()), 'stable')
        self.image('27.2.0', 'beta')
        self.assertEqual(self.wc.update_line(self.env()), 'beta')
        self.assertEqual(self.wc.update_line(self.env(WC_UPDATE_LINE='stable')), 'stable')
        self.choose('beta')
        self.assertEqual(self.wc.update_line(self.env(WC_UPDATE_LINE='stable')), 'beta')
        self.choose('newest')
        self.assertEqual(self.wc.update_line(self.env(WC_UPDATE_LINE='any')), 'beta')
        (self.root / 'etc/wlan-commander-release').write_text('WC_PRODUCT=wlan-commander-sensor\nWC_VERSION=27.1.0\n')
        (self.env().state_dir / 'line.json').write_text('[]')
        self.assertEqual(self.wc.update_line(self.env()), 'stable')

    def test_from_beta_back_to_stable_nothing_older_is_offered(self):
        self.image('27.2.0', 'beta')
        self.choose('stable')
        self.assertEqual(self.look(), ('newer', '27.1.4'))
        self.lists['wlan-commander-sensor'] = entry('27.2.6', 'beta')
        self.assertEqual(self.look(), ('update_available', '27.2.6'))


if __name__ == '__main__':
    unittest.main()
