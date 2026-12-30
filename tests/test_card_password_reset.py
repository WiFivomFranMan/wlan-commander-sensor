#!/usr/bin/env python3
"""A WC-RESET folder on the sensor's own card asks for setup again, once, and keeps the data.

The card is a directory here and mount only records its arguments. The FAT directory reader runs on
real FAT12 and FAT16 bytes made in memory.
"""
import json
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'packaging/unified/runtime'))
import wc_identity as identity  # noqa: E402

OLD = 'wlanpi:$old:20000:0:99999:7:::'
OWN_CARD = '/dev/mmcblk0p1'


class PowerCut(BaseException):
    """Not an Exception: nothing in the sensor may catch it and tidy up."""


class Sensor:
    """A sensor that is set up, with its card. Every start of the sensor is one initialize()."""

    def __init__(self, test, directory):
        base = Path(directory)
        self.card, self.data, self.settings = base / 'card', base / 'data/identity', base / 'data/settings'
        for path in (self.card, self.data, self.settings, base / 'data/home'):
            path.mkdir(parents=True)
        self.shadow = base / 'shadow'
        self.shadow.write_text(OLD + '\n')
        (self.settings / 'login-shadow').write_text(OLD + '\n')
        (self.settings / 'management-wifi.conf').write_text('owner setting\n')
        (base / 'data/home/capture.pcap').write_text('owner capture\n')
        (self.data / 'wc-setup.json').write_text('{"mode": "configured", "configured_at": 1}\n')
        (self.card / 'autoboot.txt').write_text('[all]\n')
        self.commands, self.mount_error, self.enabled, self.passwords = [], None, set(), []
        for item in (
                patch.object(identity, 'DATA', self.data),
                patch.object(identity, 'SETTINGS', self.settings),
                patch.object(identity, 'SETUP', self.data / 'wc-setup.json'),
                patch.object(identity, 'SECRETS', self.data / 'wc-setup-secrets.json'),
                patch.object(identity, 'FACTORY', self.data / 'wc-factory-login'),
                patch.object(identity, 'SHADOW', self.shadow),
                patch.object(identity, 'PERSISTENT_SHADOW', self.settings / 'login-shadow'),
                patch.object(identity, 'CARD_MOUNT', self.card),
                patch.object(identity.os, 'geteuid', return_value=0),
                patch.object(identity, '_tls_identity'),
                patch.object(identity, '_fingerprint', return_value='FAKEFINGERPRINT'),
                patch.object(identity, 'set_password', side_effect=self.set_password),
                patch.object(identity, 'password_matches',
                             side_effect=lambda password, line: line.split(':')[1] == '$' + password),
                patch.object(identity.subprocess, 'run', side_effect=self.run),
                patch.object(identity, 'own_card', return_value=OWN_CARD, create=True),
                patch.object(identity, '_card_names', side_effect=self.names, create=True)):
            item.start()
            test.addCleanup(item.stop)
        self.base = base

    def run(self, command, **_):
        self.commands.append(command)
        if command[0] == 'mount' and self.mount_error:
            raise subprocess.CalledProcessError(32, command)
        code = 1 if command[:2] == ['systemctl', 'is-enabled'] and command[-1] not in self.enabled else 0
        return subprocess.CompletedProcess(command, code, '', '')

    def set_password(self, password):
        self.passwords.append(password)
        line = 'wlanpi:$' + password + ':20001:0:99999:7:::\n'
        self.shadow.write_text(line)
        (self.settings / 'login-shadow').write_text(line)

    def names(self, device):
        assert device == OWN_CARD, device
        return [path.name.upper() for path in self.card.iterdir()]

    def ask(self):
        folder = self.card / 'WC-RESET'
        folder.mkdir()
        (folder / '.DS_Store').write_text('left by Finder')

    def start(self):
        # What the initramfs does at every start: the saved login wins.
        self.shadow.write_text((self.settings / 'login-shadow').read_text())
        return identity.initialize()

    @property
    def old_password_works(self):
        return (self.settings / 'login-shadow').read_text() == OLD + '\n'

    def mounts(self):
        return [command for command in self.commands if command[0] == 'mount']

    def tree(self):
        data = self.base / 'data'
        return {str(path.relative_to(data)): path.read_text() for path in data.rglob('*') if path.is_file()}


