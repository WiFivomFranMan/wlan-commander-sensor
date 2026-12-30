#!/usr/bin/env python3
from pathlib import Path
import sys
import unittest
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'packaging/unified/runtime'))
import wc_capabilities as caps


class Capabilities(unittest.TestCase):
    def test_phy_modes_and_regulatory_restrictions(self):
        parsed = caps.parse_phy('''Wiphy phy0
\tSupported interface modes:
\t\t * managed
\t\t * AP
\t\t * monitor
\tBand 1:
\t\tFrequencies:
\t\t\t* 2412 MHz [1] (20.0 dBm)
\t\t\t* 5260 MHz [52] (20.0 dBm) (no IR, radar detection)
\t\t\t* 5945 MHz [189] (disabled)
''')
        self.assertEqual(parsed['modes'], ['managed', 'AP', 'monitor'])
        self.assertTrue(parsed['frequencies'][1]['no_ir'])
        self.assertTrue(parsed['frequencies'][1]['radar'])
        self.assertTrue(parsed['frequencies'][2]['disabled'])

    def catalog(self, leases=(), verified=True, installed=True):
        radios = [dict(resource='phy0', modes=['AP', 'monitor'], verified=True),
                  dict(resource='phy1', modes=['monitor'], verified=True)]
        return {t['id']: t for t in caps.catalog(radios, leases, lambda _: installed, verified)}

    def test_current_iw_decimal_mhz_retains_channels_and_restrictions(self):
        parsed = caps.parse_phy('* 2412.0 MHz [1] (22.0 dBm)\n'
                                '* 5260.0 MHz [52] (no IR, radar detection)\n')
        self.assertEqual([f['mhz'] for f in parsed['frequencies']], [2412, 5260])
        self.assertEqual(parsed['frequencies'][1]['channel'], 52)
        self.assertTrue(parsed['frequencies'][1]['no_ir'])
        self.assertTrue(parsed['frequencies'][1]['radar'])

    def test_busy_radio_does_not_hide_independent_radio(self):
        result = self.catalog([dict(resources=['phy0'], owner='Phone capture')])
        self.assertFalse(result['profiler']['available'])
        self.assertEqual(result['profiler']['busy'][0]['owners'], ['Phone capture'])
        self.assertTrue(result['kismet']['available'])
        self.assertEqual(result['kismet']['free_radios'], ['phy1'])
        self.assertFalse(result['scanner']['available'])

    def test_unknown_hardware_and_missing_binaries_fail_closed(self):
        for result in (self.catalog(verified=False), self.catalog(installed=False),
                       self.catalog([dict(resources=['maintenance'], owner='Update')])):
            self.assertTrue(all(not t['available'] for t in result.values()))


if __name__ == '__main__':
    unittest.main()
