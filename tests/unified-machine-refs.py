#!/usr/bin/env python3
"""tools/release/generate-machine-refs.py: the release's OpenAPI, MCP tool and MQTT references."""
import os as _os, tempfile as _tempfile
_os.environ.setdefault('WC_RUNTIME_ROOT', _tempfile.mkdtemp(prefix='wc-run-'))  # live state stays out of /run
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
GENERATOR = ROOT / 'tools/release/generate-machine-refs.py'
os.environ['WC_PORTAL_ASSETS'] = str(ROOT / 'packaging/unified/portal')
sys.path.insert(0, str(ROOT / 'tools/sensor-mcp'))
sys.path.insert(0, str(ROOT / 'packaging/unified'))
sys.path.insert(0, str(ROOT / 'packaging/unified/runtime'))
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator
import wc_portal as portal
import wc_integrations as auth
import wc_mqtt as mqtt
import wc_time

VERSION = '9.9.9'
NAMES = {kind: f'wlan-commander-sensor-{VERSION}-{kind}.json' for kind in ('openapi', 'mcp-tools', 'mqtt-schema')}


def generate(out, seed='0'):
    return subprocess.run([sys.executable, str(GENERATOR), '--version', VERSION, '--out', str(out)],
                          cwd=ROOT, capture_output=True, text=True, timeout=120,
                          env={**os.environ, 'PYTHONHASHSEED': seed})


