#!/usr/bin/env python3
"""Binary framing, sweep coverage and bounded USB inventory contracts."""
from pathlib import Path
import sys
import unittest
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'packaging/unified/runtime'))
from wc_usb_spectrum import NxtParser, Sweeps, bounded_frame

def message(raw, start=2400, end=2410):
    return f'resp(id=0,scan=SUCCESS,size={len(raw)},freq={start}-{end},band=2,channel=1,saturation=0,ant=internal,fft=['.encode() + raw + b']fft_end)'

class Protocol(unittest.TestCase):
    def test_declared_length_not_binary_delimiters(self):
        raw = b'resp(\n]fft_end)'
        value = NxtParser().feed(message(raw))[0]
        self.assertEqual(len(value['samples']), len(raw))
        self.assertEqual(value['samples'][0], -95 + ord('r') * .5)

    def test_every_fragment_boundary_and_back_to_back_frames(self):
        blob = message(bytes([0, 150, 255]))
        for cut in range(len(blob) + 1):
            parser = NxtParser()
            values = parser.feed(blob[:cut]) + parser.feed(blob[cut:] + blob)
            self.assertEqual(len(values), 2, cut)
            self.assertEqual(values[0]['samples'], [-95, -20, -20])

    def test_truncated_frame_waits(self):
        self.assertEqual(NxtParser().feed(message(b'abc')[:-1]), [])

    def test_bad_terminator_and_declared_overflow(self):
        for blob in (message(b'abc')[:-1] + b'!', message(b'abc').replace(b'size=3', b'size=32769')):
            with self.assertRaises(ValueError): NxtParser().feed(blob)

    def test_header_and_receive_buffers_are_bounded(self):
        with self.assertRaises(ValueError): NxtParser().feed(b'resp(' + b'x' * 4096)
        with self.assertRaises(ValueError): NxtParser().feed(b'x' * 131073)

    def test_invalid_frequency_and_failed_scan(self):
        for blob in (message(b'abc', 2410, 2400), b'resp(scan=ERROR)'):
            with self.assertRaises(ValueError): NxtParser().feed(blob)

    def test_frequency_wrap_emits_sweep_with_actual_gaps(self):
        parser, sweep = NxtParser(), Sweeps()
        first = parser.feed(message(b'abc', 2400, 2410))[0]
        upper = parser.feed(message(b'def', 2420, 2430))[0]
        self.assertIsNone(sweep.push(first))
        self.assertIsNone(sweep.push(upper))
        value = sweep.push(first)
        self.assertEqual(value['start_mhz'], 2400)
        self.assertEqual(value['step_mhz'], 5)
        self.assertEqual(value['samples'][3], None)
        self.assertEqual(value['missing_bins'], 1)
        self.assertEqual(value['units'], 'dBm')

    def test_display_buckets_preserve_gaps_and_frequency_centers(self):
        data = bounded_frame(dict(samples=[1, 2, None, 4, 5], start_mhz=2400., step_mhz=.1), 2)
        self.assertEqual(data['samples'], [None])
        self.assertEqual(data['start_mhz'], 2400.1)
        self.assertAlmostEqual(data['step_mhz'], .3)
        self.assertEqual(data['omitted_tail_bins'], 2)

    def test_short_sweep_preserves_learned_axis_as_unmeasured(self):
        parser, sweep = NxtParser(), Sweeps()
        first = parser.feed(message(b'abc', 2400, 2410))[0]
        upper = parser.feed(message(b'def', 2420, 2430))[0]
        sweep.push(first); sweep.push(upper); sweep.push(first)
        result = sweep.push(first)
        self.assertEqual(len(result['samples']), 7)
        self.assertEqual(result['samples'][3:], [None] * 4)

if __name__ == '__main__': unittest.main()
