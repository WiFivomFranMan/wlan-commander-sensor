#!/usr/bin/env python3
"""Storage-write budgets for the runtime's periodic entry points.

Each entry point runs through one simulated hour against temporary DATA,
ROOT and /run trees. After every tick the DATA and ROOT trees are compared,
so any file created, changed or removed counts as one storage write,
whatever helper made it. /run is free. This catches what a static scan
cannot: loops that rewrite unchanged content, and restart loops such as the
ACME "enrolling" one (test_budget_catches_a_reintroduced_acme_restart_loop).
"""
import os as _os, tempfile as _tempfile
_os.environ.setdefault('WC_RUNTIME_ROOT', _tempfile.mkdtemp(prefix='wc-run-'))
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest.mock import patch
import importlib.machinery
import importlib.util

ROOT = Path(__file__).resolve().parents[1]
# WC_BUDGET_SOURCE points at another checkout to measure an older runtime.
SOURCE = Path(_os.environ.get('WC_BUDGET_SOURCE') or ROOT)
sys.path.insert(0, str(SOURCE / 'packaging/unified/runtime'))
import wc_automation
import wc_certificates
import wc_console
import wc_integrations
import wc_mqtt
import wc_orb
import wc_radius
import wc_radius_jobs
import wc_radius_progress
import wc_results
import wc_runtime
import wc_storage
import wc_time
import wc_time_consumers

loader = importlib.machinery.SourceFileLoader('wc_thermal', str(SOURCE / 'userpatches/overlay/usr/local/sbin/wc-thermal'))
spec = importlib.util.spec_from_loader('wc_thermal', loader); thermal = importlib.util.module_from_spec(spec); loader.exec_module(thermal)

# Writes per simulated hour, per entry point, on storage (DATA plus ROOT).
BUDGET = {
    'sampler': 13,          # 12 breadcrumbs, plus the first index on a new tree
    'orb_hold_refresh': 0,
    'acme_watcher': 2,      # one hourly renewal decision, recorded once
    'mqtt_loop': 0,
    'automation_idle': 1,   # the queue database's WAL index may be flushed once
    'radius_progress': 1,   # the final phase only
    'integration_auth': 6,  # last_used at most every 10 min
    'thermal_history': 1,   # one hourly segment append
    'clock_checkpoint': 13, # 12 checkpoints and previous.json once
    'storage_health': 0,
}


class Storage:
    """Counts storage changes between ticks; /run is not counted."""

    def __init__(self, *roots):
        self.roots, self.writes = roots, 0
        self.last = self.scan()

    def scan(self):
        state = {}
        for root in self.roots:
            for path in Path(root).rglob('*'):
                try:
                    st = path.lstat()
                except OSError:
                    continue
                if path.is_file():
                    state[str(path)] = (st.st_mtime_ns, st.st_size, st.st_ino)
        return state

    def tick(self):
        now = self.scan()
        self.writes += sum(1 for k in set(now) | set(self.last) if now.get(k) != self.last.get(k))
        self.last = now


def snapshot_factory(clock):
    def snapshot():
        return {'time': clock[0], 'boot_id': 'boot', 'clock': {'certificate_ready': True},
                'release': {'WC_VERSION': '2'}, 'load': [0.1, 0.1, 0.1],
                'memory': {'MemAvailable': 1 << 28}, 'disk': {'free': 1 << 30},
                'thermal_monitor': {'cpu_usage_percent': 5.0, 'stale': False}}
    return snapshot


