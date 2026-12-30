#!/usr/bin/env python3
"""Standalone permissions, durable jobs, MQTT and real certificate verification."""
import os as _os, tempfile as _tempfile
_os.environ.setdefault('WC_RUNTIME_ROOT', _tempfile.mkdtemp(prefix='wc-run-'))  # live state (wc_runtime) stays out of /run
import concurrent.futures
from datetime import datetime, timezone, timedelta
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch, Mock
import zipfile

ROOT = Path(__file__).resolve().parents[1]
os.environ['WC_PORTAL_ASSETS'] = str(ROOT / 'packaging/unified/portal')
sys.path.insert(0, str(ROOT / 'packaging/unified'))  # contract, imported by wc_userlayer
sys.path.insert(0, str(ROOT / 'packaging/unified/runtime'))
from fastapi.testclient import TestClient
from cryptography import x509
from cryptography.hazmat.primitives import serialization, hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID, ExtendedKeyUsageOID
import wc_portal as portal
import wc_integrations as auth
import wc_automation as jobs
import wc_results as results
import wc_certificates as certificates
import wc_mqtt as mqtt
import wc_time


def pem(value):
    return value.public_bytes(serialization.Encoding.PEM).decode()


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.directory = Path(self.tmp.name)
        self.patches = [patch.object(auth, 'ROOT', self.directory / 'integrations'),
                        patch.object(wc_time, 'require_ready', return_value={'certificate_ready': True}),
                        patch.object(wc_time, 'RUNTIME', self.directory / 'clock'),
                        patch.object(results, 'ROOT', self.directory / 'reports'),
                        patch.object(results, 'TOOLS', self.directory / 'tools'),
                        patch.object(certificates, 'ROOT', self.directory / 'tls'),
                        patch.object(certificates, 'WEBROOT', self.directory / 'challenges'),
                        patch.object(portal, '_pam_auth', return_value=True),
                        patch.object(portal.wc_identity, 'read_state', return_value={'mode': 'configured'})]
        for item in self.patches:
            item.start()
            self.addCleanup(item.stop)
        portal.sessions.clear()
        portal.tokens.clear()
        jobs.STOP.clear()
        self.client = TestClient(portal.app, base_url='https://sensor.local')
        self.addCleanup(self.client.close)
        self.addCleanup(self.tmp.cleanup)

    def owner(self):
        response = self.client.post(portal.API + '/auth/session', json={'username': 'wlanpi', 'password': 'test-password'})
        return {'X-WC-CSRF': response.json()['csrf']}

    def credential(self, **kwargs):
        key = auth.create('Lab integration', **kwargs)
        return key, {'Authorization': 'Bearer ' + key['secret']}


