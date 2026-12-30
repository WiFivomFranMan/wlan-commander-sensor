#!/usr/bin/env python3
"""Updates started in the web console: the console's own API, its worker, and the real wc-update.

The sensor is wc-update's own fake one (a folder, and scripts in place of the A/B helpers). Only
systemd is played: a step that was started waits until the test runs it, or kills it.
"""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
os.environ['WC_PORTAL_ASSETS'] = str(ROOT / 'packaging/unified/portal')
sys.path[:0] = [str(ROOT / 'packaging/unified'), str(ROOT / 'packaging/unified/runtime'), str(ROOT / 'vendor/wlanpiplus/packaging/wc-update')]
from fastapi.testclient import TestClient  # noqa: E402
import test_wc_update as fake  # noqa: E402
import wc_console  # noqa: E402
import wc_integrations  # noqa: E402
import wc_parts  # noqa: E402
import wc_portal  # noqa: E402
import wc_resources  # noqa: E402
import wc_runtime  # noqa: E402
import wc_updates  # noqa: E402
import wc_userlayer  # noqa: E402

UPDATE, OWNER = '/system/update', {'Origin': 'https://device.local'}
wc_parts.INSTALL_BUTTON = True        # what this file is about; tests/test_parts.py has it off
SHA = 'c' * 64


class Systemd:
    """systemd-run and is-active for one unit. A started step waits for `go`, or for a `kill`."""

    def __init__(self):
        self.waiting = None

    def run(self, argv, **options):
        if argv[:2] == ['systemctl', 'is-active']:
            return subprocess.CompletedProcess(argv, 0, 'active\n' if self.waiting else 'inactive\n', '')
        if argv[0] == 'systemd-run':
            if self.waiting:
                raise subprocess.CalledProcessError(1, argv, '', 'Unit wc-console-update.service was already loaded')
            self.waiting = argv[argv.index(wc_updates.__file__):]
            return subprocess.CompletedProcess(argv, 0, '', '')
        return self.real(argv, **options)

    def go(self):
        argv = self.waiting
        with patch.object(sys, 'argv', argv):
            wc_updates.main()
        self.waiting = None

    def kill(self):
        self.waiting = None


