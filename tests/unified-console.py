#!/usr/bin/env python3
"""Console security and recovery tests; no live device or vendor cloud required."""
import os as _os, tempfile as _tempfile
_os.environ.setdefault('WC_RUNTIME_ROOT', _tempfile.mkdtemp(prefix='wc-run-'))  # live state (wc_runtime) stays out of /run
import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
os.environ['WC_PORTAL_ASSETS'] = str(ROOT / 'packaging/unified/portal')
sys.path.insert(0, str(ROOT / 'packaging/unified'))
sys.path.insert(0, str(ROOT / 'packaging/unified/runtime'))
import httpx
from fastapi.testclient import TestClient
import wc_portal as portal
import wc_orb as orb
import wc_results as results
import wc_gateway as gateway
import wc_capture as capture
import wc_radius_config as radius
import wc_radius_api as radius_api
import wc_console as console
import console_artifacts
import shutil
from contextlib import contextmanager


class OrbRecovery(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name)
        self.running = False
        self.enabled = False
        self.units = set()
        self.calls = []
        def command(*args, **kwargs):
            self.calls.append(args)
            if args[1] == 'show':
                return subprocess.CompletedProcess(args, 0, stdout='Id=orb.service\nActiveState=%s\n' % ('active' if self.running else 'inactive'), stderr='')
            if args[1] == 'is-active':
                code = 0 if (self.running if args[-1] == 'orb.service' else args[-1] in self.units) else 3
            elif args[1] == 'is-enabled':
                code = 0 if self.enabled and args[-1] == 'orb.service' else 1
            else:
                code = 0
                if 'orb.service' in args:
                    self.running = args[1] == 'start'
            return subprocess.CompletedProcess(args, code, stdout='', stderr='')
        self.patches = [patch.object(orb, 'DATA', self.data / 'settings'),
                        patch.object(orb, 'installed', return_value=True), patch.object(orb, 'identity_ready', return_value=True), patch.object(orb, 'command', side_effect=command),
                        patch.object(orb, 'ORB_HOME', self.data / 'home'), patch.object(orb, 'ORB_IDENTITY', self.data / 'persistent'),
                        patch('wc_identity.read_state', return_value={'mode': 'configured'})]
        for p in self.patches: p.start()

    def tearDown(self):
        for p in reversed(self.patches): p.stop()
        self.tmp.cleanup()

    def test_monitoring_parent_is_traversable_under_portal_umask(self):
        import wc_console, shutil
        with tempfile.TemporaryDirectory() as tmp, patch.object(shutil, 'chown'):
            previous = os.umask(0o077)
            try:
                base = Path(tmp) / 'monitoring'
                wc_console.monitoring_directories(base)
            finally:
                os.umask(previous)
            self.assertEqual(base.stat().st_mode & 0o777, 0o711)
            self.assertEqual((base / 'grafana').stat().st_mode & 0o777, 0o700)
            self.assertEqual((base / 'prometheus').stat().st_mode & 0o777, 0o700)

    def test_fresh_install_is_off(self):
        self.assertFalse(orb.settings()['enabled'])
        self.assertFalse(orb.status()['active'])

    def test_failed_identity_migration_blocks_enabling_and_benchmarks(self):
        with patch.object(orb, 'identity_ready', return_value=False):
            with self.assertRaisesRegex(ValueError, 'not ready yet'): orb.configure(enabled=True)
            with self.assertRaisesRegex(ValueError, 'not ready yet'): orb.hold('browser-speed')
        self.assertFalse((orb.DATA / 'settings.json').exists())
        self.assertFalse(self.running)

    def test_migrate_existing_service_choice(self):
        self.enabled = True
        self.assertTrue(orb.settings()['enabled'])

    def test_nested_holds_restore_only_after_last_release(self):
        orb.configure(enabled=True)
        first, second = orb.hold('browser-speed'), orb.hold('operator')
        self.assertFalse(self.running)
        orb.release(first)
        self.assertFalse(self.running)
        orb.release(second)
        self.assertTrue(self.running)

    def test_user_disable_wins_over_benchmark_restoration(self):
        orb.configure(enabled=True)
        hold = orb.hold('browser-speed')
        orb.configure(enabled=False)
        orb.release(hold)
        self.assertFalse(self.running)
        self.assertFalse(orb.settings()['enabled'])

    def test_expired_browser_hold_recovers(self):
        orb.configure(enabled=True)
        orb.hold('browser-speed', 1)
        with patch.object(orb.time, 'time', return_value=time.time() + 2), orb.locked():
            orb.reconcile_locked(orb.settings())
        self.assertTrue(self.running)

    def test_listener_hold_renews_then_restores_when_worker_exits(self):
        orb.configure(enabled=True)
        self.units.add('wc-server-iperf3.service')
        token = orb.hold('iperf3', 1)
        with patch.object(orb.time, 'time', return_value=time.time() + 2), orb.locked():
            orb.reconcile_locked(orb.settings())
        self.assertFalse(self.running)
        self.assertIn(token, orb.settings()['holds'])
        self.units.clear()
        with orb.locked(): orb.reconcile_locked(orb.settings())
        self.assertTrue(self.running)

    def test_update_timer_stays_stopped_during_hold(self):
        orb.configure(enabled=True, updates=True)
        self.calls.clear()
        orb.hold('browser-speed')
        self.assertIn(('systemctl', 'stop', 'orb-update.timer'), self.calls)
        self.assertNotIn(('systemctl', 'start', 'orb-update.timer'), self.calls)

    def test_identity_moves_without_deletion(self):
        orb.ORB_HOME.mkdir()
        (orb.ORB_HOME / 'sensor-key').write_text('unique-device-identity')
        with patch.object(orb.shutil, 'chown'):
            orb.boot()
        self.assertTrue(orb.ORB_HOME.is_symlink())
        self.assertEqual((orb.ORB_IDENTITY / 'sensor-key').read_text(), 'unique-device-identity')
        self.assertEqual((orb.ORB_HOME.with_name('orb.before-commander') / 'sensor-key').read_text(), 'unique-device-identity')

    def test_home_symlink_is_not_dereferenced_or_chowned(self):
        orb.ORB_HOME.mkdir()
        outside = self.data / 'outside'; outside.write_text('private-outside-file')
        (orb.ORB_HOME / 'linked-file').symlink_to(outside)
        with patch.object(orb.shutil, 'chown') as chown:
            orb.boot()
        self.assertTrue((orb.ORB_IDENTITY / 'linked-file').is_symlink())
        self.assertEqual(outside.read_text(), 'private-outside-file')
        self.assertNotIn(unittest.mock.call(orb.ORB_IDENTITY / 'linked-file', user='orb', group='orb'), chown.call_args_list)

    def test_previous_slot_identity_and_choice_survive_without_mutation(self):
        import wc_ab
        old = self.data / 'old-root'
        (old / 'home/orb').mkdir(parents=True)
        (old / 'home/orb/sensor-key').write_text('linked-identity')
        orb.ORB_HOME.mkdir(); (orb.ORB_HOME / '.profile').write_text('factory account skeleton')
        wants = old / 'etc/systemd/system/multi-user.target.wants'
        wants.mkdir(parents=True); (wants / 'orb.service').symlink_to('/lib/systemd/system/orb.service')
        @contextmanager
        def mounted(device, filesystem):
            self.assertEqual(device, '/verified/inactive-root')
            self.assertEqual(filesystem, 'ext4')
            yield old
        with patch.object(wc_ab, 'device_state', return_value={'inactive_root': '/verified/inactive-root'}), patch.object(wc_ab, 'mounted', side_effect=mounted), patch.object(orb.shutil, 'chown'), \
             patch.object(wc_ab, 'inactive_root_ready', return_value=True):
            orb.boot()
        self.assertEqual((orb.ORB_HOME / 'sensor-key').read_text(), 'linked-identity')
        self.assertEqual((old / 'home/orb/sensor-key').read_text(), 'linked-identity')
        self.assertTrue(orb.settings()['enabled'])
        self.assertTrue(self.running)

    def test_a_fresh_unit_whose_slot_b_is_still_being_prepared_never_mounts_it(self):
        # 2.1.42 first boot: slot B is copied after boot (wc-prepare-slot), so
        # the previous-slot migration must not mount a half-written B.
        import wc_ab
        orb.ORB_HOME.mkdir(); (orb.ORB_HOME / '.profile').write_text('factory account skeleton')
        with patch.object(wc_ab, 'device_state', return_value={'inactive_root': '/dev/mmcblk0p6', 'inactive_set': 'B'}), \
             patch.object(wc_ab, 'inactive_root_ready', return_value=False), \
             patch.object(wc_ab, 'mounted', side_effect=AssertionError('mounted a slot being prepared')), \
             patch.object(orb.shutil, 'chown'):
            orb.boot()
        self.assertFalse((orb.ORB_IDENTITY / 'sensor-key').exists())

    def test_a_leftover_empty_backup_beside_a_skeleton_home_boots(self):
        # The new root ships an empty
        # /home/orb, the hand-back carried the empty orb.before-commander an
        # earlier boot made, and the identity already lives on DATA.
        orb.ORB_HOME.mkdir(); backup = orb.ORB_HOME.with_name('orb.before-commander'); backup.mkdir()
        orb.ORB_IDENTITY.mkdir(); (orb.ORB_IDENTITY / 'sensor-key').write_text('the identity')
        with patch.object(orb.shutil, 'chown'):
            orb.boot()
            orb.boot()                                      # and every boot after it
        self.assertTrue(orb.ORB_HOME.is_symlink())
        self.assertEqual((orb.ORB_HOME / 'sensor-key').read_text(), 'the identity')
        self.assertTrue(backup.is_dir())                    # the old backup is never removed

    def test_a_skeleton_only_home_beside_a_backup_is_replaced(self):
        orb.ORB_HOME.mkdir(); (orb.ORB_HOME / '.profile').write_text('factory skeleton')
        backup = orb.ORB_HOME.with_name('orb.before-commander'); backup.mkdir(); (backup / 'sensor-key').write_text('older')
        orb.ORB_IDENTITY.mkdir(); (orb.ORB_IDENTITY / 'sensor-key').write_text('current')
        with patch.object(orb.shutil, 'chown'):
            orb.boot()
        self.assertTrue(orb.ORB_HOME.is_symlink())
        self.assertEqual((backup / 'sensor-key').read_text(), 'older')

    def test_real_data_in_home_and_backup_are_both_kept(self):
        orb.ORB_HOME.mkdir(); (orb.ORB_HOME / 'sensor-key').write_text('in home')
        backup = orb.ORB_HOME.with_name('orb.before-commander'); backup.mkdir(); (backup / 'sensor-key').write_text('in backup')
        with patch.object(orb.shutil, 'chown'):
            orb.boot()
        self.assertTrue(orb.ORB_HOME.is_symlink())
        self.assertEqual((backup / 'sensor-key').read_text(), 'in backup')
        self.assertEqual((orb.ORB_HOME.with_name('orb.before-commander.1') / 'sensor-key').read_text(), 'in home')
        self.assertEqual((orb.ORB_IDENTITY / 'sensor-key').read_text(), 'in home')

    def test_a_torn_settings_write_is_set_aside_not_fatal(self):
        # settings.json is 50 NUL
        # bytes, a write torn by a power cut. Orb's boot must not stop there.
        orb.DATA.mkdir(parents=True, exist_ok=True)
        (orb.DATA / 'settings.json').write_bytes(b'\0' * 50)
        orb.ORB_IDENTITY.mkdir(); (orb.ORB_IDENTITY / 'sensor-key').write_text('the identity')
        with patch.object(orb.shutil, 'chown'):
            orb.boot()
        self.assertTrue(orb.ORB_HOME.is_symlink())
        self.assertEqual((orb.DATA / 'settings.json.torn').read_bytes(), b'\0' * 50)   # kept, not deleted
        self.assertIn('enabled', json.loads((orb.DATA / 'settings.json').read_text()))

    def test_settings_that_parse_but_are_wrong_still_refuse(self):
        orb.DATA.mkdir(parents=True, exist_ok=True)
        (orb.DATA / 'settings.json').write_text('{"enabled": "yes"}')
        with self.assertRaisesRegex(ValueError, 'Invalid Orb settings'):
            orb.boot()

    def test_conflicting_identities_are_preserved(self):
        orb.ORB_HOME.mkdir(); orb.ORB_IDENTITY.mkdir()
        (orb.ORB_HOME / 'identity').write_text('old')
        (orb.ORB_IDENTITY / 'identity').write_text('new')
        with self.assertRaises(ValueError): orb.boot()
        self.assertEqual((orb.ORB_HOME / 'identity').read_text(), 'old')
        self.assertEqual((orb.ORB_IDENTITY / 'identity').read_text(), 'new')

    def test_link_refuses_external_hosts_and_embedded_credentials(self):
        self.running = True
        for url in ('https://orb.net.evil.example/claim', 'https://user@orb.net/claim', 'http://orb.net/claim'):
            with patch.object(orb, 'cli', return_value=url), self.assertRaises(ValueError): orb.link()
        with patch.object(orb, 'cli', return_value='Link: https://app.orb.net/claim?key=test'):
            self.assertEqual(orb.link()['url'], 'https://app.orb.net/claim?key=test')


