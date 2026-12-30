#!/usr/bin/env python3
"""Prevent loader/environment collisions and images that overrun small media."""
import importlib.util
import pathlib
import sys
import unittest

spec = importlib.util.spec_from_file_location('layout', pathlib.Path(__file__).parents[1] / 'packaging/unified/layout.py')
layout = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = layout
spec.loader.exec_module(layout)


class LayoutTests(unittest.TestCase):
    def test_fits_nominal_16gb(self):
        required = layout.validate_media(16_000_000_000)
        self.assertLess(required, 16_000_000_000)
        self.assertEqual(layout.validate_media(required), required)
        with self.assertRaises(ValueError):
            layout.validate_media(required - 512)

    def test_ebr_gaps_and_extended_container(self):
        p = layout.partitions()
        self.assertEqual(p[0].start, 32 * layout.MIB)
        self.assertEqual(p[3].start, p[2].end)
        self.assertEqual(p[3].end, p[6].end)
        for prev, current in zip([p[2], p[4], p[5]], p[4:]):
            self.assertEqual(current.start - prev.end, layout.MIB)
        self.assertEqual(p[6].size, 4096 * layout.MIB)

    def test_raw_bootloader_and_redundant_environment(self):
        regions = layout.validate_raw({'idbloader': 311296, 'uboot': 1318912})
        self.assertEqual(len(regions), 5)
        for blobs in ({'idbloader': 8 * layout.MIB, 'uboot': 1318912},
                      {'idbloader': 311296, 'uboot': 9 * layout.MIB},
                      {'idbloader': 311296, 'uboot': 1318912, 'trust': 5 * layout.MIB},
                      {'idbloader': 0, 'uboot': 1318912}, {'uboot': 1318912}):
            with self.subTest(blobs=blobs), self.assertRaises(ValueError):
                layout.validate_raw(blobs)

    def test_root_headroom(self):
        maximum = layout.ROOT_BYTES - layout.MIN_ROOT_FREE
        layout.validate_root(maximum)
        with self.assertRaises(ValueError):
            layout.validate_root(maximum + 1)

    def test_table_uses_fixed_slot_numbers(self):
        lines = layout.sfdisk('ab012345').splitlines()[5:]
        self.assertEqual(len(lines), 7)
        self.assertIn('bootable', lines[1])
        self.assertIn('type=0f', lines[3])
        for bad in ('00000000', 'ab012345\n', '../disk', 'AB012345'):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                layout.sfdisk(bad)


if __name__ == '__main__':
    unittest.main()
