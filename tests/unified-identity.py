#!/usr/bin/env python3
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'packaging/unified/runtime'))
import wc_identity as identity


class IdentityTests(unittest.TestCase):
    def test_atomic_publishes_readable_group_before_rename(self):
        import os
        import stat
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / 'state.json'
            destination.write_text('old')
            replace = os.replace
            seen = []
            def inspect(source, target):
                metadata = Path(source).stat()
                self.assertEqual(metadata.st_gid, os.getgid())
                self.assertEqual(stat.S_IMODE(metadata.st_mode), 0o640)
                self.assertEqual(Path(source).read_text(), 'new')
                self.assertEqual(destination.read_text(), 'old')
                seen.append(True)
                replace(source, target)
            with patch.object(identity.os, 'fchown', wraps=os.fchown) as chown, \
                    patch.object(identity.os, 'replace', side_effect=inspect):
                identity.atomic(destination, 'new', 0o640, gid=os.getgid())
                chown.assert_called_once()
                self.assertEqual(chown.call_args.args[1:], (-1, os.getgid()))
            self.assertEqual(seen, [True])
            self.assertEqual(destination.read_text(), 'new')

    def test_password_length_boundary(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            shadow = base / 'shadow'
            shadow.write_text('wlanpi:$test:1:0:99999:7:::\n')
            persistent = base / 'login-shadow'
            calls = []
            identity.set_password('abcdefgh', run=lambda *args, **kwargs: calls.append((args, kwargs)),
                                  shadow=shadow, persistent=persistent)
            self.assertEqual(len(calls), 1)
            self.assertEqual(persistent.read_text(), shadow.read_text())
            with self.assertRaisesRegex(ValueError, '8–128'):
                identity.set_password('abcdefg', run=lambda *args, **kwargs: self.fail('chpasswd called'))

    def environment(self, root):
        data, settings = root / 'identity', root / 'settings'
        data.mkdir()
        settings.mkdir()
        shadow = root / 'shadow'
        shadow.write_text('wlanpi:$test:1:0:99999:7:::\n')
        patches = [
            patch.object(identity, 'DATA', data),
            patch.object(identity, 'SETTINGS', settings),
            patch.object(identity, 'SETUP', data / 'wc-setup.json'),
            patch.object(identity, 'SECRETS', data / 'wc-setup-secrets.json'),
            patch.object(identity, 'FACTORY', data / 'wc-factory-login'),
            patch.object(identity, 'SHADOW', shadow),
            patch.object(identity, 'PERSISTENT_SHADOW', settings / 'login-shadow'),
            patch.object(identity.os, 'geteuid', return_value=0),
            patch.object(identity, '_tls_identity'),
            patch.object(identity, '_fingerprint', return_value='FAKEFINGERPRINT'),
            patch.object(identity, '_write_setup_card'),
            patch.object(identity, '_remove_setup_card'),
            patch.object(identity, '_preprovisioned_code', return_value=None),
        ]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)
        return data, settings

    def test_factory_secret_is_created_once_and_survives_next_boot(self):
        with tempfile.TemporaryDirectory() as directory:
            data, _ = self.environment(Path(directory))
            identity.FACTORY.touch()
            passwords = []
            with patch.object(identity, 'set_password', side_effect=passwords.append), \
                    patch.object(identity, 'password_matches', return_value=True):
                state = identity.initialize()
                self.assertEqual(state['mode'], 'setup')
                self.assertEqual(len(passwords), 1)
                self.assertEqual(len(identity.setup_code()), 26)
                self.assertEqual(identity.initial_password(), passwords[0])
                self.assertFalse(identity.FACTORY.exists())
                self.assertEqual(identity.initialize(), state)
                self.assertEqual(len(passwords), 1)

    def test_factory_preprovisioned_code_survives_first_boot(self):
        with tempfile.TemporaryDirectory() as directory:
            self.environment(Path(directory))
            identity.FACTORY.touch()
            code = 'A' * 26
            with patch.object(identity, '_preprovisioned_code', return_value=code), \
                    patch.object(identity, 'set_password'):
                self.assertEqual(identity.initialize()['mode'], 'setup')
            self.assertEqual(identity.setup_code(), code)
            self.assertEqual(identity.parse_preprovisioned_code(
                'WLAN Commander setup seed\nCode: ' + code + '\n'), code)
            with self.assertRaisesRegex(ValueError, 'invalid preprovisioned'):
                identity.parse_preprovisioned_code('Code: wlanpi\n')

    def test_a_seed_made_in_a_text_editor_is_read(self):
        code = 'ABCDEFGHIJKLMNOPQRSTUVWX23'
        for text in ('\ufeffWLAN Commander setup seed\nCode: ' + code,        # Notepad, no last line end
                     'WLAN Commander setup seed \n\nCode:  ' + code + '  \n\n'):
            self.assertEqual(identity.parse_preprovisioned_code(text), code)
        for text in ('WLAN Commander setup seed\nCode: ' + code + '\nPassword: secret\n', 'Code: ' + code + '\n',
                     'WLAN Commander setup seed\nCode: ' + code[:-1] + '\n'):
            with self.assertRaises(ValueError):
                identity.parse_preprovisioned_code(text)

    def test_a_seed_that_cannot_be_read_still_gives_a_sensor_that_can_be_set_up(self):
        for error in (ValueError('invalid preprovisioned setup code on CONFIGFS'),
                      UnicodeDecodeError('utf-8', b'\xff\xfe', 0, 1, 'invalid start byte')):
            with tempfile.TemporaryDirectory() as directory:
                self.environment(Path(directory))
                identity.FACTORY.touch()
                with patch.object(identity, '_preprovisioned_code', side_effect=error), \
                        patch.object(identity, 'set_password') as password, \
                        patch.object(identity, '_write_setup_card') as card:
                    self.assertEqual(identity.initialize()['mode'], 'setup')
                password.assert_called_once()                       # the published one is gone
                code, _, note = card.call_args.args
                self.assertEqual(code, identity.setup_code())
                self.assertIn('WC-SEED.TXT on this card could not be read', note)

    def test_the_card_and_the_consoles_say_why_settings_were_not_used(self):
        with tempfile.TemporaryDirectory() as directory:
            self.environment(Path(directory))
            identity.FACTORY.touch()
            refused, issue = Path(directory) / 'refused', Path(directory) / 'issue'
            refused.write_text('they are for version 2.1.60\\n, and this sensor runs 2.1.61\n')
            with patch.object(identity, 'CONFIG_REFUSED', refused), patch.object(identity, 'ISSUE', issue), \
                    patch.object(identity, 'set_password'), patch.object(identity.subprocess, 'run'), \
                    patch.object(identity, '_write_setup_card') as card:
                identity.initialize()
                identity._tell_consoles()
            self.assertIn('were not used: they are for version 2.1.60', card.call_args.args[2])
            self.assertIn('were not used: they are for version 2.1.60/n', issue.read_text())    # no agetty command

    def test_the_code_is_accepted_in_the_groups_a_screen_shows(self):
        with tempfile.TemporaryDirectory() as directory:
            self.environment(Path(directory))
            identity.FACTORY.touch()
            with patch.object(identity, 'set_password'):
                identity.initialize()
            code = identity.setup_code()
            self.assertTrue(identity.verify_code(f' {code[:9]} {code[9:18]}-{code[18:].lower()}\n'))
            for wrong in (code[:-1], code + 'A', '', 'é' * 26, None):
                self.assertFalse(identity.verify_code(wrong))

    def test_consoles_show_the_code_until_the_sensor_is_set_up(self):
        with tempfile.TemporaryDirectory() as directory:
            self.environment(Path(directory))
            identity.FACTORY.touch()
            issue = Path(directory) / 'run/issue'
            with patch.object(identity, 'ISSUE', issue), patch.object(identity, 'set_password'), \
                    patch.object(identity.subprocess, 'run') as run:
                identity.initialize()
                identity._tell_consoles()
                code = identity.setup_code()
                self.assertIn(code, issue.read_text().replace(' ', ''))
                self.assertEqual(issue.stat().st_mode & 0o777, 0o600)    # a local user must not read it
                run.assert_called_once_with(['agetty', '--reload'], timeout=20)
                identity.claim_with_code(code, 'owner-password')
                self.assertTrue(issue.read_text().startswith('\033[H\033[2J'))    # it is off the screen, too
                self.assertNotIn(code[:9], issue.read_text())
                self.assertNotIn('not set up', issue.read_text())
                self.assertEqual(run.call_count, 2)
                issue.unlink()                                           # /run is empty at every later start
                identity._tell_consoles()
                self.assertFalse(issue.exists())
                self.assertEqual(run.call_count, 2)
                run.side_effect = FileNotFoundError('agetty')
                identity.SETUP.write_text('{"mode": "setup"}')
                identity.SECRETS.write_text('{"code": "' + code + '"}')
                identity._tell_consoles()                                # never stops the sensor

    def test_only_the_usb_cable_itself_counts_as_usb(self):
        import subprocess
        def answer(text, code=0):
            def run(command, **_):
                self.assertEqual(command, ['ip', '-j', 'route', 'get', '198.18.42.9', 'from', '198.18.42.1'])
                if code:
                    raise subprocess.CalledProcessError(code, command)
                return subprocess.CompletedProcess(command, 0, text, '')
            return run
        self.assertTrue(identity.over_usb('198.18.42.9', answer('[{"dst":"198.18.42.9","dev":"usb0"}]')))
        # The same address on the LAN, no USB link at all, and answers that make no sense.
        for route in (answer('[{"dst":"198.18.42.9","dev":"eth0"}]'), answer('', 2), answer('[]'), answer('nonsense')):
            self.assertFalse(identity.over_usb('198.18.42.9', route))
        for client in ('192.0.2.7', 'unknown', '', '::1', '198.18.42.9 dev usb0'):
            self.assertFalse(identity.over_usb(client, lambda *_, **__: self.fail('asked for a route')))
        # And no other network can take over the route that question is about.
        network = (Path(__file__).resolve().parents[1] / 'userpatches/overlay/etc/systemd/network/20-usb0.network').read_text()
        self.assertIn('[RoutingPolicyRule]\nTo=198.18.42.0/24\nTable=19842\n', network)
        self.assertIn('[Route]\nDestination=198.18.42.0/24\nScope=link\nTable=19842\n', network)

    def test_the_longest_host_name_still_gets_a_certificate(self):
        """Without one, SSH and the web page of a new sensor never start."""
        name = 'a' * 63
        with tempfile.TemporaryDirectory() as directory, patch.object(identity, 'DATA', Path(directory)), \
                patch.object(identity.os, 'uname', return_value=SimpleNamespace(nodename=name)):
            identity._tls_identity()
            text = subprocess.run(['openssl', 'x509', '-noout', '-text', '-in',
                                   str(Path(directory) / 'tls/cert.pem')], check=True, capture_output=True, text=True).stdout
        self.assertIn('DNS:' + name + '.local', text)

    def test_a_power_cut_while_the_certificate_is_made_is_repaired_at_the_next_start(self):
        import subprocess
        made = []
        def openssl(command, **_):
            made.append(command)
            for option in ('-keyout', '-out'):
                Path(command[command.index(option) + 1]).write_text(f'pair {len(made)} {option}\n')
            return subprocess.CompletedProcess(command, 0, '', '')
        # What a cut leaves: files that exist and are empty, before or after `live` was made from them.
        for live in (False, True):
            with self.subTest(live=live), tempfile.TemporaryDirectory() as directory, \
                    patch.object(identity, 'DATA', Path(directory)):
                tls = Path(directory) / 'tls'
                tls.mkdir()
                for name in ('key.pem', 'cert.pem'):
                    (tls / name).touch()
                if live:
                    (tls / 'versions/legacy').mkdir(parents=True)
                    (tls / 'versions/legacy/key.pem').touch()
                    (tls / 'versions/legacy/cert.pem').touch()
                    (tls / 'live').symlink_to('versions/legacy')
                made.clear()
                with patch.object(identity, 'atomic', wraps=identity.atomic) as synced:
                    identity._tls_identity(openssl)
                self.assertEqual((tls / 'live/key.pem').read_text(), 'pair 1 -keyout\n')
                self.assertEqual((tls / 'live/cert.pem').read_text(), 'pair 1 -out\n')
                self.assertTrue({tls / 'key.pem', tls / 'cert.pem'} <= {call.args[0] for call in synced.call_args_list})
                identity._tls_identity(openssl)                    # and the pair in use then stays
                self.assertEqual(len(made), 1)
                (tls / 'key.pem').write_text('')                   # the first copy is no longer in use
                identity._tls_identity(openssl)
                self.assertEqual(len(made), 1)

    def test_upgrade_preserves_nondefault_password(self):
        with tempfile.TemporaryDirectory() as directory:
            self.environment(Path(directory))
            with patch.object(identity, 'password_matches', return_value=False), patch.object(identity, 'set_password') as change:
                state = identity.initialize()
            self.assertEqual(state['mode'], 'configured')
            self.assertTrue(state['preserved_existing_login'])
            change.assert_not_called()
            self.assertIsNone(identity.setup_code())

    def test_claim_is_one_time_and_returns_initial_password_only_without_rotation(self):
        with tempfile.TemporaryDirectory() as directory:
            self.environment(Path(directory))
            identity.FACTORY.touch()
            with patch.object(identity, 'set_password') as change:
                identity.initialize()
                code = identity.setup_code()
                initial = identity.initial_password()
                with self.assertRaises(ValueError):
                    identity.claim_with_code('WRONG-CODE')
                self.assertEqual(identity.claim_with_code(code)['initial_password'], initial)
                self.assertFalse(identity.SECRETS.exists())
                self.assertEqual(identity.read_state()['mode'], 'configured')
                with self.assertRaises(ValueError):
                    identity.claim_with_code(code)

    def test_browser_setup_changes_password_and_never_returns_the_old_one(self):
        with tempfile.TemporaryDirectory() as directory:
            self.environment(Path(directory))
            identity.FACTORY.touch()
            with patch.object(identity, 'set_password') as change:
                identity.initialize()
                result = identity.configure_with_code(identity.setup_code(), 'a-long-new-password')
            self.assertIsNone(result['initial_password'])
            self.assertEqual(change.call_count, 2)
            self.assertEqual(change.call_args.args[0], 'a-long-new-password')

    def test_parallel_claims_change_password_once(self):
        with tempfile.TemporaryDirectory() as directory:
            self.environment(Path(directory))
            identity.FACTORY.touch()
            changes = []
            def change(value):
                changes.append(value)
                time.sleep(.02)
            with patch.object(identity, 'set_password', side_effect=change):
                identity.initialize()
                code = identity.setup_code()
                result = []
                def claim():
                    try: result.append(identity.claim_with_code(code, 'new-long-password'))
                    except ValueError: result.append('rejected')
                threads = [threading.Thread(target=claim) for _ in range(2)]
                for thread in threads: thread.start()
                for thread in threads: thread.join()
            self.assertEqual(len(changes), 2)  # factory rotation, then one claim
            self.assertEqual(result.count('rejected'), 1)


if __name__ == '__main__':
    unittest.main()
