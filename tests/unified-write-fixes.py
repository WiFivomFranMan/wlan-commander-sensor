#!/usr/bin/env python3
"""Nothing is written to the card again when it has not changed."""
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


class Orb(Temp):
    def test_active_listener_hold_refresh_stays_in_ram(self):
        data = self.base / 'orb'; data.mkdir()
        settings = data / 'settings.json'
        settings.write_text(json.dumps({'enabled': True, 'updates': False, 'holds': {}}, sort_keys=True) + '\n')
        command = types.SimpleNamespace(returncode=0, stdout='', stderr='')
        with patch.object(wc_orb, 'DATA', data), patch.object(wc_orb, 'command', return_value=command), \
             patch.object(wc_orb, 'installed', return_value=True), patch.object(wc_orb, 'identity_ready', return_value=True):
            token = wc_orb.hold('iperf3')
            before = settings.stat().st_mtime_ns, settings.read_text()
            clock = [time.time()]
            with patch.object(wc_orb.time, 'time', lambda: clock[0]):
                for _ in range(20):
                    clock[0] += 15
                    with wc_orb.locked():
                        wc_orb.reconcile_locked(wc_orb.settings())
            self.assertEqual((settings.stat().st_mtime_ns, settings.read_text()), before)
            self.assertEqual(json.loads(settings.read_text())['holds'], {}, 'holds are not persisted')
            self.assertIn(token, json.loads(wc_runtime.path(*wc_orb.HOLDS).read_text()))
            self.assertEqual(wc_orb.status()['state'], 'paused')


class Progress(Temp):
    def test_live_progress_is_in_ram_and_the_final_phase_is_durable(self):
        data = self.base / 'radius'
        identifier = 'a' * 32
        with patch.object(wc_radius, 'DATA', data):
            for i in range(40):
                wc_radius_progress.write(identifier, 'Transferring', bytes=i)
            self.assertFalse((data / 'progress').exists(), 'live progress must not touch DATA')
            self.assertEqual(wc_radius_progress.read(identifier)['bytes'], 39)
            wc_radius_progress.write(identifier, 'Completed')
            durable = json.loads((data / 'progress' / (identifier + '.json')).read_text())
            self.assertEqual(durable['phase'], 'Completed')
            self.assertEqual([h['phase'] for h in durable['history']], ['Transferring', 'Completed'])


class Integrations(Temp):
    def test_last_used_is_coalesced_to_once_per_ten_minutes(self):
        with patch.object(wc_integrations, 'ROOT', self.base / 'integrations'):
            key = wc_integrations.create('Lab')
            updates = []
            clock = [time.time()]
            with patch.object(wc_integrations.time, 'time', lambda: clock[0]):
                for _ in range(40):  # twenty minutes of 30 s polling
                    wc_integrations.authenticate(key['secret'])
                    with wc_integrations.database() as db:
                        updates.append(db.execute('SELECT last_used FROM credentials').fetchone()[0])
                    clock[0] += 30
            self.assertLessEqual(len(set(updates)), 3)


class Mqtt(Temp):
    def test_identity_lock_is_not_truncated_on_every_call(self):
        with patch.object(wc_mqtt.store, 'ROOT', self.base / 'integrations'):
            wc_mqtt.device_id()
            lock = wc_mqtt.directory() / 'identity.lock'
            os.utime(lock, ns=(1, 1))
            for _ in range(5):
                wc_mqtt.device_id()
            self.assertEqual(lock.stat().st_mtime_ns, 1)


class Thermal(Temp):
    def test_history_reaches_storage_once_per_hourly_segment_in_the_same_format(self):
        pending, history = self.base / 'run/thermal', self.base / 'history'
        hour = 1792400400  # a whole hour, UTC
        for i in range(120):  # one hour of 30 s samples
            thermal.buffer_history(pending, {'n': i}, now=hour + 30 * i)
            thermal.flush_history(pending, history, now=hour + 30 * i)
        self.assertFalse(history.exists() and any(history.iterdir()), 'nothing is written within the hour')
        thermal.buffer_history(pending, {'n': 120}, now=hour + 3600)
        self.assertEqual(thermal.flush_history(pending, history, now=hour + 3600), 1)
        segment = history / (time.strftime('%Y%m%d-%H', time.gmtime(hour)) + '.jsonl')
        self.assertEqual(segment.read_text().splitlines(), [json.dumps({'n': i}, separators=(',', ':')) for i in range(120)])
        self.assertEqual(thermal.flush_history(pending, history, now=hour + 3601, everything=True), 1)


class Clock(Temp):
    def test_previous_checkpoint_is_written_once_per_process(self):
        class Backend:
            boot_id = 'boot'
            at = 60.0
            def uptime(self): return self.at
            def utc(self): return 1792252800.0 + self.at
        root = self.base / 'time'; root.mkdir()
        (root / 'checkpoint.json').write_text(json.dumps({'schema': 1, 'boot_id': 'old', 'utc': 1792252000.0, 'anchor': None}))
        writes = []
        real = wc_time.atomic
        with patch.object(wc_time, 'atomic', side_effect=lambda path, *a, **k: writes.append(Path(path).name) or real(path, *a, **k)):
            manager = wc_time.ClockManager(Backend(), root)
            for _ in range(12):
                manager.backend.at += 300
                manager.checkpoint()
        self.assertEqual(writes.count('previous.json'), 1)
        self.assertEqual(writes.count('checkpoint.json'), 12)
        self.assertEqual(json.loads((root / 'previous.json').read_text())['boot_id'], 'old')


class Configuration(unittest.TestCase):
    def test_full_rescan_is_hourly(self):
        self.assertEqual(wc_results.FULL_INDEX_SECONDS, 3600)

    def test_kiosk_home_is_runtime(self):
        unit = (ROOT / 'packaging/unified/runtime/wc-kiosk.service').read_text()
        self.assertIn('Environment=HOME=/run/wc-kiosk/home', unit)
        self.assertNotIn('ReadWritePaths=/home/wc-panel', unit)


if __name__ == '__main__':
    unittest.main()
