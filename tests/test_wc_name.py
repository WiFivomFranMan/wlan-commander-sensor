#!/usr/bin/env python3
"""The sensor takes its own network name back, and only its own (packaging/unified/runtime/wc_name.py)."""
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'packaging/unified/runtime'))
import wc_name  # noqa: E402

ADDRESSES = ('1: lo    inet 127.0.0.1/8 scope host lo\n'
             '2: eth0    inet 192.0.2.10/24 metric 1024 brd 192.0.2.255 scope global dynamic eth0\n'
             '3: wlan0    inet6 fe80::1c2d:3eff:fe4f:5a6b/64 scope link\n')


class Name(unittest.TestCase):
    def keep(self, announced, ipv4='', ipv6='', refuses=False):
        """What avahi answers -> (what was said, the name that was set)."""
        self.asked = []

        def run(command, **_):
            self.asked.append(command[0])
            text, code = '', 0
            if command[0] == 'busctl':
                text, code = (f's "{announced}"\n', 0) if announced else ('', 1)
            elif command[0] == 'avahi-resolve-host-name':
                text = {'-4': ipv4, '-6': ipv6}[command[1]]
            elif command[0] == 'ip':
                text = ADDRESSES
            elif command[0] == 'avahi-set-host-name':
                self.named, code = command[1], int(refuses)
            return SimpleNamespace(stdout=text, stderr='refused' if code else '', returncode=code)
        self.named = None
        with patch.object(wc_name.subprocess, 'run', side_effect=run):
            return wc_name.keep('WC-pi5-abcdef'), self.named

    def test_the_right_name_costs_one_question(self):
        self.assertEqual(self.keep('WC-pi5-abcdef'), (None, None))
        self.assertEqual(self.asked, ['busctl'])

    def test_a_name_lost_to_nobody_comes_back(self):
        said, named = self.keep('WC-pi5-abcdef-2')
        self.assertEqual(named, 'WC-pi5-abcdef')
        self.assertIn('back', said)
        # An old entry of its own, still remembered by the network, is not another device.
        for answer in (dict(ipv4='WC-pi5-abcdef.local\t192.0.2.10\n'), dict(ipv6='WC-pi5-abcdef.local\tfe80::1c2d:3eff:fe4f:5a6b%wlan0\n')):
            self.assertEqual(self.keep('WC-pi5-abcdef-13', **answer)[1], 'WC-pi5-abcdef')

    def test_another_device_keeps_the_name(self):
        for answer in (dict(ipv4='WC-pi5-abcdef.local\t192.0.2.77\n'), dict(ipv6='WC-pi5-abcdef.local\tfe80::aaaa\n'),
                       dict(ipv4='WC-pi5-abcdef.local\t192.0.2.10\n', ipv6='WC-pi5-abcdef.local\tfe80::aaaa\n')):
            with self.subTest(answer):
                said, named = self.keep('WC-pi5-abcdef-2', **answer)
                self.assertIsNone(named)
                self.assertIn('another device has the name', said)

    def test_names_that_are_not_ours_and_no_avahi_change_nothing(self):
        for announced in (None, 'WC-pi5-abcdef-kitchen', 'my-sensor', 'WC-pi5-abcdefg-2'):
            self.assertEqual(self.keep(announced), (None, None), announced)

    def test_a_refusal_is_said(self):
        self.assertIn('could not be taken back: refused', self.keep('WC-pi5-abcdef-2', refuses=True)[0])

    def test_an_avahi_that_does_not_answer_is_no_failed_service(self):
        # The timer runs during an update's checks, and a service that fails there sends a good version back.
        done = subprocess.run([sys.executable, '-B', ROOT / 'packaging/unified/runtime/wc_name.py'], env={'PATH': '/nonexistent'},
                              capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn('wc-name: ', done.stdout)

    def test_it_is_installed(self):
        install = (ROOT / 'packaging/unified/install-runtime.py').read_text()
        for name in ("'wc_name'", "'wc-name.service'", "'wc-name.timer'"):
            self.assertIn(name, install)


if __name__ == '__main__':
    unittest.main()
