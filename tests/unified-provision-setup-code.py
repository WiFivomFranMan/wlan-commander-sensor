#!/usr/bin/env python3
"""Offline tests for recording a per-card setup code during flashing."""
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


source = Path(__file__).resolve().parents[1] / 'packaging/unified/provision-setup-code.py'
spec = importlib.util.spec_from_file_location('provision_setup_code', source)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def inspect(*args):
    if args[0] == 'findmnt':
        return '/dev/sdz1'
    if args[0] == 'blkid':
        return 'CONFIGFS'
    raise AssertionError(args)


class ProvisionTests(unittest.TestCase):
    def test_records_code_off_card_and_refuses_reuse(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            mount = root / 'card'
            mount.mkdir()
            record = root / 'private.json'
            self.assertEqual(module.provision(mount, record, inspect=inspect,
                                              secret=lambda: 'A' * 26), '/dev/sdz1')
            self.assertEqual(json.loads(record.read_text())['code'], 'A' * 26)
            self.assertEqual((mount / 'WC-SEED.TXT').read_text(),
                             'WLAN Commander setup seed\nCode: ' + 'A' * 26 + '\n')
            self.assertEqual(record.stat().st_mode & 0o777, 0o600)
            with self.assertRaisesRegex(ValueError, 'already has'):
                module.provision(mount, record, inspect=inspect)

    def test_rejects_wrong_partition_and_on_card_record(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            mount = root / 'card'
            mount.mkdir()
            with self.assertRaisesRegex(ValueError, 'off the card'):
                module.provision(mount, mount / 'record.json', inspect=inspect)
            def wrong_label(*args):
                return '/dev/sdz1' if args[0] == 'findmnt' else 'BOOT1FS'
            with self.assertRaisesRegex(ValueError, 'not a mounted CONFIGFS'):
                module.provision(mount, root / 'record.json', inspect=wrong_label)
            self.assertFalse((mount / 'WC-SEED.TXT').exists())

    def test_macos_requires_exact_whole_disk(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            mount = root / 'card'
            mount.mkdir()
            with patch.object(module.sys, 'platform', 'darwin'), \
                    patch.object(module, 'macos_volume',
                                 return_value=('/dev/disk16s1', '/dev/disk16')), \
                    patch.object(module, 'macos_parent_disk', return_value='/dev/disk3'):
                with self.assertRaisesRegex(ValueError, 'required on macOS'):
                    module.provision(mount, root / 'record.json')
                with self.assertRaisesRegex(ValueError, 'different whole disk'):
                    module.provision(mount, root / 'record.json', expected_disk='/dev/disk15')
                self.assertEqual(module.provision(mount, root / 'record.json',
                                                  expected_disk='/dev/disk16',
                                                  secret=lambda: 'A' * 26), '/dev/disk16s1')


if __name__ == '__main__':
    unittest.main()
