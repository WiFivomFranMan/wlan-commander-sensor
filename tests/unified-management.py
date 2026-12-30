#!/usr/bin/env python3
"""The management radio is never a capture resource, and its credentials stay off CONFIGFS."""
from pathlib import Path
import sys
import os
import tempfile
import unittest
from unittest.mock import patch

BASE = Path(__file__).resolve().parents[1] / 'packaging/unified'
sys.path.insert(0, str(BASE))
sys.path.insert(0, str(BASE / 'runtime'))
import wc_capabilities
import wc_identity
import wc_management
import wc_mode_plan


def fake_sysfs(root, radios):
    """radios: {phy: (driver, interface)} with the usual sysfs symlink shape."""
    for phy, (driver, iface) in radios.items():
        device = root / 'devices' / phy
        (root / 'bus/drivers' / driver).mkdir(parents=True, exist_ok=True)
        device.mkdir(parents=True)
        (device / 'driver').symlink_to(root / 'bus/drivers' / driver)
        (root / 'class/ieee80211').mkdir(parents=True, exist_ok=True)
        (root / 'class/ieee80211' / phy).mkdir()
        (root / 'class/ieee80211' / phy / 'device').symlink_to(device)
        net = root / 'class/net' / iface
        net.mkdir(parents=True)
        (net / 'phy80211').symlink_to(root / 'class/ieee80211' / phy)
        (net / 'device').symlink_to(device)


