#!/usr/bin/env python3
"""What leaves the sensor in a bundle, a list, the audit trail or MQTT has no password, key or token in it.

Every store gets a secret that starts with "hide"; then everything the console, a key or a broker can
be given is collected and searched for them.
"""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
import zipfile

os.environ.setdefault('WC_RUNTIME_ROOT', tempfile.mkdtemp(prefix='wc-run-'))  # live state (wc_runtime) stays out of /run
ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'packaging/unified'), str(ROOT / 'packaging/unified/runtime')]
import wc_automation  # noqa: E402
import wc_certificates  # noqa: E402
import wc_diagnostics  # noqa: E402
import wc_integrations  # noqa: E402
import wc_mqtt  # noqa: E402
import wc_radius  # noqa: E402
import wc_radius_config  # noqa: E402
import wc_radius_inputs  # noqa: E402
import wc_radius_settings  # noqa: E402
import wc_results  # noqa: E402
import wc_time  # noqa: E402

OWNER = {'kind': 'browser', 'username': 'wlanpi'}


class Exports(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = base = Path(temporary.name)
        for module, name, value in (
                (wc_integrations, 'ROOT', base / 'integrations'), (wc_results, 'ROOT', base / 'results'),
                (wc_results, 'TOOLS', base / 'tools'), (wc_radius, 'DATA', base / 'radius'),
                (wc_certificates, 'ROOT', base / 'tls'), (wc_mqtt, 'STATUS', base / 'run/mqtt.json'),
                (wc_mqtt, 'context', Mock()),
                (wc_time, 'snapshot', lambda: {'certificate_ready': True})):
            self.enterContext(patch.object(module, name, value))
        self.secrets = []

    def hide(self, name):
        self.secrets.append('hide-' + name)
        return self.secrets[-1]

    def write(self, name, value):
        path = self.base / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value))

    def plant(self):
        wc_mqtt.configure({'enabled': True, 'host': 'broker.lab.example', 'username': 'sensor', 'password': self.hide('broker'),
                           'ca_pem': self.hide('broker-ca'), 'client_cert_pem': self.hide('client-cert'),
                           'client_key_pem': self.hide('client-key')})
        self.write('radius/freeradius/commander.json', {
            'clients': {'ap': {'address': '192.0.2.10/32', 'secret': self.hide('nas')}},
            'users': {'guest': {'password': self.hide('user'), 'method': 'ttls'}}})
        self.write('radius/freeradius/commander-settings.json', {'proxy_enabled': True, 'proxy_secret': self.hide('proxy')})
        self.write('tls/acme.json', {'enabled': True, 'directory_url': 'https://ca.example/directory', 'names': ['a.example']})
        self.write('tls/acme-account.key', self.hide('acme-account'))
        self.write('tls/live/key.pem', self.hide('https-key'))
        key = wc_integrations.create('script', ['radius:test', 'radius:secrets', 'network:run'], networks=['192.0.2.0/24'])
        self.secrets.append(key['secret'])
        self.key = wc_integrations.authenticate(key['secret'])
        private = wc_radius_inputs.create({'shared_secret': self.hide('probe'), 'password': self.hide('probe-user'),
                                           'attributes': f'User-Name = "x"\nUser-Password = "{self.hide("packet")}"'}, self.key)
        probe = wc_automation.submit(self.key, 'probe-1', {'kind': 'radius-probe', 'engine': 'freeradius', 'seconds': 5,
                                                           'target': '192.0.2.10', 'input_id': private['id']})
        # A test that ends in an exception whose text has the secret in it.
        with patch('wc_radius_probe.run', side_effect=OSError(self.secrets[-1])):
            wc_automation.execute(wc_automation.get(probe['id'], OWNER))
        ping = wc_automation.submit(self.key, 'ping-1', {'kind': 'ping', 'seconds': 5, 'target': '192.0.2.10'})
        with patch.object(wc_automation.subprocess, 'Popen', side_effect=OSError(self.hide('command-line'))):
            wc_automation.execute(wc_automation.get(ping['id'], OWNER))
        with patch.object(wc_diagnostics.subprocess, 'run', return_value=Mock(returncode=0, stdout='4 received', stderr='')):
            wc_results.create('diagnostic', {'result': wc_diagnostics.run('ping', '192.0.2.10')})
        return [probe['id'], ping['id']]

    def exports(self, jobs):
        yield 'results', wc_results.listing()
        archive = wc_results.bundle([run['id'] for run in wc_results.listing()['runs']], [])
        with zipfile.ZipFile(archive) as files:
            for name in files.namelist():
                yield 'bundle ' + name, files.read(name).decode()
        for who in (OWNER, self.key):
            yield 'jobs', wc_automation.listing(who)
        yield 'keys', wc_integrations.listing()
        yield 'audit', wc_integrations.audit_listing()
        yield 'mqtt settings', wc_mqtt.status()
        yield 'mqtt events', wc_mqtt.queued()
        yield 'radius entries', wc_radius_config.listing('freeradius')
        yield 'radius settings', wc_radius_settings.public('freeradius')
        yield 'certificate', wc_certificates.status()

    def test_none_of_them_has_a_secret_in_it(self):
        jobs = self.plant()
        self.assertGreaterEqual(len(self.secrets), 13)
        seen = []
        for name, value in self.exports(jobs):
            text = value if isinstance(value, str) else json.dumps(value)
            seen.append(name)
            for secret in self.secrets:
                self.assertNotIn(secret, text, name)
        self.assertEqual(len([name for name in seen if name.startswith('bundle ')]), 3)
        self.assertEqual({job['state'] for job in wc_automation.listing(OWNER)}, {'failed'})     # both really ran
        self.assertFalse(any((self.base / 'radius/private-inputs').glob('*.json')))


if __name__ == '__main__':
    unittest.main()
