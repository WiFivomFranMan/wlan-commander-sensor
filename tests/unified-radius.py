#!/usr/bin/env python3
"""Check safe RADIUS seeding and the authenticated engine control boundary."""
import os as _os, tempfile as _tempfile
_os.environ.setdefault('WC_RUNTIME_ROOT', _tempfile.mkdtemp(prefix='wc-run-'))  # live state (wc_runtime) stays out of /run
from pathlib import Path
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
os.environ['WC_PORTAL_ASSETS'] = str(ROOT / 'packaging/unified/portal')
sys.path.insert(0, str(ROOT / 'packaging/unified'))
sys.path.insert(0, str(ROOT / 'packaging/unified/runtime'))
from fastapi.testclient import TestClient
import wc_portal
import wc_radius


class RadiusIntegration(unittest.TestCase):
    def test_seed_is_unique_private_and_idempotent(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp) / 'radius'
            wc_radius.initialize(base)
            secret = (base / 'localhost-secret').read_text().strip()
            self.assertEqual(len(secret), 64)
            self.assertEqual((base / 'localhost-secret').stat().st_mode & 0o777, 0o600)
            self.assertNotIn('testing123', (base / 'cfreeradius/clients.conf').read_text())
            self.assertNotIn('testuser', (base / 'cfreeradius/users').read_text())
            self.assertIn('enabled = no', (base / 'cfreeradius/cfreeradius.conf').read_text())
            users = base / 'cfreeradius/users'
            users.write_text('operator Cleartext-Password := "chosen-secret"\n')
            wc_radius.initialize(base)
            self.assertEqual((base / 'localhost-secret').read_text().strip(), secret)
            self.assertIn('operator ', users.read_text())
            self.assertEqual(json.loads((base / 'selection.json').read_text())['selected'], 'cfreeradius')

    def test_cfreeradius_gets_its_user_names_without_quotes(self):
        # With quotes the engine refuses the right password; 2.1.61 wrote every user of the console like that.
        import wc_radius_config
        with tempfile.TemporaryDirectory() as temp, patch.object(wc_radius, 'DATA', Path(temp)):
            config = wc_radius.initialize()
            wc_radius.shutil.copytree(config, Path(temp) / 'freeradius/mods-config/files')
            (Path(temp) / 'freeradius/clients.conf').write_text('')
            (Path(temp) / 'freeradius/mods-config/files/authorize').write_text('')
            users = {'anna@example.net': {'password': 'chosen-secret'}, 'DEFAULT': {'password': 'chosen-secret'}}
            ours = wc_radius_config.render('cfreeradius', {'clients': {}, 'users': users})[config / 'users']
            self.assertIn('\nanna@example.net Cleartext-Password := "chosen-secret"', ours)
            self.assertIn('"DEFAULT" Cleartext-Password', ours)               # without quotes it would mean everybody
            theirs = wc_radius_config.render('freeradius', {'clients': {}, 'users': users})
            self.assertIn('"anna@example.net" Cleartext-Password', ''.join(theirs.values()))

    def test_users_saved_by_an_earlier_version_are_repaired_at_the_next_start(self):
        with tempfile.TemporaryDirectory() as temp:
            config = wc_radius.initialize(Path(temp))
            mine = '# "a" note\n"DEFAULT" Cleartext-Password := "x"\n'
            (config / 'users').write_text('"anna" Cleartext-Password := "chosen-secret"\n' + mine)
            for _ in range(2):
                wc_radius.initialize(Path(temp))
                self.assertEqual((config / 'users').read_text(), 'anna Cleartext-Password := "chosen-secret"\n' + mine)

    def test_accounting_migrates_only_exact_baseline_and_retains_custom_sql(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            config = wc_radius.initialize(base)
            site = config / 'sites-available/default'
            site.write_text(wc_radius.LEGACY_SITE)
            sql = config / 'mods-available/sql'
            sql.write_text('sql { database = /operator/chosen.sqlite }\n')
            wc_radius.initialize(base)
            self.assertEqual(site.read_text(), wc_radius.ACCOUNTING_SITE)
            self.assertEqual((site.parent / 'default.before-accounting').read_text(), wc_radius.LEGACY_SITE)
            self.assertIn('/operator/chosen.sqlite', sql.read_text())
            self.assertTrue((config / 'mods-enabled/sql').is_symlink())
            site.write_text(wc_radius.LEGACY_SITE + '# operator edit\n')
            wc_radius.initialize(base)
            self.assertEqual(site.read_text(), wc_radius.LEGACY_SITE + '# operator edit\n')
            self.assertEqual((config / 'state').stat().st_mode & 0o777, 0o700)

    def test_portal_requires_auth_and_csrf_for_start(self):
        wc_portal.sessions.clear()
        with TestClient(wc_portal.app, base_url='https://device.local') as client:
            path = wc_portal.API + '/radius/run'
            self.assertEqual(client.post(path, json={'enabled': True}).status_code, 401)
            with patch.object(wc_portal.wc_identity, 'read_state', return_value={'mode': 'configured'}), \
                 patch.object(wc_portal, '_pam_auth', return_value=True), \
                 patch.object(wc_portal.wc_integrations, 'audit') as audit, \
                 patch.object(wc_portal.wc_radius, 'set_running', return_value={'ok': True}) as action:
                response = client.post(wc_portal.API + '/auth/session',
                                       json={'username': 'wlanpi', 'password': 'example'})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(client.post(path, json={'enabled': True}).status_code, 403)
                result = client.post(path, json={'enabled': True, 'engine': 'cfreeradius'},
                                     headers={'X-WC-CSRF': response.json()['csrf']})
                self.assertEqual(result.status_code, 200)
                action.assert_called_once_with(True, 'cfreeradius')
                audit.assert_called_once_with('owner','radius.service.change')

    def test_fallback_strips_packaged_secret_and_preserves_edits(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            template = root / 'template'
            (template / 'mods-config/files').mkdir(parents=True)
            (template / 'clients.conf').write_text('client localhost { secret = testing123 }\n')
            (template / 'mods-config/files/authorize').write_text('bob Cleartext-Password := "hello"\n')
            base = root / 'data'
            wc_radius.initialize_fallback(base, template, group=None)
            clients = (base / 'freeradius/clients.conf').read_text()
            self.assertNotIn('testing123', clients)
            self.assertIn((base / 'localhost-secret').read_text().strip(), clients)
            users = base / 'freeradius/mods-config/files/authorize'
            self.assertNotIn('bob', users.read_text())
            users.write_text('operator Cleartext-Password := "chosen-secret"\n')
            wc_radius.initialize_fallback(base, template, group=None)
            self.assertIn('operator ', users.read_text())

    def test_start_persists_autostart_and_conflict_can_be_stopped(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp) / 'radius'
            inventory = {
                'conflict': False,
                'selected': 'cfreeradius',
                'autostart': False,
                'cfreeradius': {'installed': True, 'active': False},
                'freeradius': {'installed': True, 'active': False},
            }
            with patch.object(wc_radius, 'DATA', base), \
                 patch.object(wc_radius, 'status', return_value=inventory), \
                 patch.object(wc_portal.wc_identity, 'read_state', return_value={'mode': 'configured'}), \
                 patch.object(wc_radius.subprocess, 'run') as run:
                wc_radius.set_running(True)
                self.assertTrue(json.loads((base / 'selection.json').read_text())['autostart'])
                self.assertEqual(run.call_args.args[0], ['systemctl', 'start', 'cfreeradius.service'])
                inventory['freeradius']['active'] = True
                inventory['cfreeradius']['active'] = True
                inventory['conflict'] = True
                with self.assertRaises(ValueError):
                    wc_radius.set_running(True)
                self.assertEqual(run.call_count, 1)
                wc_radius.set_running(False)
                self.assertEqual(run.call_args.args[0], ['systemctl', 'stop', 'cfreeradius.service'])
                self.assertFalse(json.loads((base / 'selection.json').read_text())['autostart'])

    def test_failed_fallback_switch_restores_previous_engine(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp) / 'radius'
            base.mkdir()
            (base / 'selection.json').write_text('{"selected":"cfreeradius","autostart":true}\n')
            inventory = {
                'conflict': False, 'selected': 'cfreeradius', 'autostart': True,
                'cfreeradius': {'installed': True, 'active': True},
                'freeradius': {'installed': True, 'active': False},
            }
            commands = []
            def execute(command, **_):
                commands.append(command)
                if command == ['systemctl', 'start', 'freeradius.service']:
                    raise subprocess.CalledProcessError(1, command)
            with patch.object(wc_radius, 'DATA', base), \
                 patch.object(wc_radius, 'status', return_value=inventory), \
                 patch.object(wc_radius, 'initialize_fallback'), \
                 patch.object(wc_portal.wc_identity, 'read_state', return_value={'mode': 'configured'}), \
                 patch.object(wc_radius.subprocess, 'run', side_effect=execute):
                with self.assertRaises(subprocess.CalledProcessError):
                    wc_radius.set_running(True, 'freeradius')
            self.assertEqual(commands[-3:], [
                ['systemctl', 'stop', 'cfreeradius.service'],
                ['systemctl', 'start', 'freeradius.service'],
                ['systemctl', 'start', 'cfreeradius.service'],
            ])
            self.assertEqual(json.loads((base / 'selection.json').read_text())['selected'], 'cfreeradius')

    def test_fallback_switch_preflights_before_stopping_cfree(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp) / 'radius'
            base.mkdir()
            inventory = {
                'conflict': False, 'selected': 'cfreeradius', 'autostart': True,
                'cfreeradius': {'installed': True, 'active': True},
                'freeradius': {'installed': True, 'active': False},
            }
            commands = []
            with patch.object(wc_radius, 'DATA', base), \
                 patch.object(wc_radius, 'status', return_value=inventory), \
                 patch.object(wc_radius, 'initialize_fallback'), \
                 patch.object(wc_portal.wc_identity, 'read_state', return_value={'mode': 'configured'}), \
                 patch.object(wc_radius.subprocess, 'run', side_effect=lambda command, **_: commands.append(command)):
                wc_radius.set_running(True, 'freeradius')
            self.assertEqual(commands, [
                ['/usr/sbin/freeradius', '-Cx', '-lstdout'],
                ['systemctl', 'unmask', 'freeradius.service'],
                ['systemctl', 'stop', 'cfreeradius.service'],
                ['systemctl', 'start', 'freeradius.service'],
            ])
            self.assertEqual(json.loads((base / 'selection.json').read_text()),
                             {'selected': 'freeradius', 'autostart': True})


if __name__ == '__main__':
    unittest.main()
