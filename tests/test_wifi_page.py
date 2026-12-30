#!/usr/bin/env python3
"""The console's Wi-Fi page: what it may touch, who may use it, and that every failed change goes back.

wpa_supplicant is played by a socket that answers as the real one does.
"""
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
os.environ['WC_PORTAL_ASSETS'] = str(ROOT / 'packaging/unified/portal')
sys.path[:0] = [str(ROOT / 'packaging/unified'), str(ROOT / 'packaging/unified/runtime')]
from fastapi.testclient import TestClient
import wc_management
import wc_parts
import wc_portal
import wc_resources
import wc_wifi

wc_parts.WIFI_PAGE = True             # what this file is about; tests/test_parts.py has it off
SECRET = 'correct horse battery'
WPA2, WPA3, MIXED = '[WPA2-PSK-CCMP][ESS]', '[WPA2-SAE-CCMP][SAE-H2E][ESS]', '[WPA2-PSK+SAE-CCMP][ESS]'


class Radio(threading.Thread):
    """A wpa_supplicant with `networks` in range: {name: (flags, password)}. It reads the file ACTIVE points to."""
    def __init__(self, folder, networks):
        super().__init__(daemon=True)
        self.networks, self.name_, self.listeners, self.asked = networks, None, [], []
        self.socket = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        self.socket.bind(str(folder / 'wcmgmt0'))
        self.start()

    def run(self):
        while True:
            try:
                data, sender = self.socket.recvfrom(4096)
            except OSError:
                return
            for text in self.answer(data.decode(), sender):
                try:
                    self.socket.sendto(text.encode(), sender)
                except OSError:
                    pass

    def answer(self, command, sender):
        self.asked.append(command)
        if command == 'ATTACH':
            self.listeners.append(sender)
            return ['OK\n']
        if command == 'SCAN':
            return ['OK\n', '<3>CTRL-EVENT-SCAN-STARTED ', '<3>CTRL-EVENT-SCAN-RESULTS ']
        if command.startswith('BSS '):
            number = 0 if 'FIRST' in command else int(command.split('NEXT-')[1].split()[0]) + 1
            found = list(self.networks.items())[number:number + 1]
            return [f'id={number}\nbssid=02:00:00:00:00:0{number}\nfreq=5180\nlevel=-50\nage=1\nflags={flags}\nssid={name}\n' for name, (flags, _) in found] or ['']
        if command == 'RECONFIGURE':
            return ['OK\n', *self.join()]
        if command == 'STATUS':
            return [f'bssid=02:00:00:00:00:00\nfreq=5180\nssid={self.name_}\nkey_mgmt=WPA2-PSK\nwpa_state=COMPLETED\n' if self.name_ else 'wpa_state=SCANNING\n']
        return ['RSSI=-50\n'] if command == 'SIGNAL_POLL' else ['UNKNOWN COMMAND\n']

    def join(self):
        text, wanted, self.name_ = wc_management.ACTIVE.read_text(), wc_management.saved(wc_management.ACTIVE), None
        if not wanted or wanted[0].decode() not in self.networks:
            return []
        flags, password = self.networks[wanted[0].decode()]
        if password and f'psk="{password}"' in text:
            self.name_ = wanted[0].decode()
        elif password and wanted[1]:
            for _ in range(2):
                self.tell('<3>CTRL-EVENT-SSID-TEMP-DISABLED id=0 ssid="x" auth_failures=1 duration=10 reason=WRONG_KEY')
        return []

    def tell(self, text):
        for listener in self.listeners:
            try:
                self.socket.sendto(text.encode(), listener)
            except OSError:
                pass