class Credentials(Fixture):
    def test_secret_is_shown_once_and_only_its_hash_is_persisted(self):
        headers = self.owner()
        response = self.client.post(portal.API + '/integrations/credentials', headers=headers, json={'name': 'Script'})
        self.assertEqual(response.status_code, 200)
        secret = response.json()['secret']
        self.assertNotIn(secret, self.client.get(portal.API + '/integrations/credentials').text)
        with auth.database() as db:
            self.assertEqual(db.execute('SELECT hash FROM credentials').fetchone()[0], hashlib.sha256(secret.encode()).hexdigest())
        self.assertNotIn(secret.encode(), (auth.ROOT / 'integrations.sqlite').read_bytes())
        self.assertEqual((auth.ROOT / 'integrations.sqlite').stat().st_mode & 0o777, 0o600)

    def test_creation_requires_browser_and_csrf(self):
        _, headers = self.credential()
        self.assertEqual(self.client.post(portal.API + '/integrations/credentials', headers=headers, json={'name': 'Bad'}).status_code, 403)
        self.owner()
        self.assertEqual(self.client.post(portal.API + '/integrations/credentials', json={'name': 'Bad'}).status_code, 403)

    def test_expiry_revocation_and_clock_rollback_fail_closed(self):
        key, _ = self.credential()
        self.assertIsNotNone(auth.authenticate(key['secret']))
        with patch.object(auth.time, 'time', return_value=key['expires']):
            self.assertIsNone(auth.authenticate(key['secret']))
        with patch.object(auth.time, 'time', return_value=1):
            self.assertIsNone(auth.authenticate(key['secret']))
        auth.revoke(key['id'])
        self.assertIsNone(auth.authenticate(key['secret']))

    def test_openapi_describes_owner_and_machine_authentication_boundaries(self):
        self.owner()
        schema = self.client.get(portal.API + '/openapi.json').json()
        paths = schema['paths']
        self.assertEqual(paths[portal.API + '/integrations/credentials']['post']['security'], [{'BrowserSession': []}])
        self.assertEqual(paths[portal.API + '/integrations/self']['get']['security'], [{'IntegrationBearer': []}])
        self.assertIn({'IntegrationBearer': []}, paths[portal.API + '/integrations/jobs']['post']['security'])
        self.assertNotIn({'IntegrationBearer': []}, paths[portal.API + '/mode']['post']['security'])
        self.assertNotIn('security', paths[portal.API + '/auth/session']['post'])

    def test_openapi_version_is_the_image_release_stamp(self):
        # info.version was a literal ('2.1.4') for many releases while images moved on.
        # It must follow /etc/wlan-commander-release, and say 'unknown' without one.
        self.owner()
        release = self.directory / 'wlan-commander-release'
        release.write_text('WC_PRODUCT=wlan-commander-sensor\nWC_VERSION=9.9.9\nWC_CHANNEL=beta\n')
        with patch.object(portal, 'RELEASE_FILE', release, create=True):
            self.assertEqual(self.client.get(portal.API + '/openapi.json').json()['info']['version'], '9.9.9')
        with patch.object(portal, 'RELEASE_FILE', self.directory / 'absent', create=True):
            self.assertEqual(self.client.get(portal.API + '/openapi.json').json()['info']['version'], 'unknown')

    def test_fastapi_version_is_read_from_the_release_file_not_a_literal(self):
        self.assertEqual(portal.app.version, portal.release_version())
        release = self.directory / 'wlan-commander-release'
        release.write_text('# provenance\nWC_VERSION=9.9.9\n')
        with patch.object(portal, 'RELEASE_FILE', release, create=True):
            self.assertEqual(portal.release_version(), '9.9.9')
        release.write_text('WC_PRODUCT=wlan-commander-sensor\n')
        with patch.object(portal, 'RELEASE_FILE', release, create=True):
            self.assertEqual(portal.release_version(), 'unknown')

    def test_read_grants_and_every_administrative_route_are_separate(self):
        _, headers = self.credential()
        with patch.object(portal.wc_console, 'snapshot', return_value={'disk': {'free': 42}}):
            self.assertEqual(self.client.get(portal.API + '/console', headers=headers).status_code, 200)
        for path, method in [('/mode', 'post'), ('/auth/password', 'post'), ('/radius', 'get'),
                             ('/tools/capture/start', 'post'), ('/security/certificate', 'get'),
                             ('/integrations/mqtt', 'get'), ('/integrations/audit', 'get')]:
            response = getattr(self.client, method)(portal.API + path, headers=headers)
            self.assertEqual(response.status_code, 403, path)
        self.assertEqual(self.client.get('/tools/cockpit/', headers=headers).status_code, 403)

    def test_integration_header_cannot_inherit_browser_privileges(self):
        self.owner()
        key, headers = self.credential()
        for scheme in ('Bearer ', 'bearer ', 'bEaReR   '):
            headers['Authorization'] = scheme + key['secret']
            self.assertEqual(self.client.get(portal.API + '/mode', headers=headers).status_code, 403)
        headers['Authorization'] += 'wrong'
        self.assertEqual(self.client.get(portal.API + '/console', headers=headers).status_code, 401)

    def test_required_grants_and_scope_names_are_validated(self):
        for settings in ({'scopes': ['admin']}, {'scopes': ['capture:run']},
                         {'scopes': ['network:run']}, {'networks': ['192.0.2.1/24']}, {'max_seconds': 901}):
            with self.assertRaises(ValueError):
                auth.create('Bad', **settings)

    def test_target_resolution_refuses_mixed_answers_and_metadata(self):
        self.assertEqual(auth.resolve_target('192.0.2.1', ['192.0.2.0/24']), '192.0.2.1')
        for address in ('127.0.0.1', '169.254.169.254', '224.0.0.1', '::1', '::ffff:192.0.2.1', '198.51.100.1'):
            with self.assertRaises(PermissionError):
                auth.resolve_target(address, ['192.0.2.0/24'])
        answers = [(2, 1, 6, '', ('192.0.2.1', 0)), (2, 1, 6, '', ('127.0.0.1', 0))]
        with patch.object(auth.socket, 'getaddrinfo', return_value=answers), self.assertRaises(PermissionError):
            auth.resolve_target('test.example', ['192.0.2.0/24'])

    def test_audit_is_bounded_and_contains_no_request_bodies(self):
        with patch.object(auth, 'AUDIT_LIMIT', 3):
            for _ in range(5):
                auth.audit('owner', 'credential.create', 'opaque')
        self.assertEqual(len(auth.audit_listing()), 3)