class SharedResults(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.base = Path(self.tmp.name)
        self.patches = [patch.object(results, 'ROOT', self.base / 'results'), patch.object(results, 'TOOLS', self.base / 'tools'),
                        patch.object(results, 'RUNTIME', self.base / 'run')]
        for p in self.patches: p.start()
    def tearDown(self):
        for p in self.patches: p.stop()
        self.tmp.cleanup()
    def test_restart_persistence_and_terminal_state(self):
        identifier = results.create('capture', {'interface': 'mon0'}, 'running')['id']
        results.finish(identifier, 'completed')
        row = results.listing()['runs'][0]
        self.assertEqual(row['id'], identifier)
        self.assertEqual(row['state'], 'completed')
    def test_ring_files_are_indexed_and_symlinks_are_not(self):
        directory = results.TOOLS / 'capture/captures'; directory.mkdir(parents=True)
        (directory / 'traffic.pcap0').write_bytes(b'test')
        (directory / 'outside.pcap').symlink_to('/etc/passwd')
        results.index_files(); rows = results.listing()['artifacts']
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['name'], 'traffic.pcap0')
        self.assertEqual(results.artifact(rows[0]['id'])[1], 'traffic.pcap0')
        (directory / 'traffic.pcap0').unlink(); (directory / 'traffic.pcap0').symlink_to('/etc/passwd')
        with self.assertRaises(ValueError): results.artifact(rows[0]['id'])
    def test_a_file_can_be_deleted_once_nothing_writes_or_reads_it(self):
        import wc_integrations
        import wc_resources
        run, directory = results.create('capture', {'interface': 'mon0'}, 'running')['id'], results.TOOLS / 'capture/runs/one'
        directory.mkdir(parents=True); (directory / 'capture.pcap').write_bytes(b'x' * 5000); (directory / 'keep.pcap').write_bytes(b'y')
        results.link_directory(run, directory, 'capture')
        live = results.TOOLS / 'kismet/captures'; live.mkdir(parents=True); (live / 'live.kismet').write_bytes(b'z'); results.index_files(force=True)
        files = {row['name']: row for row in results.listing()['artifacts']}
        self.assertEqual(files['capture.pcap']['size'], 5000)
        self.assertNotIn('path', files['capture.pcap'])
        leases = [{'owner': 'Kismet', 'resources': ['phy0', 'tool-kismet']}]
        with patch.object(wc_integrations, 'database', self.jobs), patch.object(wc_resources, 'call', side_effect=lambda _: leases):
            with self.assertRaisesRegex(ValueError, 'still being written'): results.remove(files['capture.pcap']['id'])
            with self.assertRaisesRegex(ValueError, 'still being written'): results.remove(files['live.kismet']['id'])
            results.finish(run, 'completed'); leases.clear()
            self.waiting = files['capture.pcap']['id']
            with self.assertRaisesRegex(ValueError, 'still uses this file'): results.remove(files['capture.pcap']['id'])
            self.assertTrue((directory / 'capture.pcap').exists())
            self.waiting = None
            results.remove(files['capture.pcap']['id'])
            self.assertEqual([p.name for p in directory.iterdir()], ['keep.pcap'])
            with self.assertRaisesRegex(ValueError, 'already deleted'): results.remove(files['capture.pcap']['id'])
            with self.assertRaises(ValueError): results.remove('../../etc/shadow')
            # Removed over SSH: listed without a size, and the entry can still go.
            (directory / 'keep.pcap').unlink()
            self.assertIsNone({row['name']: row for row in results.listing()['artifacts']}['keep.pcap']['size'])
            results.remove(files['keep.pcap']['id'])
            # A path that became a link never reaches its target.
            outside = self.base / 'outside'; outside.write_text('stay'); (live / 'live.kismet').unlink(); (live / 'live.kismet').symlink_to(outside)
            with self.assertRaisesRegex(ValueError, 'cannot be deleted'): results.remove(files['live.kismet']['id'])
            self.assertEqual(outside.read_text(), 'stay')
        self.assertEqual(results.listing()['runs'][0]['state'], 'completed')
    waiting = None
    def jobs(self):
        import contextlib, sqlite3
        @contextlib.contextmanager
        def opened():
            db = sqlite3.connect(':memory:'); db.execute('CREATE TABLE jobs (spec TEXT, state TEXT)')
            if self.waiting: db.execute("INSERT INTO jobs VALUES (?, 'queued')", (json.dumps({'artifact_id': self.waiting}),))
            try: yield db
            finally: db.close()
        return opened()
    def test_arbitrary_paths_and_invalid_results_are_refused(self):
        with self.assertRaises(ValueError): results.artifact('../../etc/shadow')
        with self.assertRaises(ValueError): results.create('shell', {})
        with self.assertRaises(ValueError): results.create('diagnostic', {'number': float('nan')})