class Sensor(unittest.TestCase):
    """A Cubie: its management radio is there, and nothing else is real."""
    networks = {'Home': (WPA2, SECRET), 'Office': (WPA2, SECRET), 'Work': ('[WPA2-EAP-CCMP][ESS]', None)}
    way = 'usb'

    def setUp(self):
        folder = tempfile.TemporaryDirectory(dir='/tmp')        # a socket's path is short
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        (self.root / 'data').mkdir()
        self.lease = 1
        for target, name, value in (
                (wc_management, 'SETTINGS', self.root / 'data/management-wifi.conf'), (wc_management, 'RUNTIME', self.root / 'run'),
                (wc_management, 'ACTIVE', self.root / 'run/active.conf'), (wc_management, 'driver', lambda *_: 'aic8800_fdrv'),
                (wc_management, 'interfaces', lambda *_: {'wcmgmt0'}), (wc_management, 'phys', lambda *_: {'phy1'}),
                (wc_wifi, 'CONTROL', self.root), (wc_wifi, 'SWITCH_AFTER', 0), (wc_wifi, 'JOIN_SECONDS', 1), (wc_wifi, 'ADDRESS_SECONDS', 1),
                (wc_wifi, 'CONFIRM_SECONDS', 1), (wc_wifi, 'LOST_SECONDS', .4), (wc_wifi, 'RETURN_SECONDS', 1), (wc_wifi, 'ANSWER_SECONDS', .1),
                (wc_wifi, 'internet', lambda *_: 'yes'), (wc_wifi, '_addresses', self.addresses),
                (wc_wifi.Trial, 'lease', self.new_lease), (wc_wifi.subprocess, 'run', self.command), (wc_resources, 'call', self.broker)):
            context = patch.object(target, name, value)
            context.start()
            self.addCleanup(context.stop)
        self.radio = Radio(self.root, dict(self.networks))
        self.addCleanup(self.radio.socket.close)
        self.commands, self.leases, self.busy, self.active = [], [], None, True
        wc_management.save(wc_management.supplicant('Home', SECRET))
        wc_management.select()
        wc_wifi.reload()

    def addresses(self, scopes=()):
        if 'link' in scopes:
            return [('eth0', 'fe80::7', True), ('wcmgmt0', 'fe80::5', True)]
        return [('usb0', '198.18.42.1', True), ('eth0', '192.0.2.7', True), ('wcmgmt0', '192.0.2.5', True)]

    def new_lease(self, _trial=None):
        self.lease += 1
        return self.lease

    def command(self, command, **_options):
        if command[1] == 'is-active':
            return subprocess.CompletedProcess(command, 0, 'active\n' if self.active else 'failed\n', '')
        self.commands.append(command)

    def broker(self, request, **_options):
        if request['op'] != 'status':
            self.leases.append(request)
        if request['op'] == 'status':
            return [{'owner': 'Packet capture', 'resources': ['phy0'], 'job': 'capture'}, {'owner': 'Wi-Fi network change', 'resources': ['phy1'], 'job': 'wifi-change'}]
        if request['op'] == 'acquire' and self.busy:
            raise wc_resources.BusyError(self.busy)
        return {'token': 'token'}

    ingress = {'usb': '198.18.42.1', 'ethernet': '192.0.2.7', 'wifi': '192.0.2.5'}

    def join(self, way='usb', name='Office', password=SECRET):
        wc_wifi.join(self.ingress[way], network=name.encode().hex(), password=password)
        self.assertEqual(self.commands[-1][:2], ['systemctl', 'start'])

    def work(self, *answers):
        """wc-wifi-change.service. `answers` are given as soon as the change is joined."""
        trial = threading.Thread(target=wc_wifi.run, daemon=True)
        trial.start()
        for action in answers:
            for _ in range(200):
                now = wc_wifi.change()
                if now['state'] == 'joined':
                    break
                time.sleep(.01)
            wc_wifi.answer(now['id'], action, self.ingress['usb'])
        trial.join(20)
        self.assertFalse(trial.is_alive())
        wc_wifi.restore()
        return wc_wifi.change()

    def assertBack(self, change, reason):
        self.assertEqual((change['state'], change['reason']), ('returned', reason))
        self.assertEqual(wc_management.saved(), (b'Home', True))
        self.assertEqual(wc_management.ACTIVE.resolve(), wc_management.SETTINGS)
        self.assertEqual(self.radio.name_, 'Home')
        self.assertFalse([path.name for path in (self.root / 'run').iterdir() if path.name not in ('active.conf', 'change.json')])