class DurableJobs(Fixture):
    def principal(self):
        key, _ = self.credential(scopes=['capture:run', 'network:run'], interfaces=['wlan0'], networks=['192.0.2.0/24'])
        return auth.authenticate(key['secret'])

    def test_idempotency_survives_reopening_and_concurrent_requests(self):
        principal = self.principal()
        spec = {'kind': 'capture', 'interface': 'wlan0', 'seconds': 20}
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            values = list(pool.map(lambda _: jobs.submit(principal, 'same-request', spec), range(4)))
        self.assertEqual(len({value['id'] for value in values}), 1)
        with self.assertRaises(ValueError):
            jobs.submit(principal, 'same-request', {**spec, 'seconds': 10})

    def test_granted_interface_and_duration_are_enforced(self):
        principal = self.principal()
        for spec in ({'kind': 'capture', 'interface': 'wlan1', 'seconds': 20},
                     {'kind': 'scanner', 'interface': 'wlan0', 'seconds': 20}):
            with self.assertRaises(PermissionError):
                jobs.submit(principal, 'request', spec)
        principal['max_seconds'] = 10
        with self.assertRaises(PermissionError):
            jobs.submit(principal, 'request', {'kind': 'capture', 'interface': 'wlan0', 'seconds': 20})

    def test_another_credential_cannot_read_or_cancel_a_job(self):
        first, second = self.principal(), self.principal()
        value = jobs.submit(first, 'request', {'kind': 'capture', 'interface': 'wlan0', 'seconds': 20})
        for operation in (jobs.get, jobs.cancel):
            with self.assertRaises(PermissionError):
                operation(value['id'], second)
        self.assertEqual(jobs.listing(second), [])

    def test_revocation_cancels_queued_jobs_without_starting_radio(self):
        principal = self.principal()
        value = jobs.submit(principal, 'request', {'kind': 'capture', 'interface': 'wlan0', 'seconds': 20})
        auth.revoke(principal['id'])
        with patch.object(jobs.wc_jobs, 'start') as start:
            jobs.execute(jobs.get(value['id'], {'kind': 'browser'}))
            start.assert_not_called()
        self.assertEqual(jobs.get(value['id'], {'kind': 'browser'})['state'], 'cancelled')

    def test_cancellation_cannot_be_overwritten_by_start_transition(self):
        principal = self.principal()
        value = jobs.submit(principal, 'request', {'kind': 'capture', 'interface': 'wlan0', 'seconds': 20})
        jobs.cancel(value['id'], principal)
        self.assertFalse(jobs.update(value['id'], 'running'))

    def test_recovery_interrupts_instead_of_replaying_running_job(self):
        principal = self.principal()
        value = jobs.submit(principal, 'request', {'kind': 'ping', 'target': '192.0.2.1', 'seconds': 20})
        jobs.update(value['id'], 'running')
        jobs.reconcile()
        self.assertEqual(jobs.get(value['id'], principal)['state'], 'interrupted')

    def test_typed_api_rejects_incompatible_job_fields(self):
        _, headers = self.credential(scopes=['network:run'], networks=['192.0.2.0/24'])
        for spec in ({'kind': 'shell', 'target': '192.0.2.1'}, {'kind': 'ping', 'target': '192.0.2.1', 'interface': 'wlan0'},
                     {'kind': 'capture'}, {'kind': 'ping', 'target': '192.0.2.1', 'seconds': True}):
            self.assertEqual(self.client.post(portal.API + '/integrations/jobs', headers=headers,
                             json={'request_id': 'request', **spec}).status_code, 422)

    def test_recovery_stops_a_radio_cancelled_before_daemon_restart(self):
        principal = self.principal()
        value = jobs.submit(principal, 'request', {'kind': 'capture', 'interface': 'wlan0', 'seconds': 20})
        jobs.update(value['id'], 'running')
        jobs.cancel(value['id'], principal)
        markers = self.directory / 'requests'
        markers.mkdir()
        (markers / 'capture.automation').write_text(value['id'])
        with patch.object(jobs.wc_jobs, 'REQUESTS', markers), patch.object(jobs.wc_jobs, 'stop') as stop:
            jobs.reconcile()
            stop.assert_called_once_with('capture')
        self.assertEqual(jobs.get(value['id'], principal)['state'], 'cancelled')
        self.assertFalse((markers / 'capture.automation').exists())

    def test_radio_cannot_report_completed_without_worker_cleanup_result(self):
        owner = {'kind': 'browser'}
        value = jobs.submit(owner, 'request', {'kind': 'capture', 'interface': 'wlan0', 'seconds': 20})
        with patch.object(jobs.wc_jobs, 'start'), patch.object(jobs, 'stop_radio'), \
                patch.object(jobs.subprocess, 'run', return_value=Mock(returncode=1)):
            jobs.execute(value)
        self.assertEqual(jobs.get(value['id'], owner)['state'], 'failed')

    def test_cancellation_does_not_hide_failed_radio_cleanup(self):
        owner = {'kind': 'browser'}
        value = jobs.submit(owner, 'request', {'kind': 'capture', 'interface': 'wlan0', 'seconds': 20})
        with patch.object(jobs.wc_jobs, 'start', side_effect=lambda *args, **kw: jobs.STOP.set()), \
                patch.object(jobs, 'stop_radio'):
            jobs.execute(value)
        self.assertEqual(jobs.get(value['id'], owner)['state'], 'failed')
        self.assertIn('restoration is unconfirmed', jobs.get(value['id'], owner)['result']['error'])

    def test_revocation_terminates_an_actual_diagnostic_process(self):
        principal = self.principal()
        value = jobs.submit(principal, 'request', {'kind': 'ping', 'target': '192.0.2.1', 'seconds': 20})
        marker = self.directory / 'child-started'
        command = [sys.executable, '-c', f'from pathlib import Path; import time; Path({str(marker)!r}).touch(); time.sleep(30)']
        with patch.dict(jobs.wc_diagnostics.COMMANDS, {'ping': command}):
            worker = threading.Thread(target=jobs.execute, args=(value,))
            worker.start()
            deadline = time.monotonic() + 5
            while not marker.exists() and worker.is_alive() and time.monotonic() < deadline:
                time.sleep(.01)
            try:
                self.assertTrue(marker.exists())
                auth.revoke(principal['id'])
                worker.join(5)
                self.assertFalse(worker.is_alive())
                self.assertEqual(jobs.get(value['id'], {'kind': 'browser'})['state'], 'cancelled')
            finally:
                jobs.STOP.set()
                worker.join(5)

    def test_actual_diagnostic_process_and_output_are_bounded(self):
        owner = {'kind': 'browser'}
        value = jobs.submit(owner, 'request', {'kind': 'ping', 'target': '192.0.2.1', 'seconds': 1})
        command = [sys.executable, '-c', 'import time; print("x"*16000, flush=True); time.sleep(30)']
        with patch.dict(jobs.wc_diagnostics.COMMANDS, {'ping': command}):
            started = time.monotonic()
            jobs.execute(value)
        finished = jobs.get(value['id'], owner)
        self.assertLess(time.monotonic() - started, 8)
        self.assertEqual(finished['state'], 'failed')
        self.assertEqual(len(finished['result']['output']), 8192)


