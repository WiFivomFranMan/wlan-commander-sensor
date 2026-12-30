#!/usr/bin/env python3
import sys
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'packaging/unified/runtime'))
import wc_network_info as info

class NetworkInfoTests(unittest.TestCase):
    def test_protocol_and_interface_boundaries(self):
        sample = '''lldp.eth0.via=LLDP
lldp.eth0.chassis.name=Office Switch 1
lldp.eth0.port.descr=2.5GigabitEthernet1/1/4
lldp.eth0.vlan.vlan-id=80
lldp.eth0.via=CDP
lldp.eth0.chassis.name=CDP switch
lldp.wlan0.via=LLDP
lldp.wlan0.chassis.name=must not appear
lldp.eth1.via=LLDP
lldp.eth1.chassis.name=disconnected
'''
        result = info.neighbors(sample, ['eth0'])
        self.assertIn('VLAN: 80', result['LLDP'])
        self.assertIn('Name: CDP switch', result['CDP'])
        self.assertNotIn('CDP switch', str(result['LLDP']))
        self.assertNotIn('must not appear', str(result))
        self.assertNotIn('disconnected', str(result))

    def test_refresh_failure_clears_stale_peer_with_private_files(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            net = root / 'net'; net.mkdir()
            output = root / 'runtime'; output.mkdir()
            (output / 'lldpneigh.txt').write_text('old switch')
            with patch.object(info.subprocess, 'run', side_effect=OSError('lldpd stopped')):
                info.refresh(output, net)
            self.assertEqual((output / 'lldpneigh.txt').read_text(), 'No neighbour\n')
            self.assertEqual((output / 'lldpneigh.txt').stat().st_mode & 0o777, 0o600)

    def test_usb_management_and_radios_are_excluded(self):
        with tempfile.TemporaryDirectory() as temp:
            net = Path(temp)
            for name in ('eth0', 'eno1', 'usb0', 'wlan0', 'eth2'):
                (net / name).mkdir(); (net / name / 'carrier').write_text('1')
            (net / 'eth2/phy80211').mkdir()
            self.assertEqual(info.wired_interfaces(net), ['eth0', 'eno1'])

if __name__ == '__main__': unittest.main()