class Change(Sensor):
    def test_a_confirmed_network_replaces_the_old_one_and_nothing_else_does(self):
        self.join()
        self.assertEqual(wc_management.saved()[0], b'Home')
        before = wc_management.SETTINGS.read_text()
        seen = []
        save = wc_management.save
        with patch.object(wc_management, 'save', lambda text: (seen.append(wc_wifi.change()['state']), save(text))):
            change = self.work('keep')
        self.assertEqual((change['state'], seen), ('kept', ['joined']))
        self.assertEqual(wc_management.saved(), (b'Office', True))
        self.assertNotEqual(before, wc_management.SETTINGS.read_text())
        self.assertEqual(wc_management.ACTIVE.resolve(), wc_management.SETTINGS)
        self.assertEqual([entry['op'] for entry in self.leases], ['acquire', 'attach', 'finish'])
        self.assertEqual(self.leases[0]['resources'], ['phy1'])

    def test_every_other_end_goes_back(self):
        self.radio.networks['Weak'] = (WPA2, None)
        self.radio.networks['StrictWPA3'] = (WPA3, None)
        cases = {'password': dict(password='not the password'), 'likely-password': dict(name='StrictWPA3', password='not the password'),
                 'not-found': dict(name='Nowhere'), 'enterprise': dict(name='Work'),
                 'needs-password': dict(password=None), 'refused': dict(name='Weak', password=None)}
        for reason, request in cases.items():
            with self.subTest(reason):
                if reason == 'likely-password':
                    real_wpa3 = self.radio.join
                    self.radio.join = lambda: (real_wpa3(), 'StrictWPA3' in wc_management.ACTIVE.read_text() and [
                        self.radio.tell('<3>CTRL-EVENT-AUTH-REJECT 02:00:00:00:00:03 auth_type=3 auth_transaction=2 status_code=1') for _ in range(2)])[0]
                if reason == 'refused':
                    self.radio.networks['Weak'] = ('[ESS]', None)
                    real = self.radio.join
                    self.radio.join = lambda: (real(), 'Weak' in wc_management.ACTIVE.read_text() and self.radio.tell('<3>CTRL-EVENT-ASSOC-REJECT status_code=17'))[0]
                self.join(**request)
                self.assertBack(self.work(), reason)

    def test_go_back_answers_before_leaving_the_network(self):
        """A browser on the network being tried must receive the reply to `back` before wpa_supplicant leaves it."""
        self.join(way='wifi')
        trial = threading.Thread(target=wc_wifi.run, daemon=True)
        with patch.object(wc_wifi, 'SWITCH_AFTER', .3), patch.object(wc_wifi, 'ANSWER_SECONDS', 2):
            trial.start()
            for _ in range(200):
                now = wc_wifi.change()
                if now and now['state'] == 'joined':
                    break
                time.sleep(.01)
            reply = wc_wifi.answer(now['id'], 'back', self.ingress['wifi'])
            on_during_reply = self.radio.name_
            trial.join(20)
        self.assertFalse(trial.is_alive())
        wc_wifi.restore()
        self.assertEqual(reply['change']['state'], 'returning')
        self.assertEqual(on_during_reply, 'Office')
        self.assertBack(wc_wifi.change(), 'cancelled')

    def test_no_answer_and_go_back_now(self):
        self.join()
        self.assertBack(self.work(), 'not-confirmed')
        self.join()
        self.assertBack(self.work('back'), 'cancelled')

    def test_no_address(self):
        self.join()
        with patch.object(wc_wifi.Trial, 'lease', lambda _self: 'the one from before'):
            self.assertBack(self.work(), 'no-address')

    def test_a_network_that_goes_away_before_it_is_confirmed(self):
        self.join()
        with patch.object(wc_wifi, 'CONFIRM_SECONDS', 30):
            def gone():
                while wc_wifi.change()['state'] != 'joined':
                    time.sleep(.01)
                self.radio.name_ = None
            threading.Thread(target=gone, daemon=True).start()
            self.assertBack(self.work(), 'lost')

    def test_a_fault_in_the_service_itself_goes_back(self):
        self.join()
        with patch.object(wc_wifi, 'internet', side_effect=ValueError('no such thing')):
            self.assertBack(self.work(), 'stopped')

    def test_a_service_that_was_killed_leaves_the_way_back_to_its_cleanup(self):
        self.join()
        wc_management.select(self.root / 'run/trial.conf')
        wc_wifi.reload()
        self.assertEqual(self.radio.name_, 'Office')
        wc_wifi.restore()                                        # ExecStopPost, in a process of its own
        self.assertBack(wc_wifi.change(), 'stopped')

    def test_a_driver_that_hangs_does_not_keep_the_page_waiting(self):
        self.join()
        wc_management.select(self.root / 'run/trial.conf')
        with patch.object(wc_wifi, 'reload', side_effect=subprocess.TimeoutExpired('systemctl', 30)):
            wc_wifi.restore()
        wc_wifi.reload()                                         # the driver came back
        self.assertBack(wc_wifi.change(), 'stopped')
        self.join()                                              # and the next change is not refused
        self.assertEqual(self.work('keep')['state'], 'kept')

    def test_a_cleanup_that_was_killed_itself(self):
        self.join()
        self.active = False
        self.assertTrue(wc_wifi.change()['under_way'])           # systemd is just starting it
        later = time.monotonic() + wc_wifi.START_SECONDS + 1
        change = wc_wifi.change(clock=lambda: later)
        self.assertEqual((change['state'], change['reason'], change['under_way']), ('returned', 'stopped', False))
        self.active = True
        self.assertTrue(wc_wifi.change(clock=lambda: later)['under_way'])
        with patch.object(wc_wifi.subprocess, 'run', return_value=subprocess.CompletedProcess(['systemctl', 'is-active', wc_wifi.UNIT], 1, '', 'Failed to connect to bus\n')):
            self.assertTrue(wc_wifi.change(clock=lambda: later)['under_way'])
        self.active = False
        with patch.object(wc_wifi, 'START_SECONDS', -1):
            self.join()                                          # it was refused until the sensor was restarted
        self.active = True
        self.assertEqual(self.work('keep')['state'], 'kept')

    def test_a_change_that_ends_while_it_is_looked_at(self):
        """The service writes its end and goes while systemd is asked about it: the page said 'stopped'."""
        self.join()
        later = time.monotonic() + wc_wifi.START_SECONDS + 1
        def ended(command, **_options):
            wc_wifi._write('change.json', dict(wc_wifi._read('change.json'), state='returned', reason='cancelled', ended=later))
            return subprocess.CompletedProcess(command, 3, 'inactive\n', '')
        with patch.object(wc_wifi.subprocess, 'run', ended):
            change = wc_wifi.change(clock=lambda: later)
        self.assertEqual((change['state'], change['reason'], change['under_way']), ('returned', 'cancelled', False))

    def test_the_cleanup_has_more_time_than_a_driver_that_hangs_takes(self):
        unit = (ROOT / 'packaging/unified/runtime/wc-wifi-change.service').read_text()
        self.assertGreater(int(unit.split('TimeoutStopSec=')[1]), 5 + 30 + 10)

    def test_the_next_change_waits_for_the_cleanup_of_the_last(self):
        """An owner who corrects the password at once: the last cleanup removed the files of the new change."""
        self.join(password='not the password')
        wc_wifi.run()
        with self.assertRaises(wc_resources.BusyError):
            self.join()
        written = []
        with patch.object(wc_wifi, '_write', lambda name, value: written.append((name, value['state'], (self.root / 'run/trial.conf').exists()))):
            wc_wifi.restore()
        self.assertEqual(written, [('change.json', 'returned', False)])      # the last thing it does
        wc_wifi.restore()
        self.assertEqual(wc_wifi.change()['reason'], 'password')
        self.join()
        self.assertEqual(self.work('keep')['state'], 'kept')

    def test_the_cleanup_changes_nothing_after_a_good_end(self):
        self.join()
        self.work('keep')
        asked = self.radio.asked.count('RECONFIGURE')
        wc_wifi.restore()
        self.assertEqual((wc_wifi.change()['state'], self.radio.asked.count('RECONFIGURE')), ('kept', asked))

    def test_the_unit_runs_that_cleanup_however_it_ends(self):
        unit = (ROOT / 'packaging/unified/runtime/wc-wifi-change.service').read_text()
        self.assertIn('\nExecStopPost=/usr/bin/python3 /usr/local/lib/wc-unified/wc_wifi.py restore\n', unit)
        self.assertNotIn('[Install]', unit)

    def test_one_change_at_a_time(self):
        self.join()
        for refused in (lambda: self.join(name='Home'), wc_wifi.scan, lambda: wc_wifi.forget(self.ingress['usb'])):
            with self.assertRaises(wc_resources.BusyError):
                refused()
        change = self.work('keep')
        for action in ('keep', 'back'):
            with self.assertRaises(wc_resources.BusyError):
                wc_wifi.answer(change['id'], action, '')
        with self.assertRaises(wc_resources.BusyError):
            wc_wifi.answer('0' * 32, 'keep', '')

    def test_a_radio_that_is_in_use_is_not_taken(self):
        self.busy = 'Busy: System update; stop that job first'
        with self.assertRaisesRegex(wc_resources.BusyError, 'System update'):
            self.join()
        self.assertEqual((self.commands, wc_wifi.change(), self.radio.name_), ([], None, 'Home'))
        self.assertFalse((self.root / 'run/trial.conf').exists())

    def test_a_service_that_does_not_start_leaves_nothing_behind(self):
        with patch.object(wc_wifi.subprocess, 'run', side_effect=wc_wifi.subprocess.CalledProcessError(1, 'systemctl')):
            with self.assertRaises(wc_wifi.subprocess.CalledProcessError):
                self.join()
        self.assertEqual((wc_wifi.change(), self.leases[-1]['op']), (None, 'release'))
        self.assertFalse((self.root / 'run/trial.conf').exists())


