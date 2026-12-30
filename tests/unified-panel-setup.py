#!/usr/bin/env python3
"""Physical setup QR geometry, secret lifetime, and panel dispatch guards."""
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import patch

runtime = Path(__file__).resolve().parents[1] / 'packaging/unified/runtime'
sys.path.insert(0, str(runtime))
import wc_identity
import wc_panel_setup as panel

CODE = 'ABCDEFGHIJKLMNOPQRSTUVWXYZ'


class SetupTests(unittest.TestCase):
    def test_url_keeps_secret_in_fragment_and_rejects_external_redirects(self):
        from urllib.parse import urlsplit
        value = urlsplit(panel.setup_url(CODE, '192.0.2.12'))
        self.assertEqual(value.query, '')
        self.assertEqual(value.fragment, 'setup=' + CODE)
        for host in ['example.com', 'device.local/path', 'device.local:443', '127.0.0.1',
                     '0.0.0.0', '224.0.0.1', 'https://device.local']:
            with self.subTest(host=host), self.assertRaises(ValueError):
                panel.setup_url(CODE, host)

    def test_small_display_falls_back_to_readable_code(self):
        # It must never emit a one-pixel/module QR just to fit a small screen.
        image = panel.render(CODE, 'WC-pi4-123456.local', (128, 64))
        self.assertEqual(image.size, (128, 64))
        self.assertEqual(image.tobytes(), panel.render(
            CODE, 'WC-pi4-123456.local', (128, 64), code_only=True).tobytes())

    def test_reopening_after_claim_never_renders_a_stale_secret(self):
        state = {}
        constants = types.ModuleType('fpms.modules.constants')
        constants.PAGE_WIDTH = constants.PAGE_HEIGHT = 128
        constants.DISPLAY_MODE = 'RGB'
        images = []
        oled = types.ModuleType('fpms.modules.wlanpi_oled')
        oled.drawImage = images.append
        modules = {'fpms': types.ModuleType('fpms'), 'fpms.modules': types.ModuleType('fpms.modules'),
                   'fpms.modules.constants': constants, 'fpms.modules.wlanpi_oled': oled}
        with patch.dict(sys.modules, modules), patch.object(panel, 'device_host', return_value='192.0.2.12'):
            with patch.object(wc_identity, 'setup_code', return_value=CODE):
                self.assertTrue(panel.show(state, required_only=True))
            with patch.object(wc_identity, 'setup_code', return_value=None):
                self.assertFalse(panel.show(state, required_only=True))
                self.assertTrue(panel.show(state))
        self.assertEqual(len(images), 2)
        self.assertNotEqual(images[0].tobytes(), images[1].tobytes())
        self.assertFalse(state['drawing_in_progress'])
        self.assertFalse(state['result_cache'])

    def test_panel_failure_releases_drawing_guard(self):
        constants = types.ModuleType('fpms.modules.constants')
        constants.PAGE_WIDTH = constants.PAGE_HEIGHT = 128
        constants.DISPLAY_MODE = 'RGB'
        oled = types.ModuleType('fpms.modules.wlanpi_oled')
        oled.drawImage = lambda image: (_ for _ in ()).throw(OSError('display offline'))
        modules = {'fpms': types.ModuleType('fpms'), 'fpms.modules': types.ModuleType('fpms.modules'),
                   'fpms.modules.constants': constants, 'fpms.modules.wlanpi_oled': oled}
        state = {}
        with patch.dict(sys.modules, modules), patch.object(panel, 'device_host', return_value='192.0.2.12'), \
                patch.object(wc_identity, 'setup_code', return_value=CODE):
            with self.assertRaises(OSError):
                panel.show(state)
        self.assertFalse(state['drawing_in_progress'])

    def test_ethernet_is_preferred_to_usb(self):
        import json
        result = types.SimpleNamespace(stdout=json.dumps([
            {'ifname': 'usb0', 'operstate': 'UP', 'addr_info': [
                {'family': 'inet', 'scope': 'global', 'local': '198.18.42.1'}]},
            {'ifname': 'eth0', 'operstate': 'UP', 'addr_info': [
                {'family': 'inet', 'scope': 'global', 'local': '192.0.2.12'}]}]))
        with patch.object(panel.subprocess, 'run', return_value=result):
            self.assertEqual(panel.device_host(), '192.0.2.12')


if __name__ == '__main__':
    unittest.main()