class Budget(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.base = Path(self.tmp.name)
        self.data, self.root, self.run = self.base / 'data', self.base / 'root', self.base / 'run'
        for path in (self.data, self.root, self.run):
            path.mkdir()
        self.patches = [patch.object(wc_runtime, 'ROOT', self.run)]
        for p in self.patches: p.start()
        self.measured = {}

    def tearDown(self):
        for p in self.patches: p.stop()
        self.tmp.cleanup()

    def within(self, name, writes):
        if _os.environ.get('WC_BUDGET_REPORT'):
            print(f'\n  {name}: {writes} writes/hour (budget {BUDGET[name]})', end='')
        self.assertLessEqual(writes, BUDGET[name], f'{name}: {writes} storage writes in a simulated hour (budget {BUDGET[name]})')

    # --- entry points -------------------------------------------------------

    def run_sampler(self):
        clock, uptime = [1792400000.0], [30.0]
        storage = Storage(self.data, self.root)
        with patch.object(wc_console, 'snapshot', snapshot_factory(clock)), \
             patch.object(wc_console, 'RING', self.run / 'wc-console/health.json'), \
             patch.object(wc_results, 'ROOT', self.data / 'reports/console'), patch.object(wc_results, 'TOOLS', self.data / 'tools'), \
             patch.object(wc_results, 'RUNTIME', self.run / 'wc-console'), \
             patch.object(wc_storage, 'RUNTIME', self.run / 'wc-storage'), patch.object(wc_storage, 'PROC', self.base / 'proc'), \
             patch.object(wc_results.time, 'monotonic', lambda: uptime[0]), patch.object(wc_storage.time, 'monotonic', lambda: uptime[0]):
            (self.data / 'tools/capture').mkdir(parents=True)
            for _ in range(240):
                wc_console.sample(uptime=uptime[0])
                storage.tick(); clock[0] += 15; uptime[0] += 15
        return storage.writes

    def test_sampler(self):
        self.within('sampler', self.run_sampler())

    def test_orb_hold_refresh(self):
        data = self.data / 'orb'; data.mkdir()
        (data / 'settings.json').write_text(json.dumps({'enabled': True, 'updates': False, 'holds': {}}, sort_keys=True) + '\n')
        done = types.SimpleNamespace(returncode=0, stdout='', stderr='')
        clock = [time.time()]
        with patch.object(wc_orb, 'DATA', data), patch.object(wc_orb, 'command', return_value=done), \
             patch.object(wc_orb, 'installed', return_value=True), patch.object(wc_orb, 'identity_ready', return_value=True), \
             patch.object(wc_orb.time, 'time', lambda: clock[0]):
            wc_orb.hold('iperf3')
            storage = Storage(self.data)
            for _ in range(240):
                with wc_orb.locked():
                    wc_orb.reconcile_locked(wc_orb.settings())
                storage.tick(); clock[0] += 15
        self.within('orb_hold_refresh', storage.writes)

    def acme_hour(self, regress=False):
        tls = self.data / 'tls'; (tls / 'live').mkdir(parents=True)
        ca = b'ca\n'; (tls / 'live/ca.pem').write_bytes(ca)
        (tls / 'acme.json').write_text(json.dumps({'enabled': True, 'ca_sha256': hashlib.sha256(ca).hexdigest(), 'names': ['s.local']}))
        valid = {'self_signed': False, 'names': ['s.local'], 'valid_from': time.time() - 86400, 'expires': time.time() + 60 * 86400}
        clock = [1000.0]
        running = []
        def systemctl(args, **kwargs):
            if args[:2] == ['systemctl', 'start']:
                wc_certificates.renew()  # the restarted service runs one renewal
            return types.SimpleNamespace(returncode=0, stdout='')
        modules = {name: types.ModuleType(name) for name in ('acme', 'acme.client', 'acme.messages', 'acme.challenges', 'josepy')}
        for name in ('client', 'messages', 'challenges'):
            setattr(modules['acme'], name, modules['acme.' + name])
        regressions = []
        if regress:
            # How it once was: "enrolling" recorded on every attempt and left in place.
            real = wc_certificates._outcome
            regressions = [patch.object(wc_certificates, '_outcome', lambda state, **extra: wc_certificates.wc_identity.atomic(
                               tls / 'renewal.json', json.dumps({'state': 'enrolling', 'time': clock[0]}))),
                           patch.object(wc_time_consumers, '_retry_allowed', lambda: True)]
        with patch.dict(sys.modules, modules), patch.object(wc_certificates, 'ROOT', tls), \
             patch.object(wc_certificates, 'status', return_value=valid), \
             patch.object(wc_certificates.wc_time, 'snapshot', return_value={'certificate_ready': True}), \
             patch.object(wc_certificates.wc_time, 'readiness_lease', lambda: __import__('contextlib').nullcontext()), \
             patch.object(wc_time_consumers, 'RUNTIME', self.run / 'wc-time'), \
             patch.object(wc_time_consumers, 'units', return_value=set()), patch.object(wc_time_consumers, 'radius_units', return_value=set()), \
             patch.object(wc_time_consumers, 'active', return_value=False), patch.object(wc_time_consumers.subprocess, 'run', side_effect=systemctl), \
             patch('time.monotonic', lambda: clock[0]):
            for p in regressions: p.start()
            try:
                wc_certificates.renew()  # the hourly timer
                storage = Storage(self.data)
                for _ in range(720):  # one hour of 5 s watcher ticks
                    wc_time_consumers.reconcile(True)
                    storage.tick(); clock[0] += 5
            finally:
                for p in regressions: p.stop()
        return storage.writes

    def test_acme_watcher(self):
        self.within('acme_watcher', self.acme_hour())

    def test_budget_catches_a_reintroduced_acme_restart_loop(self):
        writes = self.acme_hour(regress=True)
        self.assertGreater(writes, BUDGET['acme_watcher'] * 10, 'the harness must see the old restart loop')

    def test_mqtt_loop(self):
        ticks = [0]
        class Event(threading.Event):
            def wait(self, timeout=None):
                ticks[0] += 1
                if ticks[0] >= 1800:  # one hour of 2 s iterations
                    self.set()
                return self.is_set()
        storage = Storage(self.data)
        with patch.object(wc_mqtt.store, 'ROOT', self.data / 'integrations'), patch.object(wc_mqtt, 'STATUS', self.run / 'wc-mqtt/status.json'), \
             patch.object(wc_mqtt.threading, 'Event', Event), patch('signal.signal'), \
             patch.object(wc_time, 'snapshot', return_value={'certificate_ready': False, 'reason': 'test'}):
            wc_mqtt.run()
        storage.tick()
        self.within('mqtt_loop', storage.writes)

    def test_automation_idle(self):
        with patch.object(wc_automation.auth, 'ROOT', self.data / 'integrations'), patch.object(wc_radius_jobs, 'recover'), \
             patch.object(wc_automation, 'reconcile'), patch.object(wc_automation.signal, 'signal'):
            wc_automation.STOP.clear()
            thread = threading.Thread(target=wc_automation.run, daemon=True); thread.start()
            time.sleep(1.5)
            storage = Storage(self.data)
            time.sleep(4)  # several 1 s polls
            storage.tick()
            wc_automation.STOP.set(); thread.join(5)
        self.within('automation_idle', storage.writes)

    def test_radius_progress(self):
        storage = Storage(self.data)
        with patch.object(wc_radius, 'DATA', self.data / 'radius'):
            for i in range(400):
                wc_radius_progress.write('b' * 32, 'Transferring', bytes=i); storage.tick()
            wc_radius_progress.write('b' * 32, 'Completed'); storage.tick()
        self.within('radius_progress', storage.writes)

    def test_integration_auth(self):
        clock = [time.time()]
        with patch.object(wc_integrations, 'ROOT', self.data / 'integrations'), patch.object(wc_integrations.time, 'time', lambda: clock[0]):
            key = wc_integrations.create('Poller')
            storage = Storage(self.data)
            for _ in range(120):
                wc_integrations.authenticate(key['secret']); storage.tick(); clock[0] += 30
        self.within('integration_auth', storage.writes)

    def test_thermal_history(self):
        history = self.root / 'var/lib/wlan-commander/thermal'
        storage = Storage(self.root)
        hour = 1792400400
        for i in range(121):
            thermal.buffer_history(self.run / 'thermal', {'n': i}, now=hour + 30 * i)
            thermal.flush_history(self.run / 'thermal', history, now=hour + 30 * i)
            storage.tick()
        self.within('thermal_history', storage.writes)

    def test_clock_checkpoint(self):
        class Backend:
            boot_id, at = 'boot', 60.0
            def uptime(self): return self.at
            def utc(self): return 1792252800.0 + self.at
        root = self.data / 'time'; root.mkdir()
        (root / 'checkpoint.json').write_text(json.dumps({'schema': 1, 'boot_id': 'old', 'utc': 1792252000.0, 'anchor': None}))
        manager = wc_time.ClockManager(Backend(), root)
        storage = Storage(self.data)
        for _ in range(12):
            manager.backend.at += 300; manager.checkpoint(); storage.tick()
        self.within('clock_checkpoint', storage.writes)

    def test_storage_health(self):
        storage = Storage(self.data, self.root)
        clock = [0.0]
        with patch.object(wc_storage, 'RUNTIME', self.run / 'wc-storage'), patch.object(wc_storage, 'PROC', self.base / 'proc'):
            for _ in range(240):
                wc_storage.sample(now=clock[0]); wc_storage.report(now=clock[0]); storage.tick(); clock[0] += 15
        self.within('storage_health', storage.writes)


if __name__ == '__main__':
    unittest.main()