class Page(Sensor):
    def test_who_has_to_confirm(self):
        """A browser on the cable reaches the sensor whatever the Wi-Fi does: it proves nothing for an owner elsewhere."""
        for started, looking, internet, wanted in (
                ('wifi', 'wifi', 'yes', 'auto'), ('wifi', 'usb', 'yes', 'ask'), ('wifi', 'ethernet', 'yes', 'ask'),
                ('usb', 'usb', 'yes', 'auto'), ('usb', 'wifi', 'sign-in', 'auto'), ('usb', 'usb', 'sign-in', 'ask'), ('usb', 'usb', 'no', 'auto')):
            with self.subTest((started, looking, internet)):
                wc_wifi._write('change.json', dict(id='1', state='joined', name='Office', internet=internet, deadline=time.monotonic() + 100, **{'from': started}))
                change = wc_wifi.status(self.ingress[looking])['change']
                self.assertEqual((change['confirm'], change['under_way']), (wanted, True))
                self.assertTrue(99 <= change['seconds_left'] <= 100)

    def test_a_browser_on_ethernet_may_forget_the_network_also_over_ipv6(self):
        with self.assertRaisesRegex(ValueError, 'using this network now'):
            wc_wifi.forget('fe80::5')
        self.assertIsNone(wc_wifi.forget('fe80::7')['saved'])

    def test_the_network_in_use_is_not_forgotten_over_itself(self):
        with self.assertRaisesRegex(ValueError, 'cut you off'):
            wc_wifi.forget(self.ingress['wifi'])
        self.assertEqual(wc_management.saved()[0], b'Home')
        state = wc_wifi.forget(self.ingress['usb'])
        self.assertEqual((state['saved'], self.radio.name_, wc_management.SETTINGS.exists()), (None, None, False))

    def test_refused_before_anything_is_touched(self):
        for request in (dict(network='00', password='short'), dict(network='00', password='with"a quote'), dict(name='x' * 33), dict(), dict(name='')):
            with self.subTest(request), self.assertRaises(ValueError):
                wc_wifi.join(self.ingress['usb'], **request)
        self.assertEqual((self.leases, self.commands, wc_wifi.change()), ([], [], None))

    def test_a_board_that_is_managed_over_a_cable_has_no_part_in_this(self):
        """Its radios are for measuring. A BE200 beside its monitor, or a card in spectrum mode, must never be raised."""
        asked = lambda: [command for command in self.radio.asked if command != 'DETACH']
        before = asked()
        with patch.object(wc_management, 'driver', lambda *_: None), patch.object(wc_management, 'interfaces', lambda *_: set()):
            for call in (wc_wifi.scan, lambda: wc_wifi.join('', name='Office'), lambda: wc_wifi.forget(self.ingress['usb'])):
                with self.assertRaisesRegex(ValueError, 'not managed over Wi-Fi'):
                    call()
            state = wc_wifi.status(self.ingress['ethernet'])
        self.assertEqual((state['supported'], state['arrived'], state['link']), (False, 'ethernet', None))
        self.assertEqual((asked(), self.commands, self.leases), (before, [], []))

    def test_a_radio_that_did_not_start_is_said_and_not_guessed(self):
        with patch.object(wc_management, 'interfaces', lambda *_: set()), self.assertRaisesRegex(ValueError, 'did not start'):
            wc_wifi.scan()
        self.radio.socket.close()
        (self.root / 'wcmgmt0').unlink()
        self.assertFalse(wc_wifi.status('')['radio'])
        with self.assertRaisesRegex(ValueError, 'still starting'):
            wc_wifi.scan()

    def test_what_the_change_would_cut_off_is_named(self):
        self.assertEqual(wc_wifi.status(self.ingress['wifi'])['jobs'], ['Packet capture'])
        with patch.object(wc_resources, 'call', side_effect=OSError):
            self.assertEqual(wc_wifi.status(self.ingress['wifi'])['jobs'], [])

    def test_the_country_is_the_one_in_force(self):
        parameter = self.root / 'ieee80211_regdom'
        with patch.object(wc_wifi.wc_settings, 'configured_country', return_value=None):
            self.assertIsNone(wc_wifi.country(parameter))
            for text, wanted in (('US\n', 'US'), ('00\n', None)):          # the image's own default, not "none"
                parameter.write_text(text)
                self.assertEqual(wc_wifi.country(parameter), wanted)
        with patch.object(wc_wifi.wc_settings, 'configured_country', return_value='DE'):
            self.assertEqual(wc_wifi.country(parameter), 'DE')

    def test_the_list(self):
        self.radio.networks = {'Home': (MIXED, None), '\\xf0\\x9f\\x8d\\x95 \\"Pizza\\"': (WPA3, None), '\\x00\\x00': (WPA2, None), '': (WPA2, None)}
        found = wc_wifi.scan()
        self.assertEqual(found['hidden'], 2)
        self.assertEqual({n['name']: (n['protection'], n['connected']) for n in found['networks']},
                         {'Home': ('WPA2 and WPA3', True), '🍕 "Pizza"': ('WPA3', False)})


