#!/usr/bin/env python3
import copy
import importlib.util
from pathlib import Path
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location('contract', Path(__file__).resolve().parents[1] / 'packaging/unified/contract.py')
c = importlib.util.module_from_spec(spec)
spec.loader.exec_module(c)


class ContractTests(unittest.TestCase):
    def setUp(self):
        self.value = c.manifest('2.0.0', c.KERNEL, 'a' * 64, 'b' * 64)

    def test_all_supported_boards(self):
        for board in c.BOARDS:
            self.assertEqual(c.validate_manifest(self.value, board=board), self.value)

    def test_unknown_and_unconfirmed_cm4_rejected(self):
        for compat, product in [([], None), (['raspberrypi,4-compute-module'], '13')]:
            with self.assertRaises(ValueError):
                c.board_from_identity(compat, product)
        self.assertEqual(c.board_from_identity(['raspberrypi,4-compute-module'], '14'), 'wlanpi-go')

    def test_generic_cm4_carrier(self):
        # A CM4 on the Raspberry Pi IO board (no Go MCU, no Pro gauge) on the neutral tree.
        cm4 = ['raspberrypi,4-compute-module', 'brcm,bcm2711']
        self.assertEqual(c.board_from_identity(cm4), 'raspberry-pi-cm4')
        self.assertEqual(c.board_from_identity(cm4, carrier=''), 'raspberry-pi-cm4')
        self.assertIn('raspberry-pi-cm4', c.BOARDS)
        self.assertEqual(c.validate_manifest(self.value, board='raspberry-pi-cm4'), self.value)
        # A personalized Go or Pro whose identity stops answering is refused, not demoted.
        for carrier in ('wlanpi-go', 'wlanpi-pro', 'something-else'):
            with self.assertRaises(ValueError):
                c.board_from_identity(cm4, carrier=carrier)
        # An unknown MCU product is still refused.
        with self.assertRaises(ValueError):
            c.board_from_identity(cm4, '13')
        # A 2.1.43 artifact (added_boards without the CM4) cannot target one.
        old = copy.deepcopy(self.value)
        del old['later_boards']
        c.validate_manifest(old, board='radxa-cubie-a7z')
        with self.assertRaises(ValueError):
            c.validate_manifest(old, board='raspberry-pi-cm4')

    def test_units_already_in_the_field_accept_this_manifest(self):
        # The running unit validates an update with its OWN contract. Load the
        # 2.1.42 and 2.1.43 validators verbatim and check every board they know.
        import importlib.util
        for version in ('2.1.42', '2.1.43'):
            spec = importlib.util.spec_from_file_location(f'contract_{version}', HERE / f'fixtures/updaters/contract-{version}.py')
            old = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(old)
            for board in old.BOARDS:
                with self.subTest(version=version, board=board):
                    self.assertEqual(old.validate_manifest(copy.deepcopy(self.value), board=board), self.value)

    def test_later_boards_tolerates_names_from_the_future(self):
        future = copy.deepcopy(self.value)
        future['later_boards'] = ['raspberry-pi-cm4', 'some-future-board']
        c.validate_manifest(future, board='raspberry-pi-cm4')
        with self.assertRaises(ValueError):
            c.validate_manifest(future, board='some-future-board')
        for bad in ('raspberry-pi-cm4', ['Bad Name'], ['x', 'x'], [1]):
            future['later_boards'] = bad
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                c.validate_manifest(future)

    def test_pro_requires_live_gauge_and_conflicts_fail_closed(self):
        cm4 = ['raspberrypi,4-compute-module']
        self.assertEqual(c.board_from_identity(cm4, pro_gauge=True), 'wlanpi-pro')
        for product, gauge in [('14', True), (None, 'true')]:
            with self.assertRaises(ValueError):
                c.board_from_identity(cm4, product, gauge)
        with self.assertRaises(ValueError):
            c.board_from_identity([], pro_gauge=True)

    def test_pi4_is_not_a_cm4_carrier(self):
        self.assertEqual(c.board_from_identity(['raspberrypi,4-model-b', 'brcm,bcm2711']), 'raspberry-pi-4')
        with self.assertRaises(ValueError):
            c.board_from_identity(['brcm,bcm2711'])

    def test_legacy_artifact_cannot_target_pi4(self):
        old = copy.deepcopy(self.value)
        old['supported_boards'] = list(c.LEGACY_BOARDS)
        c.validate_manifest(old, board='nanopi-zero2')
        with self.assertRaises(ValueError):
            c.validate_manifest(old, board='raspberry-pi-4')

    def test_cubie_a7z_identity(self):
        self.assertEqual(c.board_from_identity(['radxa,cubie-a7z', 'allwinner,sun60i-a733']), 'radxa-cubie-a7z')
        with self.assertRaises(ValueError):
            c.board_from_identity(['allwinner,sun60i-a733'])

    def test_cubie_a7s_identity_and_later_boards_gate(self):
        self.assertEqual(c.board_from_identity(['radxa,cubie-a7s', 'allwinner,sun60i-a733']), 'radxa-cubie-a7s')
        self.assertIn('radxa-cubie-a7s', c.BOARDS)
        self.assertEqual(c.validate_manifest(self.value, board='radxa-cubie-a7s'), self.value)
        pre_a7s = copy.deepcopy(self.value)
        pre_a7s['later_boards'] = ['raspberry-pi-cm4']
        c.validate_manifest(pre_a7s, board='raspberry-pi-cm4')
        c.validate_manifest(pre_a7s, board='radxa-cubie-a7z')
        with self.assertRaises(ValueError):
            c.validate_manifest(pre_a7s, board='radxa-cubie-a7s')

    def test_dragon_q8b_identity_and_later_boards_gate(self):
        self.assertEqual(c.board_from_identity(['radxa,dragon-q8b', 'qcom,sc8280xp']), 'radxa-dragon-q8b')
        with self.assertRaises(ValueError):
            c.board_from_identity(['lenovo,thinkpad-x13s', 'qcom,sc8280xp'])
        self.assertEqual(c.validate_manifest(self.value, board='radxa-dragon-q8b'), self.value)
        earlier = copy.deepcopy(self.value)
        earlier['later_boards'] = ['raspberry-pi-cm4', 'radxa-cubie-a7s']
        c.validate_manifest(earlier, board='radxa-cubie-a7s')
        with self.assertRaises(ValueError):
            c.validate_manifest(earlier, board='radxa-dragon-q8b')

    def test_field_validators_still_see_their_exact_board_list(self):
        # Every validator already in the field compares supported_boards with
        # this exact list (or LEGACY_BOARDS); any change refuses the update.
        self.assertEqual(self.value['supported_boards'],
                         ['wlanpi-go', 'raspberry-pi-5', 'nanopi-zero2', 'wlanpi-pro', 'raspberry-pi-4'])
        self.assertEqual(self.value['added_boards'], ['radxa-cubie-a7z'])
        self.assertEqual(self.value['later_boards'],
                         ['raspberry-pi-cm4', 'radxa-cubie-a7s', 'radxa-dragon-q8b'])
        self.assertEqual(c.validate_manifest(self.value, board='radxa-cubie-a7z'), self.value)

    def test_artifact_without_added_boards_cannot_target_the_a7z(self):
        old = copy.deepcopy(self.value)
        del old['added_boards']
        c.validate_manifest(old, board='raspberry-pi-4')
        with self.assertRaises(ValueError):
            c.validate_manifest(old, board='radxa-cubie-a7z')

    def test_unknown_or_reordered_added_boards_rejected(self):
        for added in (['radxa-cubie-a7z', 'unknown'], ['unknown'], 'radxa-cubie-a7z', ['nanopi-zero2']):
            altered = copy.deepcopy(self.value)
            altered['added_boards'] = added
            with self.subTest(added=added), self.assertRaises(ValueError):
                c.validate_manifest(altered)

    def test_boot_disks(self):
        self.assertEqual(c.boot_disk('radxa-cubie-a7z'), (r'(/dev/sd[a-z])([56])', 4096))
        for board in c.BOARDS:
            if board != 'radxa-cubie-a7z':
                self.assertEqual(c.boot_disk(board), (r'(/dev/mmcblk[0-9]+)p([56])', 512))
        self.assertEqual(set(c.UBOOT_BOARDS), {'nanopi-zero2', 'radxa-cubie-a7z', 'radxa-cubie-a7s',
                                                'radxa-dragon-q8b'})

    def test_old_layout_and_bootloader_rejected(self):
        for kwargs in [dict(layout='v1'), dict(bootloader_abi='old'), dict(board='unknown')]:
            with self.assertRaises(ValueError):
                c.validate_manifest(self.value, **kwargs)

    def test_incompatible_signed_metadata_rejected(self):
        changes = dict(schema=True, product='other', version='1.0.99', layout='v1',
                       bootloader_abi='old', architecture='armhf', page_size=16384,
                       kernel_release='6.12', supported_boards=['raspberry-pi-5'],
                       root_sha256='../root', boot_tree_sha256='0')
        for key, value in changes.items():
            with self.subTest(key=key):
                altered = copy.deepcopy(self.value)
                altered[key] = value
                with self.assertRaises(ValueError):
                    c.validate_manifest(altered)

    def test_a_card_that_was_open_on_a_computer_keeps_its_hash(self):
        # It refused a prepared update, and Raspberry Pi firmware maintenance for good.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'overlays').mkdir()
            (root / 'config.txt').write_bytes(b'x')
            original = c.tree_hash(root)
            for name in ('.fseventsd/fseventsd-uuid', '._config.txt', 'overlays/._a.dtbo', 'overlays/.DS_Store',
                         '.Spotlight-V100/Store-V2/x', 'System Volume Information/WPSettings.dat'):
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                (root / name).write_bytes(b'y')
                self.assertEqual(c.tree_hash(root), original, name)
            for name in ('evil.dtb', 'overlays/.fseventsd', '.hidden'):
                (root / name).write_bytes(b'y')
                self.assertNotEqual(c.tree_hash(root), original, name)
                (root / name).unlink()

    def test_tree_hash_binds_names_bytes_and_rejects_links(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'kernel').write_bytes(b'kernel')
            original = c.tree_hash(root)
            (root / 'kernel').rename(root / 'other')
            self.assertNotEqual(c.tree_hash(root), original)
            (root / 'other').unlink()
            (root / 'kernel').symlink_to('/etc/passwd')
            with self.assertRaises(ValueError):
                c.tree_hash(root)


if __name__ == '__main__':
    unittest.main()
