#!/usr/bin/env python3
"""Capacity boundaries, preserved boot geometry and explicit migration refusal."""
from pathlib import Path
import sys
import unittest
sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'packaging/unified'))
import storage_plan as policy
import layout


class Capacity(unittest.TestCase):
    def test_upgraded_go_and_large_cards_get_capped_equal_roots(self):
        for capacity in (31_268_536_320, 32_000_000_000, 64_000_000_000):
            value = policy.plan(capacity)
            self.assertEqual(value['root_bytes'], 8*policy.GIB)
            self.assertEqual(value['partitions'][4]['size'], value['partitions'][5]['size'])
            self.assertEqual(value['partitions'][6]['start'] + value['partitions'][6]['size'], capacity)
            self.assertFalse(value['migration_supported'])

    def test_stock_8gb_go_cannot_fit_current_unified_layout(self):
        # Stock Go is 8 GB eMMC/1 GB RAM; the measured 32 GB unit is upgraded.
        # Refuse rather than shrink slots or discard DATA to manufacture a fit.
        for capacity in (7_800_000_000, 8_000_000_000, 8*policy.GIB):
            with self.assertRaisesRegex(ValueError, 'do not fit'):
                policy.plan(capacity)

    def test_nominal_16gb_keeps_existing_root_size(self):
        value = policy.plan(16_000_000_000)
        self.assertEqual(value['root_bytes'], layout.ROOT_BYTES)
        self.assertFalse(value['enlargement_available'])

    def test_data_is_reserved_and_excess_data_refused(self):
        value = policy.plan(32_000_000_000, data_used_bytes=15*policy.GIB, staging_bytes=policy.GIB)
        self.assertGreaterEqual(value['data_bytes'], value['data_required_bytes'])
        self.assertLess(value['root_bytes'], policy.ROOT_CAP)
        with self.assertRaises(ValueError):
            policy.plan(32_000_000_000, data_used_bytes=30*policy.GIB)

    def test_boot_offsets_and_reserved_area_never_move(self):
        for size in (16_000_000_000, 31_268_536_320, 64_000_000_000):
            value = policy.plan(size)
            for actual, expected in zip(value['partitions'][:3], layout.partitions()[:3]):
                self.assertEqual(actual['start'], expected.start)
                self.assertEqual(actual['size'], expected.size)
            self.assertEqual(value['partitions'][3]['start'], layout.partitions()[3].start)

    def test_airwire_never_receives_pi_root_geometry(self):
        value = policy.plan(4_000_000_000, layout_id='airwire-stock-ab-v1')
        self.assertIsNone(value['partitions'])
        self.assertFalse(value['migration_supported'])
        self.assertFalse(value['enlargement_available'])
        self.assertEqual(value['runtime_limit_bytes'], 600*policy.MIB)
        self.assertEqual(value['runtime_stage_reserve_bytes'], 256*policy.MIB)
        with self.assertRaises(ValueError): policy.plan(64_000_000_000, layout_id='unknown')

    def test_alignment_invalid_input_and_no_automatic_shrink(self):
        for size in (True, -1, 16_000_000_001, 8_000_000_000):
            with self.assertRaises(ValueError): policy.plan(size)
        self.assertEqual(policy.plan(64_000_000_000, current_root_bytes=10*policy.GIB)['root_bytes'], 10*policy.GIB)


if __name__ == '__main__': unittest.main()