class ManagementRadio(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.sys = self.root / 'sys'
        fake_sysfs(self.sys, {'phy0': ('iwlwifi', 'wlan0'), 'phy1': ('aic8800_fdrv', 'wcmgmt0')})
        self.marker = self.root / 'management-driver'

    def tearDown(self):
        self.tmp.cleanup()

    def test_the_management_link_comes_back_after_its_supplicant_ends_cleanly(self):
        # The program execs wpa_supplicant: stopped by another program it ends with success.
        unit = (BASE / 'runtime/wc-management-wifi.service').read_text().splitlines()
        self.assertIn('Restart=always', unit)
        for line in ('RestartPreventExitStatus', 'SuccessExitStatus'):
            self.assertIn(f'{line}={wc_management.NOTHING_TO_DO}', unit)

    def test_without_a_management_radio_it_ends_for_good(self):
        with patch.object(wc_management.os, 'geteuid', return_value=0), patch.object(wc_management, 'driver', return_value=None), \
                self.assertRaises(SystemExit) as ended:
            wc_management.main()
        self.assertEqual(ended.exception.code, wc_management.NOTHING_TO_DO)

    def test_only_the_marked_driver_is_management(self):
        self.assertEqual(wc_management.phys(self.sys, self.marker), set())
        self.marker.write_text('aic8800_fdrv\n')
        self.assertEqual(wc_management.phys(self.sys, self.marker), {'phy1'})
        self.assertEqual(wc_management.interfaces(self.sys, self.marker), {'wcmgmt0'})

    def test_inventory_never_offers_the_management_radio(self):
        class Done:
            returncode = 1
            stdout = ''
        radios = wc_capabilities.radio_inventory(self.sys, run=lambda *a, **k: Done(), management={'phy1'})
        self.assertEqual([r['resource'] for r in radios], ['phy0'])
        radios = wc_capabilities.radio_inventory(self.sys, run=lambda *a, **k: Done(), management=set())
        self.assertEqual([r['resource'] for r in radios], ['phy0', 'phy1'])

    def test_mode_plans_cannot_take_it(self):
        original = wc_management.interfaces
        wc_management.interfaces = lambda: {'wcmgmt0'}
        try:
            with self.assertRaises(ValueError):
                wc_mode_plan.interface('wcmgmt0')
            self.assertEqual(wc_mode_plan.interface('wlan0'), 'wlan0')
        finally:
            wc_management.interfaces = original

    def test_board_driver_table(self):
        self.assertEqual(wc_management.DRIVERS, {'radxa-cubie-a7z': 'aic8800_fdrv', 'radxa-cubie-a7s': 'aic8800_fdrv'})


class Credentials(unittest.TestCase):
    def test_card_format(self):
        self.assertEqual(wc_management.parse_card('WLAN Commander Wi-Fi\nSSID: Lab IOT\nPassphrase: correct horse\n'),
                         ('Lab IOT', 'correct horse'))
        self.assertEqual(wc_management.parse_card('WLAN Commander Wi-Fi\nSSID: Open\n'), ('Open', None))
        for bad in ('SSID: x\n', 'WLAN Commander Wi-Fi\nSSID: x\nPassphrase: short\n',
                    'WLAN Commander Wi-Fi\nSSID: a\tb\nPassphrase: 12345678\n',
                    'WLAN Commander Wi-Fi\nSSID: ' + 'x' * 33 + '\n'):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                wc_management.parse_card(bad)

    def test_a_file_from_any_text_editor_is_read(self):
        for text in ('\ufeffWLAN Commander Wi-Fi\nSSID: Lab\nPassphrase: correct horse',      # Notepad, no last line end
                     'WLAN Commander Wi-Fi \nSSID: Lab\nPassphrase: correct horse\n\n\n'):
            self.assertEqual(wc_management.parse_card(text), ('Lab', 'correct horse'))
        self.assertEqual(wc_management.parse_card('WLAN Commander Wi-Fi\nSSID: Open'), ('Open', None))
        for bad in ('WLAN Commander Wi-Fi\nSSID: Lab\nPassphrase: 12345678\nCountry: US\n',
                    'WLAN Commander Wi-Fi\nSSID: Lab\n\nPassphrase: short\n'):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                wc_management.parse_card(bad)

    def test_supplicant_text(self):
        text = wc_management.supplicant('Lab', '12345678')
        first, second = text.split('network={')[1:]
        for block in (first, second):
            self.assertIn('\tssid="Lab"\n\tscan_ssid=1\n\tpsk="12345678"\n', block)       # a hidden network, too
        self.assertIn('priority=1', first)                       # WPA2 where there is a choice, as before
        self.assertNotIn('SAE', first)
        self.assertIn('key_mgmt=SAE', second)
        plain, encrypted = wc_management.supplicant('Open', None).split('network={')[1:]
        self.assertIn('key_mgmt=NONE', plain)
        self.assertIn('key_mgmt=OWE', encrypted)                 # an open network that encrypts, and nothing else open
        self.assertNotIn('NONE', text)                           # a password never ends on an open network of that name

    def test_unusual_names_and_passphrases(self):
        # wpa_supplicant takes a # behind a second quote for a comment, so a quote never goes in as it is.
        text = 'WLAN Commander Wi-Fi\nSSID: Bob\'s "5G" \\o/ #2\nPassphrase: a\\b#c d%e\n'
        ssid, passphrase = wc_management.parse_card(text)
        self.assertEqual((ssid, passphrase), ('Bob\'s "5G" \\o/ #2', 'a\\b#c d%e'))
        config = wc_management.supplicant(ssid, passphrase)
        self.assertIn('\tssid=' + ssid.encode().hex() + '\n', config)
        self.assertIn('\tpsk="a\\b#c d%e"\n', config)
        with self.assertRaisesRegex(ValueError, 'double quote'):
            wc_management.parse_card('WLAN Commander Wi-Fi\nSSID: Lab\nPassphrase: a"b45678\n')

    def test_what_wpa_supplicant_would_not_start_with_is_refused_before(self):
        # 63 letters with an accent are 126 bytes: the file is refused as a whole and the sensor has no network at all.
        for passphrase, fine in (('é' * 31, True), ('é' * 32, False), ('é' * 63, False), ('x' * 63, True), ('x' * 7, False)):
            with self.subTest(passphrase=passphrase):
                if fine:
                    wc_management.check('Lab', passphrase)
                else:
                    with self.assertRaisesRegex(ValueError, '8 to 63'):
                        wc_management.check('Lab', passphrase)
        for name in ('', 'x' * 33, '☕' * 11, 'a\nb', 'a\x00b'):
            with self.subTest(name=name), self.assertRaises(ValueError):
                wc_management.check(name, None)
        family = '\U0001F468\u200d\U0001F469\u200d\U0001F467 home'
        self.assertEqual(wc_management.parse_card(f'WLAN Commander Wi-Fi\nSSID: {family}\n')[0], family)

    def test_a_space_nobody_sees_is_said_instead_of_a_sensor_that_never_joins(self):
        for text in ('SSID: Lab \nPassphrase: 12345678', 'SSID:  Lab\nPassphrase: 12345678', 'SSID: Lab\nPassphrase: 12345678 \n', 'SSID: Lab '):
            with self.subTest(text), self.assertRaisesRegex(ValueError, 'starts or ends with a space'):
                wc_management.parse_card('WLAN Commander Wi-Fi\n' + text)
        wc_management.check(' Lab ', '12345678 ')                 # chosen on the page, where it is meant

    def test_a_saved_name_is_read_back_and_the_passphrase_is_not(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings = Path(tmp) / 'management-wifi.conf'
            self.assertIsNone(wc_management.saved(settings))
            for name in ('Lab', 'Bob\'s "5G" ☕ \\o/ #2', '☕' * 10 + 'ab', ' spaces ', b'\xff\xfe\x00raw', 'abcd', 'psk=12345678'):
                raw = name if isinstance(name, bytes) else name.encode()
                for passphrase in ('correct horse', None):
                    with self.subTest(name=name, passphrase=passphrase):
                        settings.write_text(wc_management.supplicant(name, passphrase), encoding='utf-8')
                        self.assertEqual(wc_management.saved(settings), (raw, bool(passphrase)))


class Selection(unittest.TestCase):
    """wpa_supplicant reads ACTIVE. Only a confirmed network is ever in /data/settings."""
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        for name, value in (('SETTINGS', self.root / 'data/management-wifi.conf'), ('RUNTIME', self.root / 'run'), ('ACTIVE', self.root / 'run/active.conf')):
            context = patch.object(wc_management, name, value)
            context.start()
            self.addCleanup(context.stop)
        wc_management.SETTINGS.parent.mkdir()

    def start(self):
        """main() up to the moment it becomes wpa_supplicant: the file it would read."""
        with patch.object(os, 'geteuid', return_value=0), patch.object(wc_management, 'driver', return_value='aic8800_fdrv'), \
             patch.object(wc_management, 'interfaces', return_value={'wcmgmt0'}), \
             patch.object(wc_management, 'import_card', return_value=self.imported), patch.object(os, 'execv') as become:
            wc_management.main()
        command = become.call_args.args[1]
        self.assertEqual(command[-2:], ['-c', str(wc_management.ACTIVE)])
        return wc_management.ACTIVE.read_text()

    imported = False

    def test_without_a_network_it_runs_all_the_same(self):
        self.assertNotIn('network=', self.start())
        self.assertIn('ctrl_interface=', self.start())           # so that the page can ask what is in range
        wc_management.save(wc_management.supplicant('Lab', '12345678'))
        self.assertIn('"Lab"', self.start())

    def test_a_restart_goes_on_with_the_trial_and_a_power_cut_does_not(self):
        wc_management.save(wc_management.supplicant('Old', '12345678'))
        self.start()
        trial = wc_management.RUNTIME / 'trial.conf'
        trial.write_text(wc_management.supplicant('New', '12345678'))
        wc_management.select(trial)
        self.assertIn('"New"', self.start())                     # wpa_supplicant fell over and systemd starts it again
        for path in wc_management.RUNTIME.iterdir():             # /run after a power cut
            path.unlink()
        self.assertIn('"Old"', self.start())

    def test_the_file_on_the_card_always_wins(self):
        wc_management.save(wc_management.supplicant('Card', '12345678'))
        trial = wc_management.RUNTIME / 'trial.conf'
        wc_management.select()
        trial.write_text(wc_management.supplicant('New', '12345678'))
        wc_management.select(trial)
        self.imported = True
        self.assertIn('"Card"', self.start())

    def test_saving_and_forgetting_reach_the_disk_before_they_return(self):
        synced, real = [], os.fsync
        with patch.object(os, 'fsync', lambda fd: (synced.append(os.fstat(fd).st_ino), real(fd))[1]):
            wc_management.save('x')
            self.assertEqual(synced, [wc_management.SETTINGS.stat().st_ino, wc_management.SETTINGS.parent.stat().st_ino])
            wc_management.forget()
        self.assertEqual(synced[-1], wc_management.SETTINGS.parent.stat().st_ino)
        self.assertFalse(wc_management.SETTINGS.exists())
        wc_management.forget()


class Import(unittest.TestCase):

    def test_what_nobody_can_see_in_the_file_is_named(self):
        # Each was accepted, never joined, and the file was erased from the card.
        for lines, reason in (('SSID: Lab \nPassphrase: password1', 'network name starts or ends with a space'),
                              ('SSID:  Lab\nPassphrase: password1', 'network name starts or ends with a space'),
                              ('SSID: Lab\nPassphrase: password1 ', 'passphrase starts or ends with a space'),
                              ('SSID: Lab\nPassphrase: ' + '\u00e4' * 32, '8 to 63 characters; letters with accents')):
            with self.subTest(lines), self.assertRaisesRegex(ValueError, reason):
                wc_management.parse_card('WLAN Commander Wi-Fi\n' + lines + '\n')
        self.assertEqual(wc_management.parse_card('WLAN Commander Wi-Fi\nSSID: My Lab\nPassphrase: two words\n'),
                         ('My Lab', 'two words'))
    def setUp(self):
        card = patch.object(wc_identity, 'own_card', return_value='/dev/sda1', create=True)
        self.own_card = card.start()
        self.addCleanup(card.stop)

    def test_import_moves_the_secret_off_configfs(self):
        with tempfile.TemporaryDirectory() as tmp:
            mount, settings = Path(tmp) / 'card', Path(tmp) / 'management-wifi.conf'
            mount.mkdir()
            (mount / 'wc-wifi.txt').write_text('WLAN Commander Wi-Fi\nSSID: Lab\nPassphrase: 12345678\n')
            calls = []
            imported = wc_management.import_card(run=lambda cmd, **k: calls.append(cmd[0]),
                                                 settings=settings, mount=mount)
            self.assertTrue(imported)
            self.assertFalse((mount / 'wc-wifi.txt').exists())
            self.assertEqual(settings.stat().st_mode & 0o777, 0o600)
            self.assertIn('psk="12345678"', settings.read_text())
            self.assertEqual(calls, ['mount', 'umount'])
            self.assertFalse(wc_management.import_card(run=lambda cmd, **k: None, settings=settings, mount=mount))

    def test_import_zeroes_the_passphrase_before_unlinking(self):
        # FAT unlink only frees clusters; a second link to the same data shows
        # what is left behind on the card.
        with tempfile.TemporaryDirectory() as tmp:
            mount, settings = Path(tmp) / 'card', Path(tmp) / 'management-wifi.conf'
            mount.mkdir()
            text = 'WLAN Commander Wi-Fi\nSSID: Lab\nPassphrase: 12345678\n'
            (mount / 'wc-wifi.txt').write_text(text)
            os.link(mount / 'wc-wifi.txt', Path(tmp) / 'witness')
            wc_management.import_card(run=lambda cmd, **k: None, settings=settings, mount=mount)
            self.assertEqual((Path(tmp) / 'witness').read_bytes(), bytes(len(text)))

    def test_a_bad_card_is_kept_and_nothing_is_written(self):
        with tempfile.TemporaryDirectory() as tmp:
            mount, settings = Path(tmp) / 'card', Path(tmp) / 'management-wifi.conf'
            mount.mkdir()
            (mount / 'wc-wifi.txt').write_text('garbage\n')
            calls = []
            with self.assertRaises(ValueError):
                wc_management.import_card(run=lambda cmd, **k: calls.append(cmd[0]), settings=settings, mount=mount)
            self.assertTrue((mount / 'wc-wifi.txt').exists())
            self.assertFalse(settings.exists())
            self.assertEqual(calls, ['mount', 'umount'])

    def test_the_card_says_why_a_file_was_not_used_until_a_good_one_is(self):
        with tempfile.TemporaryDirectory() as tmp:
            mount, settings = Path(tmp) / 'card', Path(tmp) / 'management-wifi.conf'
            mount.mkdir()
            problem = mount / 'WC-WIFI-PROBLEM.TXT'
            for content, reason in ((b'WLAN Commander Wi-Fi\nSSID: Lab\nPassphrase: short\n', '8 to 63 characters'),
                                    ('WLAN Commander Wi-Fi\n'.encode('utf-16'), 'not plain UTF-8 text')):
                (mount / 'wc-wifi.txt').write_bytes(content)
                with self.assertRaises(ValueError):
                    wc_management.import_card(run=lambda cmd, **k: None, settings=settings, mount=mount)
                self.assertIn(reason, problem.read_text())
                self.assertNotIn('Lab', problem.read_text())
            (mount / 'wc-wifi.txt').write_text('WLAN Commander Wi-Fi\nSSID: Lab\nPassphrase: 12345678\n')
            self.assertTrue(wc_management.import_card(run=lambda cmd, **k: None, settings=settings, mount=mount))
            self.assertEqual(list(mount.iterdir()), [])

    def test_only_the_card_this_sensor_runs_from_is_read(self):
        # A USB stick named CONFIGFS can take /dev/disk/by-label/CONFIGFS. This runs at every start,
        # so a stick could move a sensor that is in use to another network.
        with tempfile.TemporaryDirectory() as tmp:
            mount, settings = Path(tmp) / 'card', Path(tmp) / 'management-wifi.conf'
            mount.mkdir()
            (mount / 'wc-wifi.txt').write_text('WLAN Commander Wi-Fi\nSSID: Lab\nPassphrase: 12345678\n')
            calls = []
            wc_management.import_card(run=lambda cmd, **k: calls.append(cmd), settings=settings, mount=mount)
            self.assertEqual(calls[0][-2:], ['/dev/sda1', str(mount)])

    def test_an_unknown_card_is_not_replaced_by_another_disk(self):
        self.own_card.return_value = None
        with tempfile.TemporaryDirectory() as tmp:
            mount, settings = Path(tmp) / 'card', Path(tmp) / 'management-wifi.conf'
            mount.mkdir()
            (mount / 'wc-wifi.txt').write_text('WLAN Commander Wi-Fi\nSSID: Lab\nPassphrase: 12345678\n')
            settings.write_text('in use\n')
            calls = []
            with self.assertRaises(OSError):
                wc_management.import_card(run=lambda cmd, **k: calls.append(cmd), settings=settings, mount=mount)
            self.assertEqual((calls, settings.read_text()), ([], 'in use\n'))


if __name__ == '__main__':
    unittest.main()