class Internet(unittest.TestCase):
    """Something that answers in place of our own address is a sign-in page."""
    def ask(self, reply, lease='', found='wlancommander.com: 192.0.2.80\n'):
        asked = []

        class Web:
            def __enter__(self): return self
            def __exit__(self, *_): pass
            def settimeout(self, _): pass
            def setsockopt(self, _level, option, value): asked.append((option, value))
            def connect(self, address): asked.append(address)
            def sendall(self, data): asked.append(data)
            def recv(self, _): return reply.encode()

        class Done:
            stdout = found
        with tempfile.TemporaryDirectory() as folder, patch.object(wc_wifi, 'LEASES', Path(folder)), \
             patch.object(wc_wifi, 'socket_index', return_value='7'), patch.object(wc_wifi.socket, 'socket', Web):
            (Path(folder) / '7').write_text(lease)
            return wc_wifi.internet('wcmgmt0', run=lambda *_a, **_k: Done), asked

    def test_what_the_answer_means(self):
        for reply, wanted in (('HTTP/1.1 301 Moved Permanently\r\nDate: x\r\nLocation: https://wlancommander.com/\r\n\r\n', 'yes'),
                              ('HTTP/1.1 302 Found\r\nLocation: http://sign-in.example/?to=https://wlancommander.com/\r\n\r\n', 'sign-in'),
                              ('HTTP/1.1 302 Found\r\nLocation: https://wlancommander.com.example/\r\n\r\n', 'sign-in'), ('HTTP/1.1 200 OK\r\n\r\n', 'sign-in')):
            with self.subTest(reply):
                self.assertEqual(self.ask(reply)[0], wanted)
        self.assertEqual(self.ask('', lease='CAPTIVE_PORTAL=https://sign-in.example/\n')[0], 'sign-in')
        self.assertEqual(self.ask('', found='')[0], 'no')

    def test_it_goes_out_through_this_radio_and_says_nothing_about_the_sensor(self):
        asked = self.ask('')[1]
        self.assertEqual(asked, [(25, b'wcmgmt0\0'), ('192.0.2.80', 80), b'HEAD / HTTP/1.1\r\nHost: wlancommander.com\r\nConnection: close\r\n\r\n'])


