#!/usr/bin/env python3
"""ACME renewal state and its clock watcher: no restart loop on stale enrolling."""
import os as _os, tempfile as _tempfile
_os.environ.setdefault('WC_RUNTIME_ROOT', _tempfile.mkdtemp(prefix='wc-run-'))
import hashlib
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import types
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'packaging/unified/runtime'))
import wc_certificates
import wc_integrations
import wc_mqtt
import wc_orb
import wc_radius
import wc_radius_progress
import wc_results
import wc_runtime
import wc_time
import wc_time_consumers


def load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader); module = importlib.util.module_from_spec(spec)
    loader.exec_module(module); return module


thermal = load('wc_thermal', ROOT / 'userpatches/overlay/usr/local/sbin/wc-thermal')


class Temp(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.base = Path(self.tmp.name)
        self.run_root = patch.object(wc_runtime, 'ROOT', self.base / 'run'); self.run_root.start()

    def tearDown(self):
        self.run_root.stop(); self.tmp.cleanup()


class Acme(Temp):
    def fake_acme(self):
        modules = {name: types.ModuleType(name) for name in ('acme', 'acme.client', 'acme.messages', 'acme.challenges', 'josepy')}
        for name in ('client', 'messages', 'challenges'):
            setattr(modules['acme'], name, modules['acme.' + name])
        return patch.dict(sys.modules, modules)

    def test_valid_certificate_records_a_terminal_state_without_enrolling(self):
        root = self.base / 'tls'; (root / 'live').mkdir(parents=True)
        ca = b'-----BEGIN CERTIFICATE-----\nca\n-----END CERTIFICATE-----\n'
        (root / 'live/ca.pem').write_bytes(ca)
        (root / 'acme.json').write_text(json.dumps({'enabled': True, 'ca_sha256': hashlib.sha256(ca).hexdigest(), 'names': ['sensor.local']}))
        states = []
        real = wc_certificates.wc_identity.atomic
        def record(path, text, *a, **k):
            if Path(path).name == 'renewal.json':
                states.append(json.loads(text)['state'])
            return real(path, text, *a, **k)
        valid = {'self_signed': False, 'names': ['sensor.local'], 'valid_from': time.time() - 86400, 'expires': time.time() + 60 * 86400}
        with self.fake_acme(), patch.object(wc_certificates, 'ROOT', root), patch.object(wc_certificates, 'status', return_value=valid), \
             patch.object(wc_certificates.wc_identity, 'atomic', side_effect=record):
            for _ in range(3):
                wc_certificates._renew()
        self.assertEqual(states, ['current'], 'enrolling must never be written for a still-valid certificate, nor repeated')
        self.assertEqual(json.loads((root / 'renewal.json').read_text())['state'], 'current')

    def test_watcher_cannot_restart_loop_on_a_stale_enrolling(self):
        tls = self.base / 'tls'; tls.mkdir()
        (tls / 'acme.json').write_text(json.dumps({'enabled': True}))
        (tls / 'renewal.json').write_text(json.dumps({'state': 'enrolling', 'time': 0}))
        starts = []
        clock = [1000.0]
        def run(args, **kwargs):
            if args[:2] == ['systemctl', 'start']:
                starts.append(clock[0])
            return types.SimpleNamespace(returncode=0, stdout='')
        with patch.object(wc_certificates, 'ROOT', tls), patch.object(wc_time_consumers, 'RUNTIME', self.base / 'run/wc-time'), \
             patch.object(wc_time_consumers, 'units', return_value=set()), patch.object(wc_time_consumers, 'radius_units', return_value=set()), \
             patch.object(wc_time_consumers, 'active', return_value=False), patch.object(wc_time_consumers.subprocess, 'run', side_effect=run), \
             patch('time.monotonic', lambda: clock[0]):
            for _ in range(120):  # ten minutes of 5 s reconcile ticks
                wc_time_consumers.reconcile(True)
                clock[0] += 5
        self.assertLessEqual(len(starts), 2)
        self.assertTrue(all(b - a >= wc_time_consumers.CERTIFICATE_RETRY_SECONDS for a, b in zip(starts, starts[1:])))


if __name__ == '__main__':
    unittest.main()
