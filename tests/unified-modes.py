#!/usr/bin/env python3
from pathlib import Path
import sys
import unittest
import tempfile
import json
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'packaging/unified/runtime'))
import wc_mode_plan as modes
import wc_modes
import wc_resources


class ModePlans(unittest.TestCase):
    def test_management_interface_is_never_reconfigured(self):
        for spec in [dict(mode='bridge', ethernet='eth0', tethers=['usb0']),
                     dict(mode='server', ethernet='usb0'),
                     dict(mode='hotspot', interface='usb0', passphrase='testing123')]:
            with self.assertRaisesRegex(ValueError, 'management'):
                modes.plan(spec)

    def test_bridge_has_only_selected_ports_and_no_address_or_dhcp(self):
        plan = modes.plan(dict(mode='bridge', ethernet='eth0', tethers=['eth1', 'usb1']))
        text = '\n'.join(plan['network_files'].values())
        self.assertNotIn('usb0', text)
        self.assertNotIn('DHCP=yes', text)
        self.assertNotIn('Address=', text)
        self.assertEqual(set(plan['affected']), {'eth0', 'eth1', 'usb1', 'wcbr0'})
        self.assertTrue(plan['persistent'])

    def test_server_wired_only_is_nonpersistent(self):
        plan = modes.plan(dict(mode='server', ethernet='eth0'))
        self.assertFalse(plan['persistent'])
        self.assertIsNone(plan['hostapd'])
        self.assertTrue(plan['tftp'])
        self.assertIn('Address=172.16.42.1/24', plan['network_files']['05-wc-mode-eth0.network'])

    def test_console_never_selects_carrier_mcu_and_config_cannot_be_injected(self):
        spec = dict(mode='wconsole', interface='wlan0', passphrase='testing123', serial='/dev/ttyAMA0')
        with self.assertRaisesRegex(ValueError, 'carrier'):
            modes.plan(spec)
        spec['serial'] = '/dev/ttyUSB0'
        spec['ssid'] = 'quoted\nssid'
        plan = modes.plan(spec)
        self.assertIn('ssid2=' + spec['ssid'].encode().hex(), plan['hostapd'])
        self.assertNotIn('ssid=quoted', plan['hostapd'])
        spec['passphrase'] = 'testing123\ninterface=usb0'
        with self.assertRaisesRegex(ValueError, 'passphrase'):
            modes.plan(spec)

    def test_console_preserves_documented_usb_and_cisco_ports(self):
        config = modes.console_config(dict(device='/dev/ttyUSB0', baud=9600), '172.16.43.1')
        self.assertIn('172.16.43.1,9601', config)
        self.assertIn('172.16.43.1,11528', config)
        self.assertIn('172.16.43.1,2008', config)
        self.assertIn('serialdev,/dev/ttyUSB7,115200n81,local', config)
        self.assertNotIn('ttyAMA', config)


class FakeDriver:
    def __init__(self):
        self.active = 'classic'
        self.fail = set()
        self.calls = []

    def prepare(self, spec):
        result = modes.plan(spec)
        if spec.get('interface'):
            result['resources'].append('phy0' if spec['interface'] == 'wlan0' else 'phy1')
        return result

    def clear(self):
        self.calls.append('clear')
        self.active = 'classic'

    def activate(self, plan):
        self.calls.append(plan['mode'])
        if plan['mode'] in self.fail:
            raise ValueError('injected service failure')
        self.active = plan['mode']

    def state(self, mode):
        self.calls.append('state:' + mode)


class Transitions(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / 'desired.json'
        self.registry = wc_resources.Registry(identity=lambda pid: 'identity', external=lambda _: [], profile=lambda: None)
        self.driver = FakeDriver()
        self.control = wc_modes.Controller(self.driver, self.path, lambda req: self.registry.dispatch(req, 10))
        self.hotspot = dict(mode='hotspot', interface='wlan0', passphrase='testing123')

    def tearDown(self):
        self.temp.cleanup()

    def test_failed_transition_restores_working_mode_and_persistent_choice(self):
        self.control.change(self.hotspot)
        self.driver.fail.add('server')
        with self.assertRaisesRegex(ValueError, 'injected service failure'):
            self.control.change(dict(mode='server', ethernet='eth0'))
        self.assertEqual(self.driver.active, 'hotspot')
        self.assertEqual(json.loads(self.path.read_text()), self.hotspot)
        self.assertEqual(self.registry.get(self.control.token)['resources'], ['network', 'phy0'])

    def test_busy_second_radio_prevents_any_teardown(self):
        self.control.change(self.hotspot)
        self.registry.acquire(['phy1'], 'Phone capture')
        before = list(self.driver.calls)
        with self.assertRaisesRegex(wc_resources.BusyError, 'Phone capture'):
            self.control.change(dict(mode='hotspot', interface='wlan1', passphrase='testing123'))
        self.assertEqual(self.driver.calls, before)

    def test_server_saves_classic_for_next_boot_and_classic_releases_network(self):
        self.control.change(dict(mode='server', ethernet='eth0'))
        self.assertEqual(json.loads(self.path.read_text()), {'mode': 'classic'})
        self.assertEqual(self.control.status()['mode'], 'server')
        self.control.change({'mode': 'classic'})
        self.assertIsNone(self.control.token)
        self.assertEqual(self.registry.status(), [])

    def test_failed_rollback_holds_resources_and_reports_error(self):
        self.control.change(self.hotspot)
        self.driver.fail.update(('hotspot', 'server'))
        with self.assertRaisesRegex(ValueError, 'restoration failed'):
            self.control.change(dict(mode='server', ethernet='eth0'))
        self.assertEqual(self.control.status()['mode'], 'error')
        with self.assertRaises(wc_resources.BusyError):
            self.registry.acquire(['phy0'], 'Capture')


if __name__ == '__main__':
    unittest.main()
