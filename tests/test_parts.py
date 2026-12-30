#!/usr/bin/env python3
"""What an image with a part off does not do (packaging/unified/runtime/wc_parts.py).

Every case sets its own switches, so the suite means the same whatever the image is built with.
"""
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
UNIFIED = ROOT / 'packaging/unified'
os.environ['WC_PORTAL_ASSETS'] = str(UNIFIED / 'portal')
sys.path[:0] = [str(UNIFIED), str(UNIFIED / 'runtime')]
from fastapi.testclient import TestClient
import wc_parts
import wc_portal

# packaging/unified/runtime/wc_management.py as tag v2.1.62 has it.
# 2.1.62's file, and since 27.1.1 one change: "nothing to do" ends with 78, so the unit can restart every other end.
RELEASED_MANAGEMENT = '1f7a6fc31c74828c5800cb659a40ea19e28ae15be5e9e0ad59e142f0d13ddb22'
OWNER = {'Origin': 'https://device.local'}
SWITCHES = [name.upper() for name in wc_parts.NAMES]


def switches(*on):
    """The switches of this case: exactly these are on."""
    return patch.multiple(wc_parts, **{name: name.lower() in on for name in SWITCHES})


class Switches(unittest.TestCase):
    def test_the_names_of_what_is_on(self):
        self.assertEqual(SWITCHES, ['INSTALL_BUTTON', 'WIFI_PAGE', 'WRITE_SPEED', 'CRASH_LOG'])
        with switches():
            self.assertEqual(wc_parts.on(), [])
        for name in wc_parts.NAMES:
            with switches(name):
                self.assertEqual(wc_parts.on(), [name])

    def test_without_the_wifi_page_the_cubies_get_the_released_file(self):
        released = (UNIFIED / 'runtime/wc_management_2162.py').read_bytes()
        self.assertEqual(hashlib.sha256(released).hexdigest(), RELEASED_MANAGEMENT)
        install = (UNIFIED / 'install-runtime.py').read_text()
        self.assertIn("put(HERE / 'runtime' / wc_parts.management_file(), '/usr/local/lib/wc-unified/wc_management.py', 0o755)", install)
        with switches():
            self.assertEqual(wc_parts.management_file(), 'wc_management_2162.py')
        with switches('wifi_page'):
            self.assertEqual(wc_parts.management_file(), 'wc_management.py')

    def test_the_web_service_starts_beside_the_released_file(self):
        """What is installed in that image: the new page's module is there, beside the old management file."""
        code = ('import sys; sys.path[:0] = sys.argv[1:]; import wc_management_2162; sys.modules["wc_management"] = wc_management_2162; '
                'import wc_portal, wc_capabilities, wc_mode_plan, wc_radio_readiness; assert wc_portal.wc_wifi.wc_management is wc_management_2162')
        done = subprocess.run([sys.executable, '-c', code, str(UNIFIED), str(UNIFIED / 'runtime')], capture_output=True, text=True,
                              env={**os.environ, 'PYTHONDONTWRITEBYTECODE': '1'})
        self.assertEqual(done.returncode, 0, done.stderr)


class Portal(unittest.TestCase):
    def setUp(self):
        wc_portal.sessions.clear()
        sid, self.csrf = wc_portal._new_session()
        self.client = TestClient(wc_portal.app, base_url='https://device.local', headers=OWNER, cookies={'wc_session': sid})

    def ask(self, method, path, body=None):
        return self.client.request(method, wc_portal.API + path, json=body, headers={'X-WC-CSRF': self.csrf})

    def test_the_console_is_told_which_parts_are_on_as_it_signs_in(self):
        for on in ((), ('wifi_page',), tuple(wc_parts.NAMES)):
            with self.subTest(on=on), switches(*on):
                self.assertEqual(self.ask('GET', '/auth/session').json()['parts'], list(on))
                with patch.object(wc_portal.wc_identity, 'read_state', return_value={'mode': 'configured'}), \
                     patch.object(wc_portal, '_pam_auth', return_value=True):
                    reply = self.ask('POST', '/auth/session', {'username': 'wlanpi', 'password': 'long-enough'})
                self.assertEqual(reply.json()['parts'], list(on))

    def test_a_claimed_sensor_says_its_parts_as_well(self):
        with switches('write_speed'), patch.object(wc_portal.wc_identity, 'read_state', return_value={'mode': 'setup'}), \
             patch.object(wc_portal.wc_identity, 'claim_with_code', return_value={'initial_password': False}), \
             patch.object(wc_portal, '_password_checked'):
            reply = self.ask('POST', '/setup/claim', {'code': 'ABCD-EFGH-JKLM-NPQR', 'password': 'long-enough-password'})
        self.assertEqual(reply.json().get('parts'), ['write_speed'], reply.text)

    def test_the_published_description_names_only_what_answers(self):
        for on in ((), ('install_button',), ('wifi_page',)):
            with self.subTest(on=on), switches(*on):
                paths = self.ask('GET', '/openapi.json').json()['paths']
                paths = {path.removeprefix(wc_portal.API) for path in paths}
                self.assertEqual('/system/update/{step}' in paths, 'install_button' in on)
                self.assertEqual({path for path in paths if path.startswith('/device/wifi')},
                                 {'/device/wifi' + rest for rest in ('', '/scan', '/join', '/keep', '/back', '/network')} if 'wifi_page' in on else set())
                self.assertLessEqual({'/system/update', '/system/update/line'}, paths)

    def test_without_the_button_no_step_starts(self):
        with switches(), patch.object(wc_portal.wc_updates, 'start') as start:
            for step in wc_portal.wc_updates.STEPS:
                self.assertEqual(self.ask('POST', '/system/update/' + step, {}).status_code, 404, step)
        start.assert_not_called()

    def test_without_the_button_stable_or_beta_can_still_be_chosen(self):
        with switches(), patch.object(wc_portal.wc_updates, 'follow', return_value={'line': 'beta'}) as follow, \
             patch.object(wc_portal.wc_integrations, 'audit'):
            self.assertEqual(self.ask('POST', '/system/update/line', {'line': 'beta'}).json(), {'line': 'beta'})
        follow.assert_called_once_with('beta')

    def test_without_the_button_the_state_is_only_read(self):
        with switches(), patch.object(wc_portal.wc_updates, 'status') as status, \
             patch.object(wc_portal.wc_updates, 'current', return_value={'state': 'up_to_date'}):
            self.assertEqual(self.ask('GET', '/system/update').json(), {'state': 'up_to_date'})
        status.assert_not_called()

    def test_without_the_page_no_wifi_code_runs(self):
        calls = [('GET', '/device/wifi', None), ('POST', '/device/wifi/scan', None), ('POST', '/device/wifi/join', {'name': 'Office'}),
                 ('POST', '/device/wifi/keep', {'change': '0' * 32}), ('POST', '/device/wifi/back', {'change': '0' * 32}),
                 ('DELETE', '/device/wifi/network', None)]
        names = ('status', 'scan', 'join', 'answer', 'forget')
        with switches(), patch.multiple(wc_portal.wc_wifi, **{name: unittest.mock.DEFAULT for name in names}) as module:
            for method, path, body in calls:
                self.assertEqual(self.ask(method, path, body).status_code, 404, path)
            for name in names:
                module[name].assert_not_called()


if __name__ == '__main__':
    unittest.main()
