#!/usr/bin/env python3
"""Carrier configuration must never enable the other CM4's GPIO assignments."""
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'packaging/unified'))
import board_profile as profile


class ProfileTests(unittest.TestCase):
    def test_selection_is_serial_and_cm4_scoped(self):
        for board, dtb in profile.TREES.items():
            lines = profile.configuration(board, '1234abcd').splitlines()
            self.assertEqual(lines[1:], ['[cm4]', '[0x1234abcd]', 'device_tree=' + dtb, '[all]'])

    def test_unsafe_configuration_inputs_rejected(self):
        for board, serial in [('unknown', '1234abcd'), ('wlanpi-go', '00000000'),
                              ('wlanpi-pro', '1234abcd\n[all]'), ('wlanpi-pro', '../foo')]:
            with self.assertRaises(ValueError):
                profile.configuration(board, serial)

    def test_instantiated_but_unresponsive_gauge_is_not_pro(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            gauge = root / 'bq27546-0'
            (gauge / 'device/of_node').mkdir(parents=True)
            (gauge / 'device/of_node/compatible').write_bytes(b'ti,bq27546\0')
            self.assertFalse(profile.pro_identity(root))
            for voltage in ('0', '-1', '6000000', 'error'):
                (gauge / 'voltage_now').write_text(voltage)
                self.assertFalse(profile.pro_identity(root))
            (gauge / 'voltage_now').write_text('3987000')
            self.assertTrue(profile.pro_identity(root))
            (gauge / 'device/of_node/compatible').write_bytes(b'other,gauge\0')
            self.assertFalse(profile.pro_identity(root))

    def test_full_serial_uses_firmware_low_32_bits(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'serial-number').write_bytes(b'100000001234ABCD\0')
            self.assertEqual(profile.serial(root), '1234abcd')


if __name__ == '__main__':
    unittest.main()