class PublishingAndResults(Fixture):
    def test_disabled_publisher_does_not_collect_events(self):
        mqtt.enqueue({'job_id': 'a' * 32, 'state': 'completed'})
        self.assertEqual(mqtt.queued(), [])

    def test_mqtt_secrets_are_not_returned_and_invalid_trust_is_rejected(self):
        mqtt.configure({'enabled': True, 'host': 'broker.example', 'password': 'sensitive-value', 'port': 8883})
        self.assertNotIn('sensitive-value', json.dumps(mqtt.status()))
        with self.assertRaises((ValueError, ssl.SSLError)):
            mqtt.configure({'enabled': True, 'host': 'broker.example', 'ca_pem': 'not a CA'})
        self.assertTrue(mqtt.status()['enabled'])

    def test_queue_age_size_and_event_schema_are_bounded(self):
        mqtt.configure({'enabled': True, 'host': 'broker.example'})
        with patch.object(mqtt, 'MAX_BYTES', 400):
            for _ in range(10):
                mqtt.enqueue({'job_id': 'a' * 32, 'state': 'completed'})
            self.assertLessEqual(sum(len(row['body']) for row in mqtt.queued()), 400)
        with self.assertRaises(ValueError):
            mqtt.enqueue({'job_id': 'a' * 32, 'state': 'completed', 'packet': 'private'})
        with patch.object(mqtt.time, 'time', return_value=time.time() + 86401):
            self.assertEqual(mqtt.queued(), [])

    def test_mqtt_uses_verified_tls_and_only_sensor_topics(self):
        event = __import__('threading').Event()
        client = mqtt.make_client({'host': 'broker.example'}, event)
        self.assertEqual(client._ssl_context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(client._ssl_context.check_hostname)
        self.assertEqual(client._will_topic.decode(), mqtt.topic() + '/availability')
        self.assertTrue(client._will_retain)

    def test_telemetry_excludes_identity_and_raw_network_observations(self):
        with patch.object(portal.wc_console, 'snapshot', return_value={'hostname': 'private-host', 'board': 'serial', 'disk': {}, 'thermal_monitor': {'stale': True, 'cpu_usage_percent': 90}, 'client_mac': 'private'}):
            value = mqtt.safe_health()
        self.assertIsNone(value['cpu_usage_percent'])
        self.assertNotIn('private', json.dumps(value))

    def test_linked_investigation_has_files_metadata_csv_and_checksums(self):
        run = results.create('capture', {'interface': 'wlan0'})
        directory = results.TOOLS / 'capture' / 'runs' / run['id']
        directory.mkdir(parents=True)
        (directory / 'sample.pcap').write_bytes(b'fixture capture')
        results.link_directory(run['id'], directory, 'capture')
        self.assertEqual(results.listing()['artifacts'][0]['run_id'], run['id'])
        path = results.bundle([run['id']], [])
        with zipfile.ZipFile(path) as archive:
            self.assertIn('metadata.json', archive.namelist())
            self.assertIn('summary.csv', archive.namelist())
            self.assertIn(hashlib.sha256(b'fixture capture').hexdigest(), archive.read('SHA256SUMS').decode())

    def test_bundle_rejects_symlinks_and_unknown_ids(self):
        with self.assertRaises(ValueError):
            results.bundle([], ['a' * 32])
        run = results.create('capture', {})
        directory = results.TOOLS / 'capture' / 'runs' / run['id']
        directory.mkdir(parents=True)
        outside = self.directory / 'private'
        outside.write_text('private')
        (directory / 'leak.pcap').symlink_to(outside)
        results.link_directory(run['id'], directory, 'capture')
        self.assertEqual(results.listing()['artifacts'], [])

    def test_pagination_and_boot_recovery(self):
        for _ in range(4):
            results.create('capture', {}, 'running')
        self.assertEqual(len(results.listing(2, 2)['runs']), 2)
        self.assertEqual(results.listing()['total_runs'], 4)
        results.reconcile()
        self.assertEqual({run['state'] for run in results.listing()['runs']}, {'failed'})


class CertificateManagement(Fixture):
    def issue(self, public_key, names=('sensor.lab.example',), expired=False):
        now = datetime.now(timezone.utc)
        root_key = ec.generate_private_key(ec.SECP256R1())
        subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'Fixture Lab CA')])
        root = x509.CertificateBuilder().subject_name(subject).issuer_name(subject).public_key(root_key.public_key()).serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=10)).add_extension(x509.BasicConstraints(ca=True, path_length=0), True).sign(root_key, hashes.SHA256())
        leaf = x509.CertificateBuilder().subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, names[0])])).issuer_name(subject).public_key(public_key).serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(days=2)).not_valid_after(now - timedelta(days=1) if expired else now + timedelta(days=1)).add_extension(x509.BasicConstraints(ca=False, path_length=None), True).add_extension(x509.SubjectAlternativeName([x509.DNSName(name) for name in names]), False).add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), False).sign(root_key, hashes.SHA256())
        return pem(leaf), pem(root)

    def prepare(self):
        request = certificates.csr(['sensor.lab.example'])
        key = serialization.load_pem_private_key((certificates.ROOT / 'pending.key').read_bytes(), None)
        leaf, ca = self.issue(key.public_key())
        (certificates.ROOT / 'key.pem').write_bytes((certificates.ROOT / 'pending.key').read_bytes())
        (certificates.ROOT / 'cert.pem').write_text(leaf)
        certificates.bootstrap()
        return key, leaf, ca

    def test_csr_key_is_local_and_reboot_bootstrap_preserves_identity(self):
        _, leaf, _ = self.prepare()
        before = os.readlink(certificates.ROOT / 'live')
        certificates.bootstrap()
        self.assertEqual(os.readlink(certificates.ROOT / 'live'), before)
        self.assertEqual(certificates.status()['fingerprint_sha256'], x509.load_pem_x509_certificate(leaf.encode()).fingerprint(hashes.SHA256()).hex().upper())
        self.assertEqual((certificates.ROOT / 'pending.key').stat().st_mode & 0o777, 0o600)

    def test_valid_chain_activates_as_one_pair(self):
        _, leaf, ca = self.prepare()
        certificates.activate(leaf, ca, reload=False)
        self.assertNotEqual(os.readlink(certificates.ROOT / 'live'), 'versions/legacy')
        self.assertEqual((certificates.ROOT / 'live/cert.pem').read_text(), leaf)
        self.assertEqual((certificates.ROOT / 'live/key.pem').read_bytes(), (certificates.ROOT / 'pending.key').read_bytes())

    def test_valid_chain_still_waits_for_current_time_and_preserves_active_identity(self):
        _, leaf, ca = self.prepare()
        previous = os.readlink(certificates.ROOT / 'live')
        with patch.object(wc_time, 'require_ready', side_effect=ValueError('Waiting for current UTC')):
            with self.assertRaisesRegex(ValueError, 'Waiting for current UTC'):
                certificates.activate(leaf, ca, reload=False)
        self.assertEqual(os.readlink(certificates.ROOT / 'live'), previous)

    def test_wrong_key_name_expiry_and_ca_are_rejected(self):
        key, leaf, ca = self.prepare()
        bad_key = ec.generate_private_key(ec.SECP256R1())
        for wrong_leaf, wrong_ca in (self.issue(bad_key.public_key()), self.issue(key.public_key(), ('wrong.example',)), self.issue(key.public_key(), expired=True), (leaf, self.issue(key.public_key())[1])):
            # The independently generated CA in the final case cannot verify the leaf.
            with self.assertRaises((ValueError, subprocess.CalledProcessError)):
                certificates.activate(wrong_leaf, wrong_ca, reload=False)
        self.assertEqual(os.readlink(certificates.ROOT / 'live'), 'versions/legacy')

    def test_a_refused_certificate_is_explained_and_never_reads_as_a_broken_sensor(self):
        # Each of these was an OSError or SubprocessError, which the console reports as a part that does not answer.
        key, leaf, ca = self.prepare()
        other_ca = self.issue(key.public_key())[1]
        for chain, trust, words in (('hello', ca, 'not readable'), (leaf, 'hello', 'not readable'), (leaf, other_ca, 'did not issue this certificate')):
            with self.assertRaisesRegex(ValueError, words):
                certificates.activate(chain, trust, reload=False)
        with self.assertRaisesRegex(ValueError, 'not readable'):
            certificates.configure_acme(True, 'https://ca.example/acme/directory', ['sensor.lab.example'], 'hello')
        (certificates.ROOT / 'pending.json').unlink()
        with self.assertRaisesRegex(ValueError, 'Generate a certificate request'):
            certificates.activate(leaf, ca, reload=False)
        self.assertEqual(os.readlink(certificates.ROOT / 'live'), 'versions/legacy')

    def test_nginx_failure_restores_previous_certificate(self):
        _, leaf, ca = self.prepare()
        before = os.readlink(certificates.ROOT / 'live')
        with patch.object(certificates.subprocess, 'run') as run:
            run.side_effect = [Mock(returncode=0), subprocess.CalledProcessError(1, 'nginx'), Mock(returncode=0)]
            with self.assertRaises(subprocess.CalledProcessError):
                certificates.activate(leaf, ca)
        self.assertEqual(os.readlink(certificates.ROOT / 'live'), before)

    def test_acme_configuration_requires_https_verified_ca_and_names(self):
        _, _, ca = self.prepare()
        for url in ('http://ca.example/directory', 'https://user:secret@ca.example/directory'):
            with self.assertRaises(ValueError):
                certificates.configure_acme(True, url, ['sensor.lab.example'], ca)
        certificates.configure_acme(True, 'https://ca.example/acme/directory', ['sensor.lab.example'], ca)
        self.assertNotIn(ca, json.dumps(certificates.status()))

    def test_owner_can_disable_acme_without_supplying_names_or_ca(self):
        self.prepare()
        response = self.client.put(portal.API + '/security/acme', headers=self.owner(), json={'enabled': False})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()['acme']['enabled'])


if __name__ == '__main__':
    unittest.main()