class Names(unittest.TestCase):
    def test_names_as_wpa_supplicant_prints_them(self):
        for printed, raw in (('Lab', b'Lab'), (r'\xe2\x98\x95 caf\xc3\xa9', '☕ café'.encode()), (r'a\"b\\c', b'a"b\\c'), (r'\\x41', rb'\x41'),
                             (r'\n\r\t\e', b'\n\r\t\x1b'), ('', b''), (r'\x00', b'\0'), ('a=b', b'a=b')):
            self.assertEqual(wc_wifi.unescape(printed), raw)

    def test_a_name_cannot_turn_the_page_around(self):
        self.assertEqual(wc_wifi.shown('abc\u202edef\n'.encode()), 'abc\ufffddef\ufffd')
        self.assertEqual(wc_wifi.shown(b'\xff\xfe'), '\ufffd\ufffd')
        self.assertEqual(wc_wifi.shown('👨\u200d👩\u200d👧 ❤\ufe0f'.encode()), '👨\u200d👩\u200d👧 ❤\ufe0f')

    def test_what_a_network_asks_for(self):
        for flags, kind, protection in (
                (WPA2, 'password', 'WPA2'), (WPA3, 'password', 'WPA3'), (MIXED, 'password', 'WPA2 and WPA3'), ('[WPA2-FT/PSK-CCMP][ESS]', 'password', 'WPA2'),
                ('[RSN-SAE+FT/SAE-CCMP][ESS]', 'password', 'WPA3'), ('[WPA-PSK-TKIP][ESS]', 'password', 'WPA'), ('[WPA-PSK-TKIP][WPA2-PSK-CCMP][ESS]', 'password', 'WPA2'),
                ('[WPA2-EAP-CCMP][ESS]', 'enterprise', ''), ('[RSN-EAP-SHA256-CCMP][ESS]', 'enterprise', ''), ('[WPA2-EAP-SUITE-B-192-GCMP-256][ESS]', 'enterprise', ''),
                ('[ESS]', 'open', ''), ('[WPS][ESS]', 'open', ''), ('[WPA2-OWE-CCMP][ESS]', 'open', 'Encrypted'), ('[WEP][ESS]', 'old', '')):
            with self.subTest(flags):
                self.assertEqual((wc_wifi.kind(flags), wc_wifi.protection(flags)), (kind, protection))

    def test_access_points_of_one_network_are_one_line(self):
        station = lambda name, flags, level, mhz, number: dict(name=name, flags=flags, level=level, mhz=mhz, bssid=f'02:00:00:00:00:{number:02}')
        listed, hidden = wc_wifi.grouped([
            station(b'Lab', WPA2, -70, 2412, 1), station(b'Lab', WPA3, -50, 5180, 2), station(b'Lab', '[ESS]', -40, 6135, 3), station(b'', WPA2, -30, 2412, 4)], '02:00:00:00:00:01')
        self.assertEqual(hidden, 1)
        self.assertEqual([(n['kind'], n['signal_dbm'], n['bands'], n['access_points'], n['connected']) for n in listed],
                         [('open', -40, ['6'], 1, False), ('password', -50, ['2.4', '5'], 2, True)])     # one name, two networks

    def test_the_way_in(self):
        addresses = [('lo', '127.0.0.1', True), ('usb0', '198.18.42.1', True), ('wcmgmt0', '192.0.2.5', True), ('wcmgmt0', '2001:db8::5', True), ('enx0', '192.0.2.6', True), ('tailscale0', '100.64.0.1', True)]
        ways = {address: wc_wifi.arrived(address, addresses, {'wcmgmt0'}) for _, address, _ in addresses}
        self.assertEqual(list(ways.values()), ['screen', 'usb', 'wifi', 'wifi', 'ethernet', 'tailscale'])
        for unknown in ('', 'nonsense', '203.0.113.1'):
            self.assertEqual(wc_wifi.arrived(unknown, addresses, set()), 'other')       # not a way that stays

    def test_a_cable_over_an_address_of_the_link_only(self):
        # What `ip -j address` says for a browser that took fe80:: for the sensor's .local name.
        said = [{'ifname': 'eth0', 'flags': ['LOWER_UP'], 'addr_info': [{'local': '192.0.2.7', 'scope': 'global'}, {'local': 'fe80::7', 'scope': 'link'}]},
                {'ifname': 'wcmgmt0', 'flags': ['LOWER_UP'], 'addr_info': [{'local': '192.0.2.5', 'scope': 'global'}, {'local': 'fe80::5', 'scope': 'link'}]}]
        with patch.object(wc_wifi.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, json.dumps(said), '')):
            usual = wc_wifi._addresses()
            self.assertEqual([address for _, address, _ in usual], ['192.0.2.7', '192.0.2.5'])       # none to give to anybody
            for ingress, way in (('fe80::7', 'ethernet'), ('fe80::7%eth0', 'ethernet'), ('fe80::5', 'wifi'), ('fe80::9', 'other')):
                self.assertEqual(wc_wifi.arrived(ingress, usual, {'wcmgmt0'}), way, ingress)