class ConsoleBoundary(unittest.TestCase):
    def setUp(self):
        portal.sessions.clear(); portal.tokens.clear(); portal.failures.clear()
        self.client = TestClient(portal.app, base_url='https://sensor.local')
        self.tmp = tempfile.TemporaryDirectory(); self.config = Path(self.tmp.name)
        self.config.joinpath('kismet-read-token').write_text('private-readonly-token')
        self.config_patch = patch.object(gateway, 'CONFIG', self.config); self.config_patch.start()
    def tearDown(self):
        self.client.close(); self.config_patch.stop(); self.tmp.cleanup()
    def login(self):
        with patch.object(portal, '_pam_auth', return_value=True), patch('wc_identity.read_state', return_value={'mode': 'configured'}):
            return self.client.post(portal.API + '/auth/session', json={'username': 'wlanpi', 'password': 'test-password'}).json()['csrf']
    def test_kismet_refuses_unmanaged_credentials_and_uses_real_vendor_parameters(self):
        home = self.config / 'home'
        auth = home / '.kismet/kismet_httpd.conf'
        auth.parent.mkdir(parents=True)
        auth.write_text('httpd_username=operator\n')
        with self.assertRaises(ValueError): gateway.prepare_kismet(home)
        self.assertEqual(auth.read_text(), 'httpd_username=operator\n')
        auth.unlink()
        argv = gateway.prepare_kismet(home)
        override = Path(argv[-1])
        self.assertEqual(argv[:3], ['--homedir', str(home), '--override'])
        self.assertIn('httpd_bind_address=127.0.0.1', override.read_text())
        self.assertEqual(override.stat().st_mode & 0o777, 0o600)
        def handler(request):
            self.assertIs(type(json.loads(request.content)['duration']), int)
            self.assertEqual(json.loads(request.content)['role'], 'readonly')
            return httpx.Response(200, text='vendor-read-token')
        real = gateway.httpx.Client
        with patch.object(gateway.httpx, 'Client', side_effect=lambda **kwargs: real(transport=httpx.MockTransport(handler), **kwargs)):
            gateway.ready_kismet()
        self.assertEqual((self.config / 'kismet-read-token').read_text(), 'vendor-read-token')

    def test_kismet_public_bootstrap_gets_do_not_receive_a_role(self):
        for path in ('dynamic.js', 'dynamic.json', 'session/check_setup_ok', 'system/user_status.json'):
            self.assertEqual(gateway.credentials('kismet', 'wlanpi', path, 'GET'), {})
            self.assertIn('Cookie', gateway.credentials('kismet', 'wlanpi', path, 'POST'))
        for path in ('session/set_password', 'system/status.json', 'auth/apikey/generate.cmd'):
            self.assertEqual(gateway.credentials('kismet', 'wlanpi', path, 'GET'), {'Cookie': 'KISMET=private-readonly-token'})
        self.assertEqual(self.client.get('/tools/kismet/dynamic.js').status_code, 401)

    def test_readonly_login_check_and_raw_header_bytes_survive_proxy(self):
        self.login(); seen = []
        def handler(request):
            seen.append(request)
            return httpx.Response(200, text='Session valid')
        real = httpx.AsyncClient
        with patch.object(gateway.httpx, 'AsyncClient', side_effect=lambda **kw: real(transport=httpx.MockTransport(handler), **kw)):
            response = self.client.get('/tools/kismet/session/check_login', headers=[(b'x-dashboard-title', 'Commander · health'.encode())])
        self.assertEqual(response.status_code, 200)
        self.assertEqual(seen[0].url.path, '/tools/kismet/session/check_session')
        self.assertEqual(seen[0].headers['cookie'], 'KISMET=private-readonly-token')
        self.assertIn((b'x-dashboard-title', 'Commander · health'.encode()), seen[0].headers.raw)
        self.assertNotIn('authorization', seen[0].headers)

    def test_new_routes_require_authentication(self):
        for path in ('/console', '/apps', '/results', '/results/export', '/health/history', '/monitoring/orb', '/monitoring/orb/summary', '/spectrum/session', '/radius/cfreeradius/configuration'):
            self.assertEqual(self.client.get(portal.API + path).status_code, 401, path)
        self.assertEqual(self.client.get('/tools/kismet/').status_code, 401)
    def test_orb_mutation_requires_csrf_and_origin(self):
        csrf = self.login()
        with patch.object(orb, 'configure', return_value={'enabled': True}):
            path = portal.API + '/monitoring/orb'
            self.assertEqual(self.client.put(path, json={'enabled': True}).status_code, 403)
            self.assertEqual(self.client.put(path, json={'enabled': True}, headers={'X-WC-CSRF': csrf, 'Origin': 'https://evil.example'}).status_code, 403)
            self.assertEqual(self.client.put(path, json={'enabled': True}, headers={'X-WC-CSRF': csrf}).status_code, 200)
    def test_private_credentials_replace_forged_headers(self):
        self.login(); seen = []
        def handler(request):
            seen.append(request)
            return httpx.Response(200, text='<html><head></head><body>Kismet</body></html>', headers={'content-type': 'text/html', 'set-cookie': 'KISMET=leaked'})
        real = httpx.AsyncClient
        with patch.object(gateway.httpx, 'AsyncClient', side_effect=lambda **kw: real(transport=httpx.MockTransport(handler), **kw)):
            response = self.client.get('/tools/kismet/?KISMET=attacker&user=admin&filter=foo', headers={'X-WEBAUTH-USER': 'admin', 'Authorization': 'Bearer attacker', 'X-API-Key': 'attacker'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(seen[0].headers['cookie'], 'KISMET=private-readonly-token')
        self.assertNotIn('authorization', seen[0].headers)
        self.assertNotIn('x-webauth-user', seen[0].headers)
        self.assertNotIn('attacker', str(seen[0].url))
        self.assertNotIn('set-cookie', response.headers)
        self.assertNotIn('private-readonly-token', response.text)
        self.assertIn('/assets/expert.js', response.text)
    def test_cockpit_does_not_receive_commander_cookie_or_forged_identity(self):
        self.login(); seen = []
        def handler(request):
            seen.append(request)
            return httpx.Response(200, text='ok', headers={'set-cookie': 'cockpit=session; Path=/; HttpOnly'})
        real = httpx.AsyncClient
        with patch.object(gateway.httpx, 'AsyncClient', side_effect=lambda **kw: real(transport=httpx.MockTransport(handler), **kw)):
            response = self.client.get('/tools/cockpit/', headers={'Authorization': 'Basic cGFtOnBhc3M=', 'Cookie': self.client.cookies.get('wc_session') and 'wc_session' + '=' + self.client.cookies.get('wc_session') + '; cockpit=upstream', 'X-WEBAUTH-USER': 'root'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(seen[0].headers['cookie'], 'cockpit=upstream')
        self.assertEqual(seen[0].headers['authorization'], 'Basic cGFtOnBhc3M=')
        self.assertNotIn('x-webauth-user', seen[0].headers)
        self.assertIn('Path=/tools/cockpit/', response.headers['set-cookie'])
        self.assertIn('Secure', response.headers['set-cookie'])

    def test_expert_post_requires_same_origin(self):
        self.login()
        self.assertEqual(self.client.post('/tools/kismet/search').status_code, 403)
        self.assertEqual(self.client.post('/tools/kismet/search', headers={'Origin': 'https://evil.example'}).status_code, 403)
    def test_unknown_tool_and_traversal_never_proxy(self):
        from fastapi import HTTPException
        for tool, path in [('unknown', ''), ('kismet', '../session'), ('kismet', '%2e%2e/session'), ('kismet', 'x?redirect=bad')]:
            with self.assertRaises(HTTPException): gateway.target(tool, path, '')
    def test_external_redirect_is_refused(self):
        self.login(); real = httpx.AsyncClient
        with patch.object(gateway.httpx, 'AsyncClient', side_effect=lambda **kw: real(transport=httpx.MockTransport(lambda r: httpx.Response(302, headers={'location': 'https://evil.example/steal'})), **kw)):
            self.assertEqual(self.client.get('/tools/grafana/').status_code, 502)
    def test_socket_auth_and_cross_origin(self):
        from starlette.websockets import WebSocketDisconnect
        with self.assertRaises(WebSocketDisconnect):
            with self.client.websocket_connect('/tools/kismet/events'): pass
        self.login()
        with self.assertRaises(WebSocketDisconnect):
            with self.client.websocket_connect('/tools/kismet/events', headers={'Origin': 'https://evil.example'}): pass
    def test_static_console_and_legacy_assets(self):
        response = self.client.get('/')
        self.assertEqual(response.status_code, 200)
        self.assertIn('/console/assets/', response.text)
        self.assertEqual(self.client.get('/legacy').status_code, 200)
        self.assertEqual(self.client.get('/assets/expert.js').status_code, 200)


class CaptureProtection(unittest.TestCase):
    def test_associated_station_is_refused_before_mutation(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp); (base / 'wlan0').mkdir(); (base / 'phy0').mkdir()
            (base / 'wlan0/phy80211').symlink_to(base / 'phy0')
            with patch.object(capture, 'run', side_effect=[subprocess.CompletedProcess([], 0, stdout='type managed'), subprocess.CompletedProcess([], 0, stdout='Connected to 00:11:22:33:44:55')]) as calls:
                with self.assertRaisesRegex(ValueError, 'Associated'): capture.preflight('wlan0', base)
                self.assertTrue(all(call.args[0] == 'iw' for call in calls.call_args_list))
    def test_new_monitor_is_removed_and_station_restored_after_failure(self):
        state = [('wlan0', 'managed', True)]
        with patch.object(capture, 'preflight', return_value=('phy0', state)), patch.object(capture, 'run') as calls:
            with self.assertRaises(RuntimeError):
                with capture.monitor('wlan0', 5300): raise RuntimeError('capture failed')
            self.assertIn(unittest.mock.call('iw', 'dev', 'wccap0', 'del', check=False), calls.call_args_list)
            self.assertIn(unittest.mock.call('ip', 'link', 'set', 'wlan0', 'up', check=False), calls.call_args_list)
    def test_existing_monitor_is_never_retuned(self):
        with patch.object(capture, 'preflight', return_value=('phy0', [('mon0', 'monitor', True)])), patch.object(capture, 'run') as calls:
            with self.assertRaisesRegex(ValueError, 'already set to a channel'):
                with capture.monitor('mon0', 5300): pass
            calls.assert_not_called()
            with capture.monitor('mon0', None) as chosen: self.assertEqual(chosen, 'mon0')
            calls.assert_not_called()
    def test_the_idle_monitor_from_boot_is_tuned_and_put_back(self):
        # Every radio of a stock sensor has one, so this is how a capture on a chosen channel starts.
        state = [('mon0', 'monitor', False), ('wlan0', 'managed', True), ('wlan1', 'managed', False)]
        with patch.object(capture, 'preflight', return_value=('phy0', state)), patch.object(capture, 'run') as calls:
            with self.assertRaises(RuntimeError):
                with capture.monitor('wlan0', 2437) as chosen:
                    self.assertEqual(chosen, 'mon0')
                    # The managed interface goes down before the monitor goes up: both up restarts Intel firmware.
                    self.assertEqual([' '.join(c.args) for c in calls.call_args_list],
                                     ['ip link set wlan0 down', 'ip link set mon0 up', 'iw dev mon0 set freq 2437'])
                    calls.reset_mock(); raise RuntimeError('capture failed')
            self.assertEqual([' '.join(c.args) for c in calls.call_args_list], ['ip link set mon0 down', 'ip link set wlan0 up'])
            calls.reset_mock()
            calls.side_effect = lambda *args, **_: (_ for _ in ()).throw(subprocess.CalledProcessError(240, 'iw')) if 'freq' in args else None
            with self.assertRaisesRegex(ValueError, 'refused this channel'):
                with capture.monitor('mon0', 2437): self.fail('not tuned')
            self.assertEqual([' '.join(c.args) for c in calls.call_args_list][-2:], ['ip link set mon0 down', 'ip link set wlan0 up'])


class RadiusProtection(unittest.TestCase):
    def test_configuration_injection_is_refused(self):
        for value in ('user\nDEFAULT', 'x {', '../secret'):
            with self.assertRaises(ValueError): radius.name(value)
        for value in ('pw"\nDEFAULT', '${exec:evil}', '', 'x'*129):
            with self.assertRaises(ValueError): radius.secret(value)
        self.assertEqual(radius.secret('short'),'short')  # Legacy lab credentials; administrator password policy is separate.
    def test_unmanaged_configuration_survives_and_default_reject_follows_users(self):
        old = '# operator setting\nDEFAULT Auth-Type := Reject\n'
        updated = radius.block(old, '"alice" Cleartext-Password := "test-password"\n')
        self.assertIn(old, updated)
        self.assertLess(updated.index('alice'), updated.index('DEFAULT'))
        again = radius.block(updated, '"bob" Cleartext-Password := "test-password"\n')
        self.assertNotIn('alice', again)
        self.assertIn(old, again)

class SocketRevocation(unittest.IsolatedAsyncioTestCase):
    async def test_logout_closes_expert_socket_and_cancels_relays(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from websockets.asyncio import client
        closes = []
        class Upstream:
            subprotocol = None
            def __aiter__(self): return self
            async def __anext__(self): await asyncio.Future()
        class Connection:
            async def __aenter__(self): return Upstream()
            async def __aexit__(self, *args): pass
        ws = SimpleNamespace(url=SimpleNamespace(query=''), cookies={}, headers={'host': 'sensor.local'},
                             accept=AsyncMock(), receive=AsyncMock(side_effect=lambda: asyncio.Future()),
                             close=AsyncMock(side_effect=lambda **kw: closes.append(kw)))
        # Browser/tool remain idle; the session watchdog must close them anyway.
        async def idle_receive(): await asyncio.Future()
        ws.receive = idle_receive
        with patch.object(client, 'connect', return_value=Connection()), patch.object(gateway.asyncio, 'sleep', new=AsyncMock()):
            await asyncio.wait_for(gateway.websocket_proxy(ws, 'grafana', 'api/live/ws', {'username': 'wlanpi'}, lambda: False), 1)
        self.assertEqual(closes, [{'code': 1008, 'reason': 'Commander session expired'}])


class RadiusApiProtection(unittest.TestCase):
    def test_scrub_keeps_large_connection_identifiers_exact(self):
        value = radius_api.scrub({'connection_token': 18446744073709551615, 'secret': 'hidden', 'nested': [{'password': 'hidden'}]})
        self.assertEqual(value['connection_token'], '18446744073709551615')
        self.assertNotIn('hidden', json.dumps(value))

    def test_only_fixed_reads_reach_private_api(self):
        with patch.object(radius_api, 'request') as request:
            for path in ('../../config', 'radius/start', 'accounting/sessions/1/disconnect'):
                with self.assertRaises(ValueError): radius_api.read(path)
            request.assert_not_called()

    def records(self, ready=True, active=True):
        return [{'connections': [{'connection_token': '18446744073709551615', 'ready_for_reverse_coa': ready, 'listener_name': 'lab-radsec', 'peer_ip': '10.0.0.2'}]}, {'sessions': [{'radacctid': 42, 'nasipaddress': '10.0.0.3', 'active': active, 'current': active, 'stale': not active}]}]

    def test_unready_or_inactive_session_never_sends_coa(self):
        for ready, active in [(False, True), (True, False)]:
            with patch.object(radius_api, 'read', side_effect=self.records(ready, active)), patch.object(radius_api, 'request') as send:
                with self.assertRaises(ValueError): radius_api.session_action('42', 'coa', 18446744073709551615, {'Filter-Id': 'new-policy'})
                send.assert_not_called()

    def test_no_reply_is_preserved_and_audited_without_udp_fallback(self):
        result = {'outcome': 'no_reply'}
        with patch.object(radius_api, 'read', side_effect=self.records()), patch.object(radius_api, 'request', return_value=result) as send, patch.object(results, 'listing', return_value={'runs': []}), patch.object(results, 'create') as audit:
            self.assertEqual(radius_api.session_action('42', 'disconnect', 18446744073709551615, {}), result)
            payload = send.call_args.args[2]
            self.assertEqual(payload['connection_token'], 18446744073709551615)
            self.assertEqual(payload['peer_ip'], '10.0.0.2')
            audit.assert_called_once()

    def test_repeat_disconnect_for_same_row_is_refused(self):
        previous = {'runs': [{'metadata': {'action': 'disconnect', 'session_id': '42'}}]}
        with patch.object(radius_api, 'read', side_effect=self.records()), patch.object(results, 'listing', return_value=previous), patch.object(radius_api, 'request') as send:
            with self.assertRaisesRegex(ValueError, 'already sent'):
                radius_api.session_action('42', 'disconnect', 18446744073709551615, {})
            send.assert_not_called()

    def test_active_engine_and_custom_api_config_are_preserved(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp); (base / 'cfreeradius').mkdir()
            config = base / 'cfreeradius/cfreeradius.conf'; config.write_text('api { enabled = yes port = 8000 }')
            with patch.object(radius_api.wc_radius, 'DATA', base), patch.object(radius_api.wc_radius, 'initialize'), patch.object(radius_api, 'read_state', return_value={'mode': 'configured'}):
                for active in (True, False):
                    with patch.object(radius_api.wc_radius, 'status', return_value={'cfreeradius': {'active': active}}), self.assertRaises(ValueError): radius_api.configure(True)
            self.assertEqual(config.read_text(), 'api { enabled = yes port = 8000 }')
            self.assertFalse((base / 'cfreeradius/wc-console-api-key').exists())

    def test_private_api_key_is_root_only_and_loopback(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp); (base / 'cfreeradius').mkdir()
            config = base / 'cfreeradius/cfreeradius.conf'; config.write_text('api { enabled = no }\n# retained operator configuration\n')
            with patch.object(radius_api.wc_radius, 'DATA', base), patch.object(radius_api.wc_radius, 'initialize'), patch.object(radius_api.wc_radius, 'status', return_value={'cfreeradius': {'active': False}}), patch.object(radius_api, 'read_state', return_value={'mode': 'configured'}):
                output = radius_api.configure(True)
            self.assertNotIn('key', json.dumps(output))
            self.assertEqual((base / 'cfreeradius/wc-console-api-key').stat().st_mode & 0o777, 0o600)
            self.assertIn('bind = 127.0.0.1', (base / 'cfreeradius/wc-console-api.conf').read_text())
            self.assertIn('# retained operator configuration', config.read_text())


class CompiledConsole(unittest.TestCase):
    def test_rebuild_replaces_stale_assets_and_preserves_other_portal_files(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / '.wc-v2-offline-root').touch()
            portal = root / 'usr/share/wc-portal'
            (portal / 'console/assets').mkdir(parents=True)
            (portal / 'console/assets/previous-build.js').write_text('stale')
            (portal / 'operator-note').write_text('preserve')
            console_artifacts.install(root)
            self.assertFalse((portal / 'console/assets/previous-build.js').exists())
            self.assertEqual((portal / 'operator-note').read_text(), 'preserve')
            console_artifacts.verify(portal / 'console')
            console_artifacts.install(root)
            console_artifacts.verify(portal / 'console')

    def test_unmarked_root_is_refused_without_deleting_existing_assets(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp); target = root / 'usr/share/wc-portal/console'
            target.mkdir(parents=True); (target / 'keep').write_text('private')
            with self.assertRaisesRegex(ValueError, 'Marked'): console_artifacts.install(root)
            self.assertEqual((target / 'keep').read_text(), 'private')

    def test_console_symlink_is_replaced_without_mutating_external_directory(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp); root = base / 'root'; external = base / 'outside'
            root.mkdir(); external.mkdir(); (external / 'keep').write_text('private')
            (root / '.wc-v2-offline-root').touch()
            portal = root / 'usr/share/wc-portal'; portal.mkdir(parents=True)
            (portal / 'console').symlink_to(external)
            console_artifacts.install(root)
            self.assertEqual((external / 'keep').read_text(), 'private')
            self.assertFalse((portal / 'console').is_symlink())

    def test_tampered_asset_is_refused_before_image_installation(self):
        with tempfile.TemporaryDirectory() as temp:
            destination = Path(temp) / 'console'
            shutil.copytree(ROOT / 'packaging/unified/portal/console', destination)
            console_artifacts.verify(destination)
            (destination / 'index.html').write_text('<html>unrecorded change</html>')
            with self.assertRaisesRegex(ValueError, 'stale or damaged'): console_artifacts.verify(destination)


class NativeHealth(unittest.TestCase):
    def test_stale_thermal_measurement_is_not_exported_as_current(self):
        with patch.object(console, 'snapshot', return_value={'thermal_monitor': {'stale': True, 'cpu_usage_percent': 99}, 'memory': {'MemAvailable': 100}}):
            text = console.metrics()
        self.assertNotIn('wc_cpu_usage_percent', text)
        self.assertIn('wc_memory_available_bytes 100', text)


if __name__ == '__main__': unittest.main()