class CardPasswordReset(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.sensor = Sensor(self, directory.name)

    def card_code(self):
        return (self.sensor.card / 'WC-SETUP.TXT').read_text().split('Code: ')[1].split('\n')[0]

    def test_a_reset_folder_asks_for_setup_again_and_the_code_sets_a_new_password(self):
        self.sensor.ask()
        self.assertEqual(self.sensor.start()['mode'], 'setup')
        self.assertFalse(self.sensor.old_password_works)
        self.assertFalse((self.sensor.card / 'WC-RESET').exists())
        code = self.card_code()
        self.assertEqual(identity.setup_code(), code)
        with self.assertRaises(ValueError):
            identity.claim_with_code('A' * 26, 'a-new-password')
        identity.claim_with_code(code, 'a-new-password')
        self.assertEqual(identity.read_state()['mode'], 'configured')
        self.assertEqual(self.sensor.passwords[-1], 'a-new-password')
        self.assertEqual([path.name for path in self.sensor.card.iterdir()], ['autoboot.txt'])

    def test_a_text_file_with_that_name_works_too(self):
        (self.sensor.card / 'WC-RESET.txt').write_text('please')
        self.assertEqual(self.sensor.start()['mode'], 'setup')
        self.assertFalse((self.sensor.card / 'WC-RESET.txt').exists())

    def test_the_text_on_the_card_names_this_sensor(self):
        self.sensor.ask()
        self.sensor.start()
        text = (self.sensor.card / 'WC-SETUP.TXT').read_text()
        self.assertIn('https://' + identity.os.uname().nodename.split('.')[0] + '.local/', text)

    def test_the_request_works_once(self):
        self.sensor.ask()
        self.sensor.start()
        code = identity.setup_code()
        self.assertEqual(self.sensor.start()['mode'], 'setup')
        self.assertEqual(identity.setup_code(), code, 'a restart before the new password must not change the code')
        identity.claim_with_code(code, 'a-new-password')
        saved = self.sensor.tree()
        for _ in range(3):
            self.assertEqual(self.sensor.start()['mode'], 'configured')
        self.assertEqual(self.sensor.tree(), saved)

    def test_only_the_login_changes_on_the_data_partition(self):
        before = self.sensor.tree()
        self.sensor.ask()
        self.sensor.start()
        identity.claim_with_code(identity.setup_code(), 'a-new-password')
        after = self.sensor.tree()
        self.assertEqual({name for name in before.keys() | after.keys() if before.get(name) != after.get(name)
                          and not name.endswith('.lock')},
                         {'identity/wc-setup.json', 'settings/login-shadow'})

    def test_a_reset_never_looks_like_a_new_sensor(self):
        # wc-first-config reads the card's bundle, which can add SSH keys, only while the factory
        # marker exists and the setup record does not.
        self.sensor.ask()
        seen = []
        atomic = identity.atomic

        def watch(path, *args, **kwargs):
            seen.append((identity.SETUP.exists(), identity.FACTORY.exists()))
            return atomic(path, *args, **kwargs)
        with patch.object(identity, 'atomic', side_effect=watch):
            self.sensor.start()
        self.assertTrue(seen)
        self.assertEqual(set(seen), {(True, False)})

    def test_an_ordinary_start_does_not_mount_the_card_or_write(self):
        # The updater refuses to work on a CONFIGFS that is mounted.
        before = self.sensor.tree()
        self.assertEqual(self.sensor.start()['mode'], 'configured')
        self.assertEqual(self.sensor.mounts(), [])
        self.assertEqual(self.sensor.tree(), before)

    def test_an_old_setup_seed_on_the_card_is_not_a_request(self):
        # Seeds are left behind on some cards; an update must not lock those owners out.
        (self.sensor.card / 'WC-SEED.TXT').write_text('WLAN Commander setup seed\nCode: ' + 'A' * 26 + '\n')
        (self.sensor.card / 'WC-SETUP.TXT').write_text('old')
        self.assertEqual(self.sensor.start()['mode'], 'configured')
        self.assertTrue(self.sensor.old_password_works)

    def test_nothing_changes_when_the_request_cannot_be_deleted(self):
        self.sensor.ask()
        with patch.object(identity, '_clear_reset_request', create=True):
            for _ in range(2):
                self.assertEqual(self.sensor.start()['mode'], 'configured')
        self.assertTrue(self.sensor.mounts(), 'the request was never looked at')
        self.assertTrue(self.sensor.old_password_works)
        self.assertIsNone(identity.setup_code())
        self.assertFalse((self.sensor.card / 'WC-SETUP.TXT').exists(), 'a code that does not work was left on the card')

    def test_a_card_that_cannot_be_written_never_stops_the_start(self):
        self.sensor.ask()
        self.sensor.mount_error = True
        self.assertEqual(self.sensor.start()['mode'], 'configured')
        self.assertTrue(self.sensor.mounts(), 'the request was never looked at')
        self.assertTrue(self.sensor.old_password_works)
        self.sensor.mount_error = None
        self.assertEqual(self.sensor.start()['mode'], 'setup', 'the request waits for a start that can handle it')

    def test_a_failed_delete_leaves_no_code_on_the_card(self):
        self.sensor.ask()
        with patch.object(identity, '_clear_reset_request', side_effect=OSError('I/O error'), create=True) as clear:
            self.assertEqual(self.sensor.start()['mode'], 'configured')
            clear.assert_called()
        self.assertTrue(self.sensor.old_password_works)
        self.assertFalse((self.sensor.card / 'WC-SETUP.TXT').exists())

    def test_an_unreadable_card_never_stops_the_start(self):
        for error in (OSError('I/O error'), ValueError('not a FAT'), struct.error('short')):
            with self.subTest(error), patch.object(identity, '_card_names', side_effect=error, create=True) as read:
                self.assertEqual(self.sensor.start()['mode'], 'configured')
                read.assert_called()

    def test_the_old_password_goes_although_chpasswd_failed_once(self):
        # Seen in a virtual machine on a busy computer: chpasswd ran into its time limit. The sensor asked
        # for setup, and the forgotten password still worked over SSH.
        self.sensor.ask()
        real, tries = self.sensor.set_password, []

        def slow(password):
            tries.append(password)
            if len(tries) == 1:
                raise subprocess.TimeoutExpired(['chpasswd'], 45)
            real(password)
        with patch.object(identity, 'set_password', side_effect=slow):
            self.assertEqual(self.sensor.start()['mode'], 'setup')
        self.assertFalse(self.sensor.old_password_works)
        self.assertEqual(tries, [identity.initial_password()] * 2)

    def test_a_power_cut_at_any_point_leaves_a_way_in(self):
        self.sensor.ask()
        reached = 0
        for cut in range(1, 40):
            with tempfile.TemporaryDirectory() as directory:
                sensor = Sensor(self, directory)
                sensor.ask()
                count = 0

                def step(real):
                    def call(*args, **kwargs):
                        nonlocal count
                        result = real(*args, **kwargs)
                        count += 1
                        if count == cut:
                            raise PowerCut()
                        return result
                    return call
                with patch.object(identity, 'atomic', side_effect=step(identity.atomic)), \
                        patch.object(identity, 'set_password', side_effect=step(sensor.set_password)), \
                        patch.object(identity.subprocess, 'run', side_effect=step(sensor.run)), \
                        patch.object(identity, '_clear_reset_request',
                                     side_effect=step(identity._clear_reset_request)):
                    try:
                        sensor.start()
                    except PowerCut:
                        reached += 1
                    else:
                        break
                state = sensor.start()
                if state['mode'] == 'configured':
                    self.assertTrue(sensor.old_password_works, f'cut {cut}: no password and no code')
                else:
                    self.assertEqual(identity.setup_code(), (sensor.card / 'WC-SETUP.TXT').read_text()
                                     .split('Code: ')[1].split('\n')[0], f'cut {cut}: the card holds another code')
                    self.assertFalse(sensor.old_password_works, f'cut {cut}: the forgotten password still works')
                self.assertFalse((sensor.card / 'WC-RESET').exists() and state['mode'] == 'setup',
                                 f'cut {cut}: the request would run again')
        self.assertGreaterEqual(reached, 5)

    def test_a_sensor_waiting_for_setup_gets_a_new_code(self):
        # For the owner of a sensor with no screen whose WC-SETUP.TXT is lost.
        self.sensor.ask()
        self.sensor.start()
        first = identity.setup_code()
        self.sensor.ask()
        self.assertEqual(self.sensor.start()['mode'], 'setup')
        self.assertNotEqual(identity.setup_code(), first)
        self.assertEqual(identity.setup_code(), self.card_code())

    def test_the_first_setup_uses_up_a_request(self):
        identity.SETUP.unlink()
        identity.FACTORY.touch()
        self.sensor.ask()
        seed = 'B' * 26
        with patch.object(identity, '_preprovisioned_code', return_value=seed):
            self.assertEqual(self.sensor.start()['mode'], 'setup')
        identity.claim_with_code(seed, 'first-password')
        self.assertEqual(self.sensor.start()['mode'], 'configured', 'the new owner was locked out by the next start')

    def test_a_stick_with_the_same_label_is_never_used(self):
        self.sensor.ask()
        self.sensor.start()
        identity.claim_with_code(identity.setup_code(), 'a-new-password')
        self.assertTrue(self.sensor.mounts())
        self.assertEqual({command[-2] for command in self.sensor.mounts()}, {OWN_CARD})

    def test_no_reset_when_the_own_card_is_unknown(self):
        self.sensor.ask()
        with patch.object(identity, 'own_card', return_value=None, create=True) as own:
            self.assertEqual(self.sensor.start()['mode'], 'configured')
            own.assert_called()
        self.assertEqual(self.sensor.mounts(), [])

    def test_services_held_back_by_setup_start_after_the_new_password(self):
        self.sensor.enabled = {'wc-radius-autostart.service', 'wc-console-boot.service'}
        self.sensor.ask()
        self.sensor.start()
        self.sensor.commands.clear()
        identity.claim_with_code(identity.setup_code(), 'a-new-password')
        started = [command for command in self.sensor.commands if 'start' in command]
        self.assertEqual(started, [['systemctl', '--no-block', 'start', 'wc-radius-autostart.service',
                                    'wc-console-boot.service']])

    def test_a_first_setup_starts_nothing(self):
        identity.SETUP.unlink()
        identity.FACTORY.touch()
        self.sensor.enabled = {'wc-radius-autostart.service'}
        with patch.object(identity, '_preprovisioned_code', return_value=None):
            self.sensor.start()
        identity.claim_with_code(identity.setup_code(), 'first-password')
        self.assertEqual([command for command in self.sensor.commands if command[0] == 'systemctl'], [])

    def test_a_service_manager_error_does_not_undo_the_new_password(self):
        self.sensor.ask()
        self.sensor.start()

        def refuse(command, **kwargs):
            if command[0] == 'systemctl':
                raise subprocess.TimeoutExpired(command, 20)
            return self.sensor.run(command, **kwargs)
        with patch.object(identity.subprocess, 'run', side_effect=refuse):
            identity.claim_with_code(identity.setup_code(), 'a-new-password')
        self.assertEqual(identity.read_state()['mode'], 'configured')


class OwnCard(unittest.TestCase):
    def own(self, output, **kwargs):
        result = subprocess.CompletedProcess([], 0, output, '')
        with patch.object(identity.subprocess, 'run', return_value=result, **kwargs), \
                patch.object(identity.os.path, 'realpath', side_effect=lambda path: path):
            return identity.own_card()

    def test_it_is_partition_1_of_the_disk_that_holds_data(self):
        self.assertEqual(self.own('/dev/mmcblk0p7\n'), '/dev/mmcblk0p1')
        self.assertEqual(self.own('/dev/mmcblk1p7\n/dev/mmcblk1p7\n'), '/dev/mmcblk1p1')
        self.assertEqual(self.own('/dev/sda7\n'), '/dev/sda1')

    def test_anything_else_is_unknown(self):
        for output in ('', '/dev/mmcblk0p2\n', '/dev/mapper/data\n', '/dev/sda7\n/dev/sdb7\n', '/dev/loop7\n', '/dev/sda17\n'):
            with self.subTest(output):
                self.assertIsNone(self.own(output))
        self.assertIsNone(self.own('', side_effect=subprocess.CalledProcessError(1, 'findmnt')))

    def test_no_other_code_on_the_sensor_finds_the_card_by_its_name(self):
        # wc_identity may fall back to the name, for a first setup on a disk it does not know.
        by_name = sorted(path.name for path in (ROOT / 'packaging/unified/runtime').rglob('*')
                         if path.is_file() and '__pycache__' not in path.parts
                         and b'by-label/CONFIGFS' in path.read_bytes())
        self.assertEqual(by_name, ['wc_identity.py'])


def volume(names, sector=512, label=b'CONFIGFS   ', entries=512):
    """A FAT12/16 volume up to and including its root directory, as mkfs.vfat lays it out."""
    boot = bytearray(sector)
    fats, reserved, fat_sectors = 2, 1 if sector == 4096 else 4, 2
    struct.pack_into('<HBHBHHBH', boot, 11, sector, 4, reserved, fats, entries, 4096, 0xf8, fat_sectors)
    boot[38], boot[43:54], boot[510:512] = 0x29, label, b'\x55\xaa'
    table = bytearray(entries * 32)
    for index, (name, attributes) in enumerate([(label, 0x08), *names]):
        table[index * 32:index * 32 + 11] = name
        table[index * 32 + 11] = attributes
    return bytes(boot) + bytes((reserved - 1 + fats * fat_sectors) * sector) + bytes(table) + b'WC-RESET   \x10' * 40


class CardDirectory(unittest.TestCase):
    def names(self, data):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'card'
            path.write_bytes(data)
            return identity._card_names(path)

    def test_files_and_folders_are_listed_for_both_kinds_of_boot_disk(self):
        for sector in (512, 4096):
            with self.subTest(sector):
                self.assertEqual(self.names(volume([(b'AUTOBOOTTXT', 0x20), (b'WC-RESET   ', 0x10), (b'WC-RESETTXT', 0x20)],
                                                   sector)), ['AUTOBOOT.TXT', 'WC-RESET', 'WC-RESET.TXT'])

    def test_deleted_and_long_name_entries_are_not_names(self):
        self.assertEqual(self.names(volume([(b'\xe5C-RESET   ', 0x10), (b'WC-RESET   ', 0x0f),
                                            (b'AUTOBOOTTXT', 0x20)])), ['AUTOBOOT.TXT'])

    def test_bytes_after_the_directory_are_not_names(self):
        self.assertEqual(self.names(volume([])), [])
        self.assertEqual(self.names(volume([(b'FILE%-4dTXT' % index, 0x20) for index in range(15)], entries=16)),
                         [f'FILE{index}.TXT' for index in range(15)])

    def test_another_disk_is_refused(self):
        good = volume([(b'WC-RESET   ', 0x10)])
        for data in (volume([(b'WC-RESET   ', 0x10)], label=b'STICK      '), b'\0' * 4096, good[:300], b'',
                     good[:11] + b'\0\0' + good[13:], good[:510] + b'\0\0' + good[512:]):
            with self.assertRaises((ValueError, struct.error)):
                self.names(data)


class Startup(unittest.TestCase):
    def test_the_card_is_not_shared_with_the_wifi_import(self):
        # wc-management-wifi mounts the same partition at every start, on the boards that have it.
        unit = (ROOT / 'packaging/unified/runtime/wc-identity-setup.service').read_text()
        before = [line for line in unit.splitlines() if line.startswith('Before=')]
        self.assertTrue(any('wc-management-wifi.service' in line.split('=')[1].split() for line in before))


if __name__ == '__main__':
    unittest.main()
