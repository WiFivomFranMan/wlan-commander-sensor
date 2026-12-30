#!/usr/bin/env python3
"""Exercise the browser/native authentication boundary without device hardware."""
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

root = Path(__file__).resolve().parents[1]
os.environ['WC_PORTAL_ASSETS'] = str(root / 'packaging/unified/portal')
sys.path.insert(0, str(root / 'packaging/unified'))
sys.path.insert(0, str(root / 'packaging/unified/runtime'))
from fastapi.testclient import TestClient
import wc_portal


class PortalAuthentication(unittest.TestCase):
    def test_storage_inspection_requires_owner_and_exposes_no_write_route(self):
        path = wc_portal.API + '/storage/inspection'
        report = {'schema': 1, 'classification': 'legacy_roots', 'mutation_allowed': False}
        with patch.object(wc_portal.wc_identity, 'read_state', return_value={'mode': 'configured'}), \
             patch.object(wc_portal, '_pam_auth', return_value=True), \
             patch.object(wc_portal.wc_storage_inspection, 'inspect', return_value=report) as inspect:
            self.assertEqual(self.client.get(path).status_code, 401)
            inspect.assert_not_called()
            self.assertEqual(self.client.post(wc_portal.API + '/auth/session',
                             json={'username': 'wlanpi', 'password': 'example'}).status_code, 200)
            response = self.client.get(path)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json(), report)
            inspect.assert_called_once_with()
            self.assertEqual(self.client.post(path, json={'device': '/dev/other'}).status_code, 405)
            self.assertEqual(inspect.call_count, 1)

    def setUp(self):
        wc_portal.sessions.clear()
        wc_portal.tokens.clear()
        wc_portal.failures.clear()
        self.client = TestClient(wc_portal.app, base_url='https://device.local')

    def tearDown(self):
        self.client.close()

    def test_bluetooth_owner_csrf_and_token_boundary(self):
        path=wc_portal.API+'/device/bluetooth'
        with patch.object(wc_portal.wc_identity,'read_state',return_value={'mode':'configured'}), \
             patch.object(wc_portal,'_pam_auth',return_value=True), \
             patch.object(wc_portal.wc_bluetooth,'rpc',return_value={'available':True}) as rpc:
            self.assertEqual(self.client.get(path).status_code,401)
            body={'username':'wlanpi','password':'example'}
            token=self.client.post(wc_portal.API+'/auth/token',json=body).json()['access_token']
            self.assertEqual(self.client.get(path,headers={'Authorization':'Bearer '+token}).status_code,403)
            csrf=self.client.post(wc_portal.API+'/auth/session',json=body).json()['csrf']
            self.assertEqual(self.client.get(path).status_code,200)
            rpc.reset_mock()
            for endpoint,payload in [('scan',{'adapter':'hci0'}),('pair',{'device':'hci0_123456789ABC'}),
                ('connect',{'device':'hci0_123456789ABC'}),('disconnect',{'device':'hci0_123456789ABC'}),
                ('forget',{'device':'hci0_123456789ABC'}),('answer',{'prompt':'a'*32,'accept':True})]:
                self.assertEqual(self.client.post(path+'/'+endpoint,json=payload).status_code,403)
                self.assertEqual(self.client.post(path+'/'+endpoint,json=payload,headers={'X-WC-CSRF':csrf,'Origin':'https://other.local'}).status_code,403)
            self.assertEqual(self.client.delete(path+'/pairing').status_code,403)
            rpc.assert_not_called()
            self.assertEqual(self.client.post(path+'/scan',json={'adapter':'hci0'},headers={'X-WC-CSRF':csrf}).status_code,200)
            self.assertEqual(rpc.call_args.args[0],'scan')
            self.assertEqual(len(rpc.call_args.args[1]),64)

    def test_bluetooth_payload_validation_and_busy_response(self):
        sid,csrf=wc_portal._new_session();self.client.cookies.set('wc_session',sid)
        path=wc_portal.API+'/device/bluetooth'
        with patch.object(wc_portal.wc_bluetooth,'rpc') as rpc:
            for action,payload in [('pair',{'device':'/org/bluez/hci0/dev_12_34'}),
                ('scan',{'adapter':'hci0;id'}),('answer',{'prompt':'a'*32,'accept':True,'code':'x'*17}),
                ('connect',{'device':'hci0_123456789ABC','trust':True})]:
                self.assertEqual(self.client.post(path+'/'+action,json=payload,headers={'X-WC-CSRF':csrf}).status_code,422)
            rpc.assert_not_called()
            rpc.side_effect=wc_portal.wc_bluetooth.Conflict('Busy in another browser')
            self.assertEqual(self.client.post(path+'/scan',json={'adapter':'hci0'},headers={'X-WC-CSRF':csrf}).status_code,409)

    def test_bluetooth_page_cleanup_is_idempotent_without_a_controller(self):
        sid,csrf=wc_portal._new_session();self.client.cookies.set('wc_session',sid)
        with patch.object(wc_portal.wc_bluetooth,'rpc',side_effect=FileNotFoundError()):
            path=wc_portal.API+'/device/bluetooth/pairing'
            self.assertEqual(self.client.delete(path).status_code,403)
            self.assertEqual(self.client.delete(path,headers={'X-WC-CSRF':csrf}).status_code,200)

    def test_bluetooth_logout_cancels_only_its_own_pairing(self):
        sid,csrf=wc_portal._new_session();self.client.cookies.set('wc_session',sid)
        with patch.object(wc_portal.wc_bluetooth,'cancel_owner') as cancel:
            response=self.client.delete(wc_portal.API+'/auth/session',headers={'X-WC-CSRF':csrf})
            self.assertEqual(response.status_code,200)
            self.assertEqual(cancel.call_args.args[0],__import__('hashlib').sha256(('bluetooth:'+sid).encode()).hexdigest())
            self.assertNotIn(sid,wc_portal.sessions)

    def test_touch_configuration_requires_owner_browser_and_csrf(self):
        import wc_display
        path=wc_portal.API+'/device/display'
        with patch.object(wc_portal.wc_identity,'read_state',return_value={'mode':'configured'}), \
             patch.object(wc_portal,'_pam_auth',return_value=True), \
             patch.object(wc_display,'status',return_value={'supported':True}), \
             patch.object(wc_display,'configure',return_value={'enabled':True}) as configure:
            self.assertEqual(self.client.get(path).status_code,401)
            body={'username':'wlanpi','password':'example'}
            token=self.client.post(wc_portal.API+'/auth/token',json=body).json()['access_token']
            self.assertEqual(self.client.get(path,headers={'Authorization':'Bearer '+token}).status_code,403)
            csrf=self.client.post(wc_portal.API+'/auth/session',json=body).json()['csrf']
            settings={'enabled':True,'profile':'cuqi-mhs35','orientation':180}
            self.assertEqual(self.client.get(path).status_code,200)
            self.assertEqual(self.client.put(path,json=settings).status_code,403)
            configure.assert_not_called()
            self.assertEqual(self.client.put(path,json=settings,headers={'X-WC-CSRF':csrf,'Origin':'https://other.local'}).status_code,403)
            self.assertEqual(self.client.put(path,json=settings,headers={'X-WC-CSRF':csrf}).status_code,200)
            configure.assert_called_once_with(**settings)
            configure.reset_mock()
            settings['refresh_hz']=60
            self.assertEqual(self.client.put(path,json=settings,headers={'X-WC-CSRF':csrf}).status_code,200)
            configure.assert_called_once_with(**settings)
            configure.reset_mock()
            self.assertEqual(self.client.put(path,json=dict(settings,refresh_hz=True),headers={'X-WC-CSRF':csrf}).status_code,422)
            configure.assert_not_called()

    def test_login_csrf_origin_and_logout(self):
        with patch.object(wc_portal.wc_identity, 'read_state', return_value={'mode': 'configured'}), \
             patch.object(wc_portal, '_pam_auth', return_value=True):
            self.assertEqual(self.client.get(wc_portal.API + '/capabilities').status_code, 401)
            login = self.client.post(wc_portal.API + '/auth/session', json={'username': 'wlanpi', 'password': 'example'})
            self.assertEqual(login.status_code, 200)
            cookie = login.headers['set-cookie']
            self.assertIn('Secure', cookie)
            self.assertIn('HttpOnly', cookie)
            self.assertIn('SameSite=strict', cookie)
            csrf = login.json()['csrf']
            self.assertEqual(self.client.post(wc_portal.API + '/tools/scanner/stop').status_code, 403)
            self.assertEqual(self.client.post(wc_portal.API + '/tools/scanner/stop',
                             headers={'X-WC-CSRF': csrf, 'Origin': 'https://other.local'}).status_code, 403)
            self.assertEqual(self.client.delete(wc_portal.API + '/auth/session',
                             headers={'X-WC-CSRF': csrf}).status_code, 200)
            self.assertEqual(self.client.get(wc_portal.API + '/auth/session').status_code, 401)

    def test_claim_never_reveals_code_and_requires_valid_secret(self):
        with patch.object(wc_portal.wc_identity, 'read_state', return_value={'mode': 'setup'}), \
             patch.object(wc_portal, '_pam_auth', return_value=True):
            token = self.client.post(wc_portal.API + '/auth/token',
                                     json={'username': 'wlanpi', 'password': 'initial-secret'})
            self.assertEqual(token.status_code, 409)
        with patch.object(wc_portal.wc_identity, 'claim_with_code', side_effect=ValueError('bad')):
            bad = self.client.post(wc_portal.API + '/setup/claim', json={'code': 'A' * 26})
            self.assertEqual(bad.status_code, 401)
        with patch.object(wc_portal.wc_identity, 'claim_with_code', return_value={'initial_password': None}):
            good = self.client.post(wc_portal.API + '/setup/claim', json={'code': 'A' * 26,
                                    'password': 'abcdefgh'})
            self.assertEqual(good.status_code, 200)
            self.assertNotIn('code', good.text)
            self.assertIsNone(good.json()['initial_password'])
            too_short = self.client.post(wc_portal.API + '/setup/claim',
                                         json={'code': 'A' * 26, 'password': 'abcdefg'})
            self.assertEqual(too_short.status_code, 422)

    def test_setup_explains_the_password_and_accepts_the_code_as_a_panel_shows_it(self):
        path, code = wc_portal.API + '/setup/claim', 'ABCDEFGHIJKLMNOPQRSTUVWXYZ'
        with patch.object(wc_portal.wc_identity, 'read_state', return_value={'mode': 'setup'}), \
             patch.object(wc_portal.wc_identity, 'claim_with_code', return_value={'initial_password': None}) as claim:
            # The identity module refuses a colon: that was reported as a wrong code, and counted towards the lock-out.
            colon = self.client.post(path, json={'code': code, 'password': 'pass:word-long'})
            self.assertEqual(colon.status_code, 400)
            self.assertIn('colon', colon.json()['detail'])
            claim.assert_not_called()
            self.assertFalse(any(wc_portal.failures.values()))
            grouped = self.client.post(path, json={'code': 'ABCDEFGHI JKLMNOPQR-STUVWXYZ', 'password': 'long-enough'})
            self.assertEqual(grouped.status_code, 200)
            claim.assert_called_once_with(code, 'long-enough')

    def test_a_browser_that_comes_second_is_told_the_sensor_is_set_up(self):
        path, body = wc_portal.API + '/setup/claim', {'code': 'A' * 26, 'password': 'long-enough'}
        with patch.object(wc_portal.wc_identity, 'read_state', return_value={'mode': 'configured'}), \
             patch.object(wc_portal.wc_identity, 'claim_with_code') as claim:
            late = self.client.post(path, json=body)
            self.assertEqual(late.status_code, 409)
            self.assertIn('already set up', late.json()['detail'])
            claim.assert_not_called()
        with patch.object(wc_portal.wc_identity, 'read_state', side_effect=[{'mode': 'setup'}, {'mode': 'configured'}]), \
             patch.object(wc_portal.wc_identity, 'claim_with_code', side_effect=ValueError('invalid or expired setup code')):
            self.assertEqual(self.client.post(path, json=body).status_code, 409)
        self.assertFalse(any(wc_portal.failures.values()))

    def test_lock_out_says_how_long_to_wait(self):
        body = {'username': 'wlanpi', 'password': 'wrong'}
        with patch.object(wc_portal.wc_identity, 'read_state', return_value={'mode': 'configured'}), \
             patch.object(wc_portal, '_pam_auth', return_value=False):
            for _ in range(5):
                wrong = self.client.post(wc_portal.API + '/auth/session', json=body)
                self.assertEqual(wrong.status_code, 401)
                self.assertIn('wlanpi', wrong.json()['detail'])
            locked = self.client.post(wc_portal.API + '/auth/session', json=body)
            self.assertEqual(locked.status_code, 429)
            self.assertIn('Wait 5 minutes', locked.json()['detail'])
            self.assertTrue(290 <= int(locked.headers['retry-after']) <= 301)

    def test_failed_sign_ins_do_not_fill_the_memory(self):
        path = wc_portal.API + '/auth/session'
        with patch.object(wc_portal.wc_identity, 'read_state', return_value={'mode': 'configured'}), \
             patch.object(wc_portal, '_pam_auth', side_effect=lambda name, password: name == 'wlanpi' and password == 'right'):
            for number in range(200):
                self.assertIn(self.client.post(path, json={'username': f'name{number}', 'password': 'x'}).status_code, (401, 429))
            self.assertEqual(len(wc_portal.failures), 1)
            self.assertEqual(self.client.post(path, json={'username': 'wlanpi', 'password': 'right'}).status_code, 200)
            later = wc_portal.time.monotonic() + 301
            with patch.object(wc_portal.time, 'monotonic', return_value=later):
                self.assertEqual(self.client.post(path, json={'username': 'wlanpi', 'password': 'wrong'}).status_code, 401)
            self.assertEqual([name for _, name in wc_portal.failures], ['wlanpi'])

    def test_password_change_never_ends_in_a_server_error(self):
        sid, csrf = wc_portal._new_session(); self.client.cookies.set('wc_session', sid)
        def change(new):
            return self.client.post(wc_portal.API + '/auth/password', headers={'X-WC-CSRF': csrf},
                                    json={'current_password': 'example', 'new_password': new})
        with patch.object(wc_portal, '_pam_auth', return_value=True), \
             patch.object(wc_portal.wc_identity, 'set_password', side_effect=__import__('subprocess').CalledProcessError(1, 'chpasswd')) as save:
            colon = change('pass:word-long')
            self.assertEqual(colon.status_code, 400)
            self.assertIn('colon', colon.json()['detail'])
            save.assert_not_called()
            failed = change('long-enough')
            self.assertEqual(failed.status_code, 503)
            self.assertNotIn('chpasswd', failed.text)
            self.assertIn(sid, wc_portal.sessions)
        with patch.object(wc_portal, '_pam_auth', return_value=False):
            for _ in range(5):
                self.assertEqual(change('long-enough').status_code, 401)
            self.assertEqual(change('long-enough').status_code, 429)

    def test_nginx_shows_a_starting_page_while_the_console_is_not_up_yet(self):
        base = root / 'packaging/unified'
        nginx = (base / 'runtime/wc-portal.nginx').read_text()
        # No '=': the apps must still see the 502 itself.
        self.assertIn('error_page 502 504 /wc-starting/index.html;', nginx)
        self.assertIn('location /wc-starting/ { alias /usr/share/wc-portal/starting/; }', nginx)
        page = (base / 'portal/starting/index.html').read_text()
        # The console serves /assets, so a page shown without it cannot use them.
        for name in __import__('re').findall(r'(?:src|href)="([^"]+)"', page):
            self.assertTrue((base / 'portal/starting' / name.removeprefix('/wc-starting/')).is_file(), name)
        self.assertIn('location.reload()', (base / 'portal/starting/starting.js').read_text())

    def test_radius_lab_credentials_keep_the_eight_character_minimum(self):
        from pydantic import ValidationError
        wc_portal.RadiusClient(address='192.0.2.1', secret='abcdefgh')
        wc_portal.RadiusUser(password='abcdefgh')
        with self.assertRaises(ValidationError):wc_portal.RadiusClient(address='192.0.2.1', secret='abcdefg')
        with self.assertRaises(ValidationError):wc_portal.RadiusUser(password='abcdefg')

    def test_native_token_and_password_change_revoke_sessions(self):
        with patch.object(wc_portal.wc_identity, 'read_state', return_value={'mode': 'configured'}), \
             patch.object(wc_portal, '_pam_auth', return_value=True), \
             patch.object(wc_portal.wc_identity, 'set_password'), \
             patch.object(wc_portal.wc_servers, 'status', return_value=[]):
            body = {'username': 'wlanpi', 'password': 'example'}
            token = self.client.post(wc_portal.API + '/auth/token', json=body).json()['access_token']
            browser = self.client.post(wc_portal.API + '/auth/session', json=body).json()
            native = TestClient(wc_portal.app, base_url='https://device.local')
            self.assertEqual(native.get(wc_portal.API + '/servers',
                             headers={'Authorization': 'Bearer ' + token}).status_code, 200)
            change = self.client.post(wc_portal.API + '/auth/password', headers={'X-WC-CSRF': browser['csrf']},
                         json={'current_password': 'example', 'new_password': 'new-long-password'})
            self.assertEqual(change.status_code, 200)
            self.assertEqual(self.client.get(wc_portal.API + '/auth/session').status_code, 401)
            self.assertEqual(native.get(wc_portal.API + '/capabilities',
                             headers={'Authorization': 'Bearer ' + token}).status_code, 401)
            native.close()

    def test_setup_secret_requires_direct_usb_ingress(self):
        path = wc_portal.API + '/setup/usb-secret'
        with patch.object(wc_portal.wc_identity, 'setup_code', return_value='A' * 26), \
             patch.object(wc_portal.wc_identity, '_fingerprint', return_value='PIN'), \
             patch.object(wc_portal.wc_identity, 'over_usb', side_effect=lambda client: client == '198.18.42.9') as over_usb:
            self.assertEqual(self.client.get(path).status_code, 403)
            self.assertEqual(self.client.get(path, headers={'X-Real-IP': '198.18.42.9'}).status_code, 403)
            self.assertEqual(self.client.get(path, headers={'X-WC-Ingress': '198.18.42.1'}).status_code, 403)
            allowed = self.client.get(path, headers={'X-Real-IP': '198.18.42.9',
                                      'X-WC-Ingress': '198.18.42.1'})
            self.assertEqual(allowed.status_code, 200)
            self.assertEqual(allowed.json()['code'], 'A' * 26)
            # The same address on another network, not on the cable.
            over_usb.side_effect = lambda client: False
            self.assertEqual(self.client.get(path, headers={'X-Real-IP': '198.18.42.9',
                             'X-WC-Ingress': '198.18.42.1'}).status_code, 403)

    def test_a_link_that_fails_shows_a_page_and_a_program_still_gets_json(self):
        browser = {'Accept': 'text/html,application/xhtml+xml;q=0.9,*/*;q=0.8'}
        for path, status in (('/tools/kismet/', 401), (wc_portal.API + '/results/artifacts/' + 'a' * 32, 401), ('/login', 404)):
            page = self.client.get(path, headers=browser)
            self.assertEqual(page.status_code, status, path)
            self.assertTrue(page.headers['content-type'].startswith('text/html'), path)
            self.assertIn('<a href="/">Open the sensor console</a>', page.text)
            self.assertNotIn('{"', page.text)
            for accept in ('application/json', '*/*'):
                self.assertIn('detail', self.client.get(path, headers={'Accept': accept}).json(), path)
        sid, _ = wc_portal._new_session(); self.client.cookies.set('wc_session', sid)
        with patch.object(wc_portal.wc_results, 'artifact', side_effect=ValueError('<b>gone</b>')):
            page = self.client.get(wc_portal.API + '/results/artifacts/' + 'a' * 32, headers=browser)
            self.assertIn('&lt;b&gt;gone&lt;/b&gt;', page.text)
        self.assertEqual(self.client.post(wc_portal.API + '/tools/scanner/stop', headers=browser).json()['detail'], 'CSRF token required')

    @patch.object(wc_portal.wc_parts, 'INSTALL_BUTTON', True)
    def test_update_state_is_passed_on_without_paths_or_helper_output(self):
        import json, tempfile
        sid, _ = wc_portal._new_session(); self.client.cookies.set('wc_session', sid)
        with tempfile.TemporaryDirectory() as directory, patch.object(wc_portal.wc_console, 'UPDATE', Path(directory) / 'update.json'):
            state = wc_portal.wc_console.UPDATE
            # What wc_updates adds: see tests/test_updates_from_the_console.py.
            more = {'prepared': None, 'trial': False, 'working': False, 'jobs': [], 'step': None, 'going_back': None, 'held': None}
            self.assertEqual(self.client.get(wc_portal.API + '/system/update').json(), more)
            with patch.object(wc_portal.wc_parts, 'INSTALL_BUTTON', False):     # read only, as in 2.1.62
                self.assertEqual(self.client.get(wc_portal.API + '/system/update').json(), {'working': False})
            state.write_text('{"state": ')
            self.assertEqual(self.client.get(wc_portal.API + '/system/update').json(), more)
            state.write_text(json.dumps({'schema': 1, 'state': 'failed', 'origin': 'check', 'installed': '2.1.62', 'latest': None,
                'reason': 'catalogue fetch failed: <urlopen error [Errno 16]>', 'reason_kind': 'catalogue_unreachable', 'artifact': '/data/x.img',
                'catalogue': {'checked_at_ms': 5, 'reason': 'urlopen'}, 'last_update': {'version': '2.1.63', 'from_version': '2.1.62', 'at_ms': 4, 'message': 'The update to 2.1.63 was not kept.'}}))
            answer = self.client.get(wc_portal.API + '/system/update')
            self.assertEqual(answer.json(), {'state': 'failed', 'origin': 'check', 'line': None, 'installed': '2.1.62', 'latest': None, 'comparison': None,
                'tier': None, 'reason_kind': 'catalogue_unreachable', 'progress': None, 'checked_at_ms': 5,
                'last_update': {'version': '2.1.63', 'from_version': '2.1.62', 'at_ms': 4, 'message': 'The update to 2.1.63 was not kept.'}, **more})


if __name__ == '__main__':
    unittest.main()
