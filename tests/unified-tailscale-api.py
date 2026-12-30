#!/usr/bin/env python3
"""Owner session/CSRF boundaries and strict Tailscale controls."""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
ROOT = Path(__file__).resolve().parents[1]
os.environ['WC_PORTAL_ASSETS'] = str(ROOT/'packaging/unified/portal')
sys.path.insert(0, str(ROOT/'packaging/unified'))
sys.path.insert(0, str(ROOT/'packaging/unified/runtime'))
from fastapi.testclient import TestClient
import wc_portal as portal
import wc_tailscale
import wc_integrations


class API(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.value = dict(available=True, enabled=False, state='disabled', addresses=[])
        for item in (patch.object(portal, '_pam_auth', return_value=True),
                     patch.object(portal.wc_identity, 'read_state', return_value={'mode': 'configured'}),
                     patch.object(wc_integrations, 'ROOT', Path(self.temp.name)/'integrations'),
                     patch.object(wc_tailscale, 'status', return_value=self.value),
                     patch.object(wc_tailscale, 'control', return_value=self.value)):
            item.start(); self.addCleanup(item.stop)
        portal.sessions.clear(); portal.tokens.clear()
        self.client = TestClient(portal.app, base_url='https://sensor.local'); self.addCleanup(self.client.close)
        self.base = portal.API + '/integrations/tailscale'

    def owner(self):
        value = self.client.post(portal.API+'/auth/session', json={'username': 'wlanpi', 'password': 'owner-password'}).json()
        return {'X-WC-CSRF': value['csrf']}

    def test_owner_and_csrf_required(self):
        self.assertEqual(self.client.get(self.base).status_code, 401)
        headers = self.owner()
        self.assertEqual(self.client.post(self.base, json={'action': 'connect'}).status_code, 403)
        value = self.client.post(self.base, headers=headers, json={'action': 'connect'})
        self.assertEqual(value.status_code, 200, value.text)
        self.assertEqual(value.headers['cache-control'], 'no-store')

    def test_integration_cannot_read_login_urls_or_control_remote_access(self):
        self.owner()
        credential = wc_integrations.create('Monitor')
        headers = {'Authorization': 'Bearer '+credential['secret']}
        self.assertEqual(self.client.get(self.base, headers=headers).status_code, 403)
        self.assertEqual(self.client.post(self.base, headers=headers, json={'action': 'connect'}).status_code, 403)

    def test_options_cannot_inject_commands_or_override_network_policy(self):
        headers = self.owner()
        for body in ({'action': 'connect; reboot'}, {'action': 'connect', 'accept_dns': True},
                     {'action': 'connect', 'auth_key': 'secret'}, {'action': 'connect', 'login_server': 'https://evil'}):
            self.assertEqual(self.client.post(self.base, headers=headers, json=body).status_code, 422)

    def test_openapi_declares_owner_only(self):
        self.owner()
        paths = self.client.get(portal.API+'/openapi.json').json()['paths']
        for path, methods in ((self.base, ('get', 'post')), (self.base + '/settings', ('put',)),
                              (self.base + '/upgrade', ('post',))):
            for method in methods:
                self.assertEqual(paths[path][method]['security'], [{'BrowserSession': []}], path)

    def test_adoption_names_its_choice(self):
        headers = self.owner()
        for body in ({'action': 'adopt'}, {'action': 'connect', 'mode': 'commander'}, {'action': 'adopt', 'mode': 'other'}):
            self.assertEqual(self.client.post(self.base, headers=headers, json=body).status_code, 422, body)
        self.assertEqual(self.client.post(self.base, headers=headers, json={'action': 'adopt', 'mode': 'manage_myself'}).status_code, 200)
        wc_tailscale.control.assert_called_with('adopt', 'manage_myself')

    def test_settings_are_owner_only_and_the_key_is_passed_through_not_echoed(self):
        headers = self.owner()
        body = {'control_url': 'https://headscale.example.net', 'advertise_routes': ['10.0.0.0/24'],
                'auth_key': 'tskey-auth-SECRET', 'managed_by_owner': False}
        self.assertEqual(self.client.put(self.base + '/settings', json=body).status_code, 403)
        with patch.object(wc_tailscale, 'configure', return_value=self.value) as configure:
            value = self.client.put(self.base + '/settings', headers=headers, json=body)
        self.assertEqual(value.status_code, 200, value.text)
        self.assertNotIn('SECRET', value.text)
        configure.assert_called_once_with({'control_url': 'https://headscale.example.net', 'advertise_routes': ['10.0.0.0/24'],
                                           'managed_by_owner': False}, 'tskey-auth-SECRET', False)
        for bad in ({'login_server': 'https://evil'}, {'ssh': 'yes'}, {'advertise_routes': '10.0.0.0/24'}):
            self.assertEqual(self.client.put(self.base + '/settings', headers=headers, json=bad).status_code, 422, bad)

    def test_a_refused_setting_is_a_400_with_the_reason(self):
        headers = self.owner()
        with patch.object(wc_tailscale, 'configure', side_effect=wc_tailscale.Refusal('The control server must be https')):
            value = self.client.put(self.base + '/settings', headers=headers, json={'control_url': 'http://x'})
        self.assertEqual((value.status_code, value.json()['detail']), (400, 'The control server must be https'))

    def test_upgrade_is_owner_only(self):
        headers = self.owner()
        self.assertEqual(self.client.post(self.base + '/upgrade', json={}).status_code, 403)
        with patch.object(wc_tailscale, 'upgrade', return_value={'state': 'starting'}) as upgrade:
            self.assertEqual(self.client.post(self.base + '/upgrade', headers=headers, json={'to': '1.106.0'}).json(),
                             {'state': 'starting'})
        upgrade.assert_called_once_with('1.106.0')
        credential = wc_integrations.create('Monitor')
        bearer = {'Authorization': 'Bearer ' + credential['secret']}
        self.assertEqual(self.client.post(self.base + '/upgrade', headers=bearer, json={}).status_code, 403)
        self.assertEqual(self.client.put(self.base + '/settings', headers=bearer, json={}).status_code, 403)


if __name__ == '__main__': unittest.main()