class Portal(Sensor):
    def setUp(self):
        super().setUp()
        wc_portal.sessions.clear()
        self.client = TestClient(wc_portal.app, base_url='https://device.local')
        audit = patch.object(wc_portal.wc_integrations, 'audit')
        self.audit = audit.start()
        self.addCleanup(audit.stop)

    def sign_in(self):
        sid, csrf = wc_portal._new_session()
        self.client.cookies.set('wc_session', sid)
        return {'Origin': 'https://device.local', 'X-WC-CSRF': csrf, 'X-WC-Ingress': self.ingress['usb']}

    def test_a_sensor_that_is_not_set_up_yet_offers_nothing_of_this(self):
        with patch.object(wc_portal.wc_identity, 'read_state', return_value={'mode': 'setup'}):
            for method, path in (('GET', ''), ('POST', '/scan'), ('POST', '/join'), ('POST', '/keep'), ('POST', '/back'), ('DELETE', '/network')):
                reply = self.client.request(method, wc_portal.API + '/device/wifi' + path, json={'name': 'Office'} if method == 'POST' else None,
                                            headers={'Origin': 'https://device.local', 'X-WC-Ingress': '198.18.42.1'})
                self.assertEqual(reply.status_code, 401, path)
                self.assertNotIn('Home', reply.text)
        self.assertEqual((self.commands, self.leases), ([], []))

    def test_no_answer_and_no_file_outside_holds_the_password(self):
        headers, path = self.sign_in(), wc_portal.API + '/device/wifi'
        replies = [self.client.post(path + '/join', json=body, headers=headers) for body in (
            {'name': 'Office', 'password': 'short 1'}, {'name': 'Office', 'password': SECRET + '"'}, {'name': 'Office', 'password': SECRET * 20},
            {'network': b'Office'.hex(), 'password': SECRET})]
        self.assertEqual([reply.status_code for reply in replies], [400, 400, 400, 200])
        replies.append(self.client.get(path, headers=headers))
        self.assertEqual(replies[-1].json()['change']['name'], 'Office')
        self.assertEqual(replies[-1].json()['saved'], {'name': 'Home', 'password': True})
        self.assertEqual(replies[-1].headers['cache-control'], 'no-store')
        self.assertFalse([reply.text for reply in replies if SECRET in reply.text or 'short 1' in reply.text])
        self.assertNotIn(SECRET, (self.root / 'run/change.json').read_text() + (self.root / 'run/request.json').read_text() + repr(self.commands) + repr(self.audit.mock_calls))
        self.assertEqual({path.stat().st_mode & 0o777 for path in (self.root / 'run').glob('*.*') if not path.is_symlink()}, {0o600})
        self.assertEqual((self.root / 'run').stat().st_mode & 0o777, 0o700)

    def test_a_second_browser_is_told_that_a_change_is_under_way(self):
        headers = self.sign_in()
        first = self.client.post(wc_portal.API + '/device/wifi/join', json={'name': 'Office', 'password': SECRET}, headers=headers)
        second = self.client.post(wc_portal.API + '/device/wifi/join', json={'name': 'Home', 'password': SECRET}, headers=headers)
        self.assertEqual((first.status_code, second.status_code), (200, 409))
        self.assertIn('already' if 'already' in second.text else 'changing', second.json()['detail'])


if __name__ == '__main__':
    unittest.main()
