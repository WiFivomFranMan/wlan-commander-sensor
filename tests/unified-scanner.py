#!/usr/bin/env python3
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'packaging/unified/runtime'))
import wc_scan


class ScanRestoration(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.net = root / 'net'
        self.net.mkdir()
        for name, phy, up in [('wlan0', 'phy0', True), ('mon0', 'phy0', False), ('wlan1', 'phy1', True)]:
            (root / phy).mkdir(exist_ok=True)
            interface = self.net / name
            interface.mkdir()
            (interface / 'phy80211').symlink_to(root / phy)
            (interface / 'flags').write_text('0x1' if up else '0x0')
        self.lease = dict(pid=os.getpid(), resources=['phy0'])

    def tearDown(self):
        self.temp.cleanup()

    def test_no_ownership_means_no_interface_changes(self):
        with patch.object(wc_scan.wc_resources, 'call', return_value=[]), patch.object(wc_scan, 'run') as run:
            with self.assertRaisesRegex(ValueError, 'own its radio'):
                with wc_scan.managed_interface('wlan0', self.net):
                    self.fail('must not enter')
            run.assert_not_called()

    def test_scan_failure_restores_original_up_state_and_leaves_other_radio_alone(self):
        with patch.object(wc_scan.wc_resources, 'call', return_value=[self.lease]), patch.object(wc_scan, 'run') as run:
            with self.assertRaisesRegex(RuntimeError, 'scan failed'):
                with wc_scan.managed_interface('wlan0', self.net) as interface:
                    self.assertTrue(interface.startswith('wcscan'))
                    raise RuntimeError('scan failed')
            calls = [call.args for call in run.call_args_list]
            self.assertEqual(calls[-2:], [('iw', 'dev', interface, 'del'), ('ip', 'link', 'set', 'wlan0', 'up')])
            self.assertFalse(any('wlan1' in call or 'mon0' in call for call in calls))

    def test_failed_creation_still_restores_radio(self):
        def fail_create(*args):
            if 'add' in args:
                raise OSError('driver rejected interface')
        with patch.object(wc_scan.wc_resources, 'call', return_value=[self.lease]), \
                patch.object(wc_scan, 'run', side_effect=fail_create) as run:
            with self.assertRaisesRegex(OSError, 'driver rejected'):
                with wc_scan.managed_interface('wlan0', self.net):
                    self.fail('must not enter')
            self.assertEqual(run.call_args.args, ('ip', 'link', 'set', 'wlan0', 'up'))


if __name__ == '__main__':
    unittest.main()