class Generated(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.out = Path(cls.tmp.name) / 'release'
        result = generate(cls.out)
        if result.returncode:
            raise AssertionError(result.stdout + result.stderr)
        cls.refs = {kind: json.loads((cls.out / name).read_text()) for kind, name in NAMES.items()}

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_writes_exactly_the_three_release_assets(self):
        self.assertEqual(sorted(path.name for path in self.out.iterdir()), sorted(NAMES.values()))

    def test_output_is_byte_identical_across_runs_and_hash_seeds(self):
        with tempfile.TemporaryDirectory() as other:
            result = generate(Path(other), seed='4242')
            self.assertEqual(result.returncode, 0, result.stderr)
            for name in NAMES.values():
                self.assertEqual((Path(other) / name).read_bytes(), (self.out / name).read_bytes(), name)
                text = (self.out / name).read_text()
                self.assertTrue(text.endswith('}\n'))
                self.assertEqual(text, json.dumps(json.loads(text), indent=2, sort_keys=True, ensure_ascii=False) + '\n')

    def test_refuses_to_replace_a_release_file_or_take_a_bad_version(self):
        result = generate(self.out)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('never replaced', result.stderr)
        result = subprocess.run([sys.executable, str(GENERATOR), '--version', 'v2.1', '--out', str(self.out)],
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 2)

    def test_openapi_is_what_the_device_route_serves_for_that_release(self):
        value = self.refs['openapi']
        self.assertEqual(value['info'], {'title': 'WLAN Commander device API', 'version': VERSION})
        self.assertEqual(set(value['components']['securitySchemes']), {'IntegrationBearer', 'NativeBearer', 'BrowserSession'})
        self.assertEqual(value['paths'][portal.API + '/integrations/self']['get']['security'], [{'IntegrationBearer': []}])
        with tempfile.TemporaryDirectory() as directory:
            directory = Path(directory)
            release = directory / 'wlan-commander-release'
            release.write_text(f'WC_PRODUCT=wlan-commander-sensor\nWC_VERSION={VERSION}\n')
            with patch.object(auth, 'ROOT', directory / 'integrations'), patch.object(portal, '_pam_auth', return_value=True), \
                    patch.object(portal.wc_identity, 'read_state', return_value={'mode': 'configured'}), \
                    patch.object(wc_time, 'require_ready', return_value={'certificate_ready': True}), \
                    patch.object(portal, 'RELEASE_FILE', release), \
                    TestClient(portal.app, base_url='https://sensor.local') as client:
                portal.sessions.clear()
                client.post(portal.API + '/auth/session', json={'username': 'wlanpi', 'password': 'test-password'})
                served = client.get(portal.API + '/openapi.json')
                portal.sessions.clear()
        self.assertEqual(served.status_code, 200)
        self.assertEqual(served.json(), value)

    def test_mcp_tools_carry_scope_safety_and_input_schema(self):
        value = self.refs['mcp-tools']
        self.assertEqual(value['version'], VERSION)
        self.assertEqual(value['scopes'], sorted(auth.SCOPES))
        tools = {tool['name']: tool for tool in value['tools']}
        self.assertEqual([tool['name'] for tool in value['tools']], sorted(tools))
        for tool in value['tools']:
            self.assertEqual(set(tool), {'name', 'description', 'scope', 'readOnly', 'destructive', 'annotations', 'inputSchema'})
            self.assertTrue(tool['description'])
            self.assertEqual(tool['inputSchema']['type'], 'object')
            self.assertIn(tool['scope'], auth.SCOPES | {None})
            self.assertFalse(tool['readOnly'] and tool['destructive'], tool['name'])
        for name, scope, read_only, destructive in [
                ('sensor_health', 'health:read', True, False), ('sensor_results', 'results:read', True, False),
                ('start_scan', 'scan:run', False, True), ('start_capture', 'capture:run', False, True),
                ('run_network_test', 'network:run', False, True), ('radius_status', 'radius:read', True, False),
                ('validate_radius_test', 'radius:test', True, False), ('delete_radius_entry', 'radius:write', False, True),
                ('radius_service', 'radius:control', False, True), ('export_radius_identity', 'radius:secrets', False, True),
                ('list_jobs', None, True, False), ('job_status', None, True, False), ('cancel_job', None, False, True)]:
            self.assertEqual((tools[name]['scope'], tools[name]['readOnly'], tools[name]['destructive']),
                             (scope, read_only, destructive), name)
        self.assertEqual(tools['delete_radius_entry']['annotations'], {'destructiveHint': True})
        self.assertEqual(tools['start_scan']['inputSchema']['required'], ['interface', 'request_id'])
        # Every scope that gates a tool is accounted for; artifacts:read gates none today.
        self.assertEqual({tool['scope'] for tool in value['tools']} - {None}, auth.SCOPES - {'artifacts:read'})

    def test_mqtt_schema_accepts_what_the_publisher_actually_sends(self):
        value = self.refs['mqtt-schema']
        Draft202012Validator.check_schema(value)
        self.assertEqual(value['version'], VERSION)
        self.assertEqual([(t['topic'].rsplit('/', 1)[1], t['qos'], t['retain']) for t in value['x-topics']],
                         [('availability', 1, True), ('health', 0, False), ('jobs', 1, False)])
        self.assertTrue(all(t['topic'].startswith(mqtt.TOPIC_PREFIX) for t in value['x-topics']))

        def check(definition, payload):
            Draft202012Validator({**value, '$ref': '#/$defs/' + definition}).validate(payload)

        for state in ('online', 'offline'):
            check('availability', state)
        full = {'disk': {'total': 64 << 30, 'free': 1 << 30}, 'memory': {'MemTotal': 4 << 30, 'MemAvailable': 1 << 30},
                'load': [0.5, 0.25, 0.0], 'thermal_monitor': {'cpu_usage_percent': 12.5, 'stale': False}}
        for snapshot in (full, {'disk': None, 'memory': None, 'load': None, 'thermal_monitor': None},
                         {**full, 'thermal_monitor': {'cpu_usage_percent': 50, 'stale': True}}):
            with patch.object(portal.wc_console, 'snapshot', return_value=snapshot):
                check('health', json.loads(json.dumps(mqtt.safe_health(), allow_nan=False)))
        with patch.object(portal.wc_console, 'snapshot', return_value=full):
            renamed = mqtt.safe_health()
        renamed['cpu'] = renamed.pop('cpu_usage_percent')
        from jsonschema import ValidationError
        with self.assertRaises(ValidationError):  # the schema is strict enough to notice a renamed field
            check('health', renamed)
        with tempfile.TemporaryDirectory() as directory, patch.object(auth, 'ROOT', Path(directory)):
            mqtt.directory().mkdir(parents=True)
            (mqtt.directory() / 'config.json').write_text('{"enabled": true}')
            for state in mqtt.JOB_STATES:
                mqtt.enqueue({'job_id': 'a' * 32, 'state': state})
            bodies = [json.loads(row['body']) for row in mqtt.queued()]
        self.assertEqual([body['state'] for body in bodies], list(mqtt.JOB_STATES))
        for body in bodies:
            check('jobs', body)


if __name__ == '__main__':
    unittest.main()
