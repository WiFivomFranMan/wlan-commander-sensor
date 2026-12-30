#!/usr/bin/env python3
"""Time-owner authentication, CSRF, strict inputs and real probe replay policy."""
import importlib.util
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
os.environ['WC_PORTAL_ASSETS'] = str(ROOT / 'packaging/unified/portal')
sys.path.insert(0, str(ROOT / 'packaging/unified'))
sys.path.insert(0, str(ROOT / 'packaging/unified/runtime'))
from fastapi.testclient import TestClient
import wc_portal as portal
import wc_time
import wc_integrations
spec = importlib.util.spec_from_file_location('clock_policy_fixture', ROOT / 'tests/unified-time.py')
fixtures = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixtures)


class API(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.manager = wc_time.ClockManager(fixtures.FakeSystem(), Path(self.tmp.name))
        for item in (patch.object(portal, '_pam_auth', return_value=True),
                     patch.object(portal.wc_identity, 'read_state', return_value={'mode': 'configured'}),
                     patch.object(wc_integrations, 'ROOT', Path(self.tmp.name) / 'integrations'),
                     patch.object(wc_time, 'snapshot', side_effect=self.manager.status),
                     patch.object(wc_time, 'call', side_effect=self.manager.dispatch)):
            item.start()
            self.addCleanup(item.stop)
        portal.sessions.clear()
        portal.tokens.clear()
        self.client = TestClient(portal.app, base_url='https://sensor.local')
        self.addCleanup(self.client.close)
        self.base = portal.API + '/time'

    def owner(self):
        value = self.client.post(portal.API + '/auth/session', json={'username': 'wlanpi', 'password': 'owner-password'}).json()
        return {'X-WC-CSRF': value['csrf']}

    def test_authentication_csrf_and_integration_read_only_boundary(self):
        self.assertEqual(self.client.get(self.base).status_code, 401)
        self.owner()
        self.assertEqual(self.client.post(self.base + '/probe', json={'source': 'browser'}).status_code, 403)
        credential = wc_integrations.create('Clock monitor')
        headers = {'Authorization': 'Bearer ' + credential['secret']}
        self.assertEqual(self.client.get(self.base, headers=headers).status_code, 200)
        for path, method, payload in [('/probe', 'post', {'source': 'browser'}),
                                      ('/settings', 'put', {'public_fallback': False, 'servers': []})]:
            self.assertEqual(getattr(self.client, method)(self.base + path, headers=headers, json=payload).status_code, 403)

    def test_browser_update_and_replay_use_actual_manager_policy(self):
        headers = self.owner()
        probe = self.client.post(self.base + '/probe', headers=headers, json={'source': 'browser'}).json()
        sample = dict(source='browser', nonce=probe['nonce'], boot_id=probe['boot_id'],
                      utc_ns=fixtures.UTC * 10**9, rtt_ns=20_000_000)
        response = self.client.post(self.base + '/sample', headers=headers, json=sample)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()['certificate_ready'])
        self.assertEqual(response.json()['source'], 'browser')
        self.assertNotEqual(self.client.post(self.base + '/sample', headers=headers, json=sample).status_code, 200)

    def test_source_and_identity_cannot_be_forged_in_http_body(self):
        headers = self.owner()
        for payload in ({'source': 'phone'}, {'source': 'browser', 'principal': 'someone-else'}, {'source': 'nts'}):
            self.assertEqual(self.client.post(self.base + '/probe', headers=headers, json=payload).status_code, 422)
        invalid = dict(source='browser', nonce='a'*48, boot_id='boot', utc_ns=True, rtt_ns=0)
        self.assertEqual(self.client.post(self.base + '/sample', headers=headers, json=invalid).status_code, 422)

    def test_openapi_marks_clock_writes_as_browser_only(self):
        self.owner()
        paths = self.client.get(portal.API + '/openapi.json').json()['paths']
        for suffix, method in (('/probe', 'post'), ('/sample', 'post'), ('/settings', 'put'), ('/network', 'post')):
            self.assertEqual(paths[self.base + suffix][method]['security'], [{'BrowserSession': []}])
        self.assertIn({'IntegrationBearer': []}, paths[self.base]['get']['security'])

    def test_onboard_browser_cannot_bless_the_sensors_own_clock(self):
        headers = self.owner()
        for address in ('127.0.0.1', '198.18.42.1'):
            local = {**headers, 'X-Real-IP': address, 'X-WC-Ingress': '198.18.42.1'}
            self.assertFalse(self.client.get(self.base, headers=local).json()['browser_clock_available'])
            self.assertEqual(self.client.post(self.base + '/probe', headers=local, json={'source': 'browser'}).status_code, 409)
            self.assertEqual(self.client.post(self.base + '/probe', headers=local, json={'source': 'manual'}).status_code, 200)
        remote = {**headers, 'X-Real-IP': '198.18.42.9', 'X-WC-Ingress': '198.18.42.1'}
        self.assertTrue(self.client.get(self.base, headers=remote).json()['browser_clock_available'])


if __name__ == '__main__':
    unittest.main()