class Console(unittest.TestCase):
    def setUp(self):
        self.sensor = fake.FakeSensor(version='1.0.9')
        self.addCleanup(lambda: subprocess.run(['rm', '-rf', str(self.sensor.dir)]))
        self.sensor.stub('boot-info', message='{"active_set":"A","default_set":"A"}')
        self.sensor.stub('wc-userlayer', message='user packages present\tok\t0 carried')
        self.server = fake.StubServer(('127.0.0.1', 0), fake.FaultyHandler)
        self.server.daemon_threads = True
        self.server.files, self.server.fault, self.server.only = {'sig': b's' * 384, 'p7': b'p' * 900}, None, None
        self.server.requests, self.server.sent = [], 0
        threading.Thread(target=self.server.serve, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.publish('1.0.10')
        self.starts = 0
        self.boot_id = self.sensor.dir / 'proc/sys/kernel/random/boot_id'
        self.boot_id.parent.mkdir(parents=True)
        self.boot_id.write_text('start-0\n')
        cli = self.sensor.dir / 'bin/wc-update'
        cli.write_text('#!/bin/sh\nexec "%s" "%s" --root "%s" --catalogue "%s" "$@"\n' % (
            sys.executable, fake.SCRIPT, self.sensor.dir, self.sensor.dir / 'catalogue.json'))
        cli.chmod(0o755)
        self.systemd = Systemd()
        self.systemd.real = subprocess.run
        self.leases = []
        for module, name, value in (
                (wc_updates, 'CLI', str(cli)), (wc_updates, 'STATE', self.sensor.state_dir), (wc_updates, 'BOOT', self.boot_id), (wc_runtime, 'ROOT', self.sensor.dir / 'run'),
                (wc_console, 'UPDATE', self.sensor.dir / 'run/wlan-commander/update.json'),
                (wc_userlayer, 'REPORT', self.sensor.dir / 'data/preflight.json'), (wc_userlayer, 'CHOICES', self.sensor.dir / 'data/choices.json'),
                (wc_integrations, 'ROOT', self.sensor.dir / 'data/integrations'), (wc_updates.subprocess, 'run', self.systemd.run),
                (wc_resources, 'call', lambda _request: self.leases)):
            self.enterContext(patch.object(module, name, value))
        wc_portal.sessions.clear()
        wc_portal.tokens.clear()
        self.sign_in()

    def publish(self, version, **fields):
        body = version.encode() * 4000
        name = f'wlan-commander-go-{version}-ota.img.xz'
        self.server.body = body
        address = 'http://127.0.0.1:%d/%s' % (self.server.server_address[1], name)
        value = json.loads(json.dumps(fake.CATALOGUE))
        value['wlanpi-go'].update(version=version, download_url=address, sig_url=address + '.sig',
                                  sha256=hashlib.sha256(body).hexdigest(), size_bytes=len(body))
        value['wlanpi-go'].update(fields)
        fake.catalogue_file(self.sensor, value)
        self.published = value

    def sign_in(self):
        self.sid, self.csrf = wc_portal._new_session()
        self.client = TestClient(wc_portal.app, base_url='https://device.local', headers=OWNER, cookies={'wc_session': self.sid})

    def look(self):
        reply = self.client.get(wc_portal.API + UPDATE)
        self.assertEqual(reply.status_code, 200, reply.text)
        return reply.json()

    def press(self, step, version=None, expect=202, client=None):
        self.sensor.write_config()
        reply = (client or self.client).post(f'{wc_portal.API}{UPDATE}/{step}', json={'version': version} if version else {},
                                             headers={'X-WC-CSRF': self.csrf})
        self.assertEqual(reply.status_code, expect, reply.text)
        return reply.json()

    def do(self, step, version=None):
        self.press(step, version)
        self.systemd.go()
        return self.look()

    def follow(self, line, expect=202):
        self.sensor.write_config()
        reply = self.client.post(f'{wc_portal.API}{UPDATE}/line', json={'line': line}, headers={'X-WC-CSRF': self.csrf})
        self.assertEqual(reply.status_code, expect, reply.text)
        return reply.json()

    def test_the_owner_chooses_the_line_and_nothing_is_installed(self):
        self.assertEqual(self.do('check')['line'], 'stable')
        self.follow('beta')
        self.systemd.go()
        now = self.look()
        self.assertEqual((now['line'], now['state'], now['prepared']), ('beta', 'update_available', None))
        self.assertEqual(json.loads((self.sensor.state_dir / 'line.json').read_text()), {'line': 'beta'})
        self.follow('newest', expect=422)
        self.assertEqual(self.look()['line'], 'beta')

    def test_a_version_prepared_for_the_other_line_is_forgotten(self):
        self.do('check')
        self.assertEqual(self.do('prepare')['prepared'], '1.0.10')
        self.follow('stable')                       # it is on this line already: nothing changes
        self.systemd.go()
        self.assertEqual(self.look()['prepared'], '1.0.10')
        self.follow('beta')
        self.systemd.go()
        self.assertIsNone(self.look()['prepared'])

    def test_the_line_cannot_change_while_an_update_works(self):
        self.press('check')                         # its unit has not run yet
        self.follow('beta', expect=409)
        self.systemd.go()
        self.assertEqual(self.look()['line'], 'stable')

    def restart(self, active='A', default='A'):
        """An ordinary start, a trial, or the start after one: /run is empty and `confirm` runs."""
        self.systemd.kill()
        self.starts += 1
        self.boot_id.write_text(f'start-{self.starts}\n')
        for path in (self.sensor.dir / 'run').rglob('*'):
            if path.is_file():
                path.unlink()
        wc_portal.sessions.clear()                   # they are in the web service's memory
        self.sensor.stub('boot-info', message=json.dumps({'active_set': active, 'default_set': default}))

    def confirm(self):
        self.sensor.updater().cmd_confirm()


class TheWholeWay(Console):
    def test_from_the_first_look_to_the_restart(self):
        self.assertEqual(self.do('check')['state'], 'update_available')
        now = self.do('prepare')
        self.assertEqual((now['state'], now['prepared'], now['step']['kind'], now['step']['running']), ('ready', '1.0.10', None, False))
        self.assertEqual(len(self.sensor.called('update-alternate-partition')), 1)
        now = self.do('preflight', '1.0.10')
        self.assertEqual((now['step']['kind'], now['step']['checks'], now['trial']), (None, [], False))
        self.assertEqual(self.sensor.called('tryboot-alternate'), ['--check'])          # nothing has restarted yet
        now = self.do('install', '1.0.10')
        self.assertEqual((now['state'], now['step']['kind'], now['trial']), ('installing', None, False))
        self.assertEqual(self.sensor.called('tryboot-alternate')[1:], [''])
        self.press('prepare', expect=409)                           # the restart is on its way

    def test_the_new_version_is_kept(self):
        self.do('prepare')
        self.do('install', '1.0.10')
        self.restart(active='B', default='A')
        (self.sensor.dir / 'etc/wlan-commander-release').write_text('WC_PRODUCT=wlanpi-go\nWC_VERSION=1.0.10\n')
        self.sign_in()
        self.do('check')
        # Its own first check already says "up to date". The page must not believe that yet.
        self.assertEqual((self.look()['installed'], self.look()['trial']), ('1.0.10', True))
        self.press('prepare', expect=409)
        with fake.CoreStub() as core:
            self.sensor.settings['WC_UPDATE_CORE_PORT'] = str(core.port)
            self.confirm()
        now = self.look()
        self.assertEqual((now['state'], now['installed'], now['trial'], now['prepared'], now['last_update']), ('committed', '1.0.10', False, None, None))

    def test_the_sensor_went_back_and_says_why(self):
        self.do('prepare')
        self.do('install', '1.0.10')
        self.restart(active='B', default='A')
        self.sensor.settings['WC_UPDATE_CORE_PORT'] = '9'          # its own service is dead in the new version
        self.confirm()
        self.sign_in()
        self.assertEqual((self.look()['state'], self.look()['trial'], self.look()['going_back']), ('failed', True, '1.0.10'))
        # The way back waits for this one, and the version's own next check must not hide that it gave up.
        self.leases = [{'owner': 'iperf3 server', 'resources': ['port'], 'job': 'iperf3'}]
        self.sensor.updater().write_state('up_to_date', origin='check', latest='1.0.10')
        self.assertEqual((self.look()['trial'], self.look()['going_back'], self.look()['jobs']), (True, '1.0.10', ['iperf3 server']))
        self.leases = []
        self.restart()
        self.confirm()
        self.sign_in()
        now = self.look()
        self.assertEqual((now['reason_kind'], now['trial'], now['going_back'], now['last_update']['version']), ('trial_returned', False, None, '1.0.10'))
        self.assertIn("the sensor's own service does not answer", now['last_update']['message'])
        self.assertEqual(self.do('prepare')['prepared'], '1.0.10')                        # it can be tried again
        self.assertIsNone(self.look()['last_update'])


class PowerCuts(Console):
    def test_during_the_download(self):
        self.server.fault, self.server.only = 'drop', '.xz'
        self.do('prepare')                                          # half of the file is on the card now
        self.restart()
        self.confirm()
        self.sign_in()
        self.assertEqual((self.look()['step'], self.look()['prepared']), (None, None))
        self.server.fault = None
        self.assertEqual(self.do('prepare')['prepared'], '1.0.10')
        asked = [start for name, start in self.server.requests if name.endswith('.xz')]
        self.assertEqual((asked[0], len(asked)), (None, 2))
        self.assertTrue(asked[1].startswith('bytes='), asked)       # and only the rest of it was fetched

    def test_during_the_preparation(self):
        self.press('prepare')
        self.sensor.updater().write_state('staging', tier='image', latest='1.0.10')
        self.restart()
        self.confirm()
        self.sign_in()
        now = self.look()
        self.assertEqual((now['prepared'], now['step'], now['trial'], now['last_update']), (None, None, False, None))
        self.assertEqual(self.do('prepare')['prepared'], '1.0.10')

    def test_a_restart_of_the_sensor_before_the_install_is_no_failed_update(self):
        self.do('prepare')
        self.do('preflight', '1.0.10')
        self.restart()
        self.confirm()
        self.sign_in()
        now = self.look()
        self.assertEqual((now['state'], now['reason_kind'], now['prepared'], now['last_update']), ('idle', 'staged_discarded', None, None))
        self.assertEqual(self.do('prepare')['prepared'], '1.0.10')

    def test_during_the_trial(self):
        self.do('prepare')
        self.do('install', '1.0.10')
        self.restart(active='B', default='A')
        self.sensor.updater().note_trial(trial_started=1)
        self.restart()
        self.confirm()
        self.sign_in()
        self.assertIn('lost power', self.look()['last_update']['message'])


class NothingStuck(Console):
    def test_a_step_that_was_killed(self):
        self.press('prepare')
        self.sensor.updater().write_state('staging', tier='image', latest='1.0.10')
        self.assertTrue(self.look()['step']['running'])
        self.systemd.kill()
        now = self.look()
        self.assertEqual((now['state'], now['reason_kind'], now['step']['running'], now['step']['kind']), ('failed', 'interrupted', False, 'interrupted'))
        self.assertEqual(self.do('prepare')['prepared'], '1.0.10')

    def test_a_restart_that_never_came(self):
        self.do('prepare')
        self.do('install', '1.0.10')
        path = self.sensor.dir / 'run/wlan-commander/update.json'
        self.assertEqual(self.look()['state'], 'installing')
        value = json.loads(path.read_text())
        path.write_text(json.dumps({**value, 'updated_uptime_ms': value['updated_uptime_ms'] - 1000 * wc_updates.RESTART_SECONDS - 1000}))
        now = self.look()
        self.assertEqual((now['state'], now['reason_kind'], now['trial']), ('failed', 'no_restart', False))
        self.press('install', '1.0.10')                             # nothing is on trial, so it may be asked for again

    def test_a_restart_helper_that_hangs(self):
        # `sync` on a card that stopped answering. The helper is killed after its two minutes and nothing restarts.
        self.do('prepare')
        helper = self.sensor.stub('tryboot-alternate')
        helper.write_text('#!/bin/sh\n[ "$1" = --check ] || exec sleep 30\n')
        self.sensor.settings['WC_UPDATE_TRYBOOT_TIMEOUT'] = '1'
        now = self.do('install', '1.0.10')
        self.assertEqual((now['state'], now['reason_kind'], now['step']['kind'], now['trial']), ('failed', 'no_restart', 'no_restart', False))
        self.sensor.stub('tryboot-alternate')
        self.assertEqual(self.do('install', '1.0.10')['state'], 'installing')
        self.restart(active='B', default='A')                       # this time it came
        self.sign_in()
        self.assertTrue(self.look()['trial'])

    def test_a_worker_that_cannot_be_started(self):
        with patch.object(wc_updates.subprocess, 'run', side_effect=lambda argv, **o: self.systemd.run(argv, **o)
                          if argv[0] != 'systemd-run' else (_ for _ in ()).throw(FileNotFoundError('systemd-run'))):
            self.press('prepare', expect=503)
        self.assertEqual((self.look()['step']['running'], self.look()['step']['kind']), (False, 'not_started'))
        self.do('prepare')

    def test_a_sensor_too_busy_to_answer_systemctl(self):
        # Seen in a virtual sensor during a download: the whole card read "did not answer".
        self.press('prepare')
        def slow(argv, **options):
            if argv[0] == 'systemctl':
                raise subprocess.TimeoutExpired(argv, 10)
            return self.systemd.real(argv, **options)
        with patch.object(wc_updates.subprocess, 'run', slow):
            self.assertTrue(self.look()['step']['running'])
        self.systemd.go()

    def test_an_updater_that_breaks(self):
        with patch.object(wc_updates, 'CLI', '/bin/echo'):
            self.assertEqual(self.do('prepare')['step']['kind'], 'no_answer')
        self.assertEqual(self.do('prepare')['step']['kind'], None)

    def test_state_files_that_cannot_be_read(self):
        for path in (self.sensor.state_dir / 'staged.json', self.sensor.state_dir / 'pending-tryboot.json',
                     self.sensor.dir / 'run/wc-console-update/step.json', self.sensor.dir / 'data/preflight.json'):
            path.parent.mkdir(parents=True, exist_ok=True)
            for text in ('', '[]', '{"state', 'null'):
                path.write_text(text)
                now = self.look()
                self.assertEqual((now['prepared'], now['trial'], now['step'], now['held']), (None, False, None, None), (path.name, text))


class SomebodyElse(Console):
    def test_two_browsers_at_once(self):
        other = TestClient(wc_portal.app, base_url='https://device.local', headers=OWNER)
        sid, csrf = wc_portal._new_session()
        self.press('prepare')
        reply = other.post(wc_portal.API + UPDATE + '/prepare', json={}, headers={'X-WC-CSRF': csrf, 'Cookie': 'wc_session=' + sid})
        self.assertEqual(reply.status_code, 409)
        self.assertIn('another browser', reply.json()['detail'])
        self.assertTrue(other.get(wc_portal.API + UPDATE, headers={'Cookie': 'wc_session=' + sid}).json()['step']['running'])
        self.systemd.go()
        self.assertEqual(self.look()['prepared'], '1.0.10')

    def test_two_that_press_in_the_same_moment(self):
        results = []
        def press():
            try:
                wc_updates.start('check')
                results.append('started')
            except wc_resources.BusyError:
                results.append('busy')
        self.sensor.write_config()
        both = [threading.Thread(target=press) for _ in range(6)]
        [t.start() for t in both]
        [t.join() for t in both]
        self.assertEqual(sorted(results), ['busy'] * 5 + ['started'])

    def test_the_phone_app_prepares(self):
        with self.sensor.updater().only_one('update'):
            self.assertIn('WLAN Commander app', self.press('prepare', expect=409)['detail'])
            self.assertTrue(self.look()['working'])
        self.do('prepare')

    def test_the_phone_app_was_a_moment_faster(self):
        self.press('prepare')
        updater = self.sensor.updater()
        with updater.only_one('update'):
            updater.write_state('staging', tier='image', latest='1.0.10')
            self.systemd.go()
            self.assertEqual((self.look()['step']['kind'], self.look()['state']), ('busy', 'staging'))

    def test_the_phone_app_is_still_sending_the_file(self):
        (self.sensor.download_dir / 'wlan-commander-go-1.0.10-ota.img.xz').write_bytes(b'the first part')
        self.assertEqual(self.do('prepare')['step']['kind'], 'still_arriving')

    def test_the_sensor_is_downloading_it_already(self):
        updater, waits = self.sensor.updater(), []
        with updater.only_one('download'):
            updater.report_check('downloading', latest='1.0.10', progress={'done': 1, 'total': 2, 'phase': 'receiving'})
            with patch.object(wc_updates, 'updater', side_effect=[{'state': 'idle'}, {'state': 'downloading'}, {'state': 'downloading'},
                                                                  {'state': 'downloaded'}, {'state': 'ready'}]):
                self.assertEqual(wc_updates.prepare(waits.append), (None, []))
        self.assertEqual(len(waits), 2)

    def test_the_session_ends_in_the_middle(self):
        self.press('prepare')
        wc_portal.sessions.clear()
        self.assertEqual(self.client.get(wc_portal.API + UPDATE).status_code, 401)
        self.systemd.go()
        self.sign_in()
        self.assertEqual(self.look()['prepared'], '1.0.10')

    def test_a_newer_version_appears(self):
        self.do('prepare')
        self.publish('1.0.11')
        now = self.do('check')
        self.assertEqual((now['state'], now['latest'], now['prepared']), ('update_available', '1.0.11', '1.0.10'))
        self.assertEqual(self.do('prepare')['prepared'], '1.0.11')
        self.press('install', '1.0.10', expect=409)                # the question on the other page was about 1.0.10
        self.press('install', expect=409)
        self.assertEqual(self.sensor.called('tryboot-alternate'), [])

    def test_the_prepared_version_changes_after_the_owner_confirmed(self):
        self.do('prepare')
        self.press('install', '1.0.10')
        record = json.loads((self.sensor.state_dir / 'staged.json').read_text())
        (self.sensor.state_dir / 'staged.json').write_text(json.dumps({**record, 'version': '1.0.11'}))
        self.systemd.go()
        self.assertEqual(self.look()['step']['kind'], 'other_version')
        self.assertEqual(self.sensor.called('tryboot-alternate'), [])


class Refusals(Console):
    def kind(self, step='prepare', version=None):
        return self.do(step, version)['step']['kind']

    def test_no_internet(self):
        self.do('prepare')
        (self.sensor.dir / 'catalogue.json').unlink()
        now = self.do('check')
        self.assertEqual((now['step']['kind'], now['prepared']), ('catalogue_unreachable', '1.0.10'))
        self.assertIsNone(self.kind('preflight', '1.0.10'))         # what is prepared needs no Internet
        self.assertIsNone(self.kind('install', '1.0.10'))

    def test_no_internet_and_nothing_prepared(self):
        (self.sensor.dir / 'catalogue.json').unlink()
        self.assertEqual(self.kind(), 'catalogue_unreachable')

    def test_a_full_card(self):
        self.sensor.stub('update-alternate-partition', code=1, message='wc-ab: the data partition has 900 MB free and preparing this update needs 2009 MB')
        self.assertEqual(self.kind(), 'no_space')
        self.sensor.settings['WC_UPDATE_FREE_MARGIN_BYTES'] = str(1 << 60)
        self.publish('1.0.11')
        self.assertEqual(self.kind(), 'no_space')

    def test_on_a_phones_power_it_says_so_before_anything_is_downloaded(self):
        (self.sensor.dir / 'run/wc-power').mkdir()
        profile = self.sensor.dir / 'run/wc-power/profile.json'
        profile.write_text(json.dumps({'profile': 'phone', 'reason': 'USB host'}))
        now = self.do('prepare')
        self.assertEqual((now['step']['kind'], [c['name'] for c in now['step']['checks']]), ('safety_check_failed', ['power']))
        self.assertEqual((self.server.requests, now['state']), ([], 'update_available'))
        profile.write_text(json.dumps({'profile': 'full'}))
        self.assertEqual(self.do('prepare')['prepared'], '1.0.10')

    def test_the_preflight_names_everything_at_once(self):
        self.do('prepare')
        self.sensor.add_process(4242, 'tcpdump')
        self.sensor.add_power('battery', 'Battery', capacity=3)
        now = self.do('preflight', '1.0.10')
        self.assertEqual((now['step']['kind'], [c['name'] for c in now['step']['checks']]), ('safety_check_failed', ['no capture or scan running', 'power']))
        self.assertEqual(now['prepared'], '1.0.10')
        self.do('install', '1.0.10')                                # and the restart asks again, itself
        self.assertEqual([c['name'] for c in self.look()['step']['checks']], ['no capture or scan running', 'power'])
        self.assertEqual(self.sensor.called('tryboot-alternate'), [])

    def test_a_job_on_the_sensor(self):
        self.leases = [{'owner': 'Packet capture', 'resources': ['phy0'], 'job': 'capture'}, {'owner': 'Radio check', 'resources': ['phy0'], 'job': 'radio-readiness'},
                       {'owner': wc_updates.OWN_LEASE, 'resources': ['maintenance']}]
        self.assertEqual(self.look()['jobs'], ['Packet capture'])
        self.assertIn('Stop this first, then prepare the update: Packet capture.', self.press('prepare', expect=409)['detail'])
        self.leases = []
        self.do('prepare')
        self.sensor.stub('tryboot-alternate', code=1, message='wc-ab: Busy: Packet capture; stop that job first')
        now = self.do('install', '1.0.10')
        self.assertEqual((now['step']['kind'], now['prepared'], now['trial']), ('jobs_running', '1.0.10', False))

    def test_a_package_that_cannot_come_along(self):
        self.sensor.stub('update-alternate-partition', code=1, message='wc-ab: update held: tmux cannot be carried: …')
        conflict = {'id': 'cache:tmux', 'kind': 'cache', 'code': 'deb_unavailable', 'item': 'tmux', 'reason': 'tmux cannot be carried: …', 'choices': ['drop']}
        (self.sensor.dir / 'data/preflight.json').write_text(json.dumps(
            {'schema': 2, 'state': 'blocked', 'version': '1.0.10', 'artifact_sha256': SHA, 'conflicts': [conflict], 'time': time.time()}))
        now = self.do('prepare')
        self.assertEqual((now['step']['kind'], now['held']['conflicts'][0]['id'], now['held']['dropped']), ('held', 'cache:tmux', []))
        reply = self.client.post(wc_portal.API + '/system/user-layer/choices', json={'artifact_sha256': SHA, 'drop': ['cache:tmux']}, headers={'X-WC-CSRF': self.csrf})
        self.assertEqual(reply.status_code, 200, reply.text)
        self.assertEqual(self.look()['held']['dropped'], ['cache:tmux'])
        self.sensor.stub('update-alternate-partition')
        self.assertEqual(self.do('prepare')['prepared'], '1.0.10')


class PreparedButSpoiled(Console):
    """What only a new preparation cures. It used to be refused for ever: preparing found the version prepared already."""

    def refused_then_prepared_again(self, step='preflight', written=2):
        now = self.do(step, '1.0.10')
        self.assertEqual((now['step']['kind'], now['step']['checks'], now['prepared']), ('staged_changed', [], '1.0.10'))
        self.sensor.stub('tryboot-alternate')
        now = self.do('prepare', '1.0.10')
        self.assertEqual((now['step']['kind'], now['state'], now['prepared']), (None, 'ready', '1.0.10'))
        self.assertEqual(len(self.sensor.called('update-alternate-partition')), written)
        self.assertIsNone(self.do('preflight', '1.0.10')['step']['kind'])

    def update_file(self):
        return self.sensor.download_dir / 'wlan-commander-go-1.0.10-ota.img.xz'

    def fetched(self):
        return len([name for name, _ in self.server.requests if name.endswith('.xz')])

    def test_the_file_is_gone(self):
        self.do('prepare')
        self.update_file().unlink()
        self.refused_then_prepared_again()
        self.assertEqual(self.fetched(), 2)

    def test_the_file_went_bad_on_the_card(self):
        self.do('prepare')
        path, seen = self.update_file(), self.sensor.state_dir / 'downloaded.json'
        old = time.time_ns() - 7200 * 10 ** 9
        path.write_bytes(b'\0' + path.read_bytes()[1:])             # the same size and time, as a bad block leaves it
        os.utime(path, ns=(old, old))
        seen.write_text(json.dumps({**json.loads(seen.read_text()), 'mtime_ns': path.stat().st_mtime_ns}))
        self.refused_then_prepared_again()
        self.assertEqual(self.fetched(), 2)

    def test_the_words_of_the_helper_are_known(self):
        said = (ROOT / 'packaging/unified/runtime/wc_ab.py').read_text()
        words = [line.split("'")[1] for line in said[said.index('def trial('):said.index('def commit(')].splitlines() if "ValueError('staged" in line]
        self.assertEqual(len(words), 3)
        self.assertEqual({fake.wc.helper_kind('wc-ab: ' + text) for text in words}, {'staged_changed'})

    def test_the_other_system_is_not_what_was_written(self):
        for step in ('preflight', 'install'):
            self.do('prepare')
            before = len(self.sensor.called('update-alternate-partition'))
            self.sensor.stub('tryboot-alternate', code=1, message='wc-ab: staged boot files changed')
            self.refused_then_prepared_again(step, before + 1)
        self.assertEqual(self.fetched(), 1)                         # the download was good, so it is used again

    def test_other_reasons_are_named_beside_it(self):
        self.do('prepare')
        self.update_file().unlink()
        self.sensor.add_process(4242, 'tcpdump')
        now = self.do('preflight', '1.0.10')
        self.assertEqual((now['step']['kind'], [c['name'] for c in now['step']['checks']]), ('staged_changed', ['no capture or scan running']))

    def test_a_good_one_is_not_written_twice(self):
        self.do('prepare')
        self.do('prepare')
        self.assertEqual(len(self.sensor.called('update-alternate-partition')), 1)

    def test_somebody_else_works_on_it(self):
        self.do('prepare')
        self.press('prepare', '1.0.10')
        with self.sensor.updater().only_one('update'):
            self.systemd.go()
        self.assertEqual((self.look()['step']['kind'], self.look()['prepared']), ('busy', '1.0.10'))


class Access(Console):
    def test_only_the_owner_in_a_browser_with_the_token_of_this_page(self):
        path = wc_portal.API + UPDATE + '/install'
        outside = TestClient(wc_portal.app, base_url='https://device.local', headers=OWNER)
        self.assertEqual(outside.post(path, json={}).status_code, 401)
        self.assertEqual(self.client.post(path, json={}).status_code, 403)                      # no CSRF token
        self.assertEqual(self.client.post(path, json={}, headers={'X-WC-CSRF': self.csrf, 'Origin': 'https://example.com'}).status_code, 403)
        wc_portal.tokens['phone'] = {'username': 'wlanpi', 'expires': time.monotonic() + 600}
        self.assertEqual(outside.post(path, json={}, headers={'Authorization': 'Bearer phone'}).status_code, 403)
        self.press('erase', expect=422)
        self.press('install', '../../x', expect=422)
        self.assertIsNone(self.systemd.waiting)

    def test_who_did_it_is_on_record(self):
        self.do('prepare')
        self.press('install', '1.0.10')
        self.assertEqual([(a['principal'], a['action'], a['subject']) for a in wc_integrations.audit_listing()],
                         [('owner', 'update.install', '1.0.10'), ('owner', 'update.prepare', '')])

    def test_the_page_gets_no_path_and_no_text_of_a_helper(self):
        self.sensor.stub('update-alternate-partition', code=1, message='wc-ab: secret detail /data/x')
        self.do('prepare')
        text = json.dumps(self.look())
        self.assertNotIn(str(self.sensor.dir), text)
        self.assertNotIn('secret detail', text)


if __name__ == '__main__':
    unittest.main()
