#!/usr/bin/env python3
"""Health history in RAM, the last-alive breadcrumb and change-driven indexing."""
import os as _os, tempfile as _tempfile
_os.environ.setdefault('WC_RUNTIME_ROOT', _tempfile.mkdtemp(prefix='wc-run-'))  # live state (wc_runtime) stays out of /run
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'packaging/unified/runtime'))
import wc_console as console
import wc_results as results
import wc_orb as orb
import wc_mqtt as mqtt
import wc_integrations as store
import wc_time

LEAN = {'created', 'cpu_usage_percent', 'memory_available_bytes', 'disk_free_bytes'}


def fake_snapshot(boot='boot-a', clock=[1792400000.0]):
    clock[0] += 15
    return {'time': clock[0], 'boot_id': boot, 'clock': {'certificate_ready': True, 'estimated_error_seconds': 0.2},
            'release': {'WC_VERSION': '2.0.0'}, 'load': [0.5, 0.4, 0.3],
            'memory': {'MemTotal': 1 << 30, 'MemAvailable': 300 << 20}, 'disk': {'total': 4 << 30, 'free': 3 << 30},
            'thermal_monitor': {'cpu_usage_percent': 12.5, 'stale': False}}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); base = Path(self.tmp.name)
        self.patches = [patch.object(results, 'ROOT', base / 'reports'), patch.object(results, 'TOOLS', base / 'tools'),
                        patch.object(results, 'RUNTIME', base / 'run'), patch.object(console, 'RING', base / 'run/health.json')]
        for p in self.patches: p.start()
        self.base = base

    def tearDown(self):
        for p in self.patches: p.stop()
        self.tmp.cleanup()


class Ring(Base):
    def test_ring_keeps_one_hour_in_ram_and_serves_the_lean_contract(self):
        with patch.object(console, 'snapshot', fake_snapshot):
            for i in range(300):
                console.sample(uptime=30 + 15 * i)
        rows = console.history()
        self.assertEqual(len(rows), 240)
        self.assertEqual(set(rows[0]), LEAN)
        self.assertEqual([r['created'] for r in rows], sorted(r['created'] for r in rows))
        self.assertEqual(rows[-1]['cpu_usage_percent'], 12.5)
        self.assertTrue(console.RING.is_relative_to(self.base / 'run'))
        self.assertFalse((results.ROOT / 'index.sqlite').exists(), 'samples must not touch the on-disk index')

    def test_history_starts_empty_after_reboot_and_hides_stale_cpu(self):
        self.assertEqual(console.history(), [])
        stale = fake_snapshot(); stale['thermal_monitor']['stale'] = True
        with patch.object(console, 'snapshot', lambda: stale):
            console.sample(uptime=40)
        self.assertIsNone(console.history()[-1]['cpu_usage_percent'])


class Breadcrumb(Base):
    def test_written_every_five_minutes_not_every_sample(self):
        writes = []
        real = console.breadcrumb
        with patch.object(console, 'snapshot', fake_snapshot), \
             patch.object(console, 'breadcrumb', side_effect=lambda *a, **k: writes.append(a[2]) or real(*a, **k)):
            for i in range(240):  # one hour of 15 s samples
                console.sample(uptime=30 + 15 * i)
        self.assertEqual(len(writes), 12)
        self.assertTrue(all(b - a >= console.BREADCRUMB_SECONDS for a, b in zip(writes, writes[1:])))
        record = json.loads((results.ROOT / 'last-alive.json').read_text())
        self.assertEqual((record['reason'], record['boot_id'], record['memory_available_bytes']), ('periodic', 'boot-a', 300 << 20))
        self.assertLessEqual(len(json.dumps(record)), 512)

    def test_the_record_carries_a_write_speed_only_with_that_part_on(self):
        import wc_storage
        for on in (False, True):
            with self.subTest(on=on), patch.object(wc_storage.wc_parts, 'WRITE_SPEED', on):
                self.assertEqual('write_speed' in console.breadcrumb(fake_snapshot(), 'periodic', uptime=60), on)

    def test_new_boot_keeps_the_previous_boots_last_record_and_shutdown_is_marked(self):
        with patch.object(console, 'snapshot', fake_snapshot):
            console.sample(uptime=600)
        console.breadcrumb(fake_snapshot(), 'shutdown', uptime=700)
        with patch.object(console, 'snapshot', lambda: fake_snapshot('boot-b')):
            console.sample(uptime=40)
        previous = json.loads((results.ROOT / 'last-alive.previous.json').read_text())
        current = json.loads((results.ROOT / 'last-alive.json').read_text())
        self.assertEqual((previous['boot_id'], previous['reason'], previous['uptime_seconds']), ('boot-a', 'shutdown', 700))
        self.assertEqual((current['boot_id'], current['reason']), ('boot-b', 'periodic'))
        self.assertEqual(sorted(p.name for p in results.ROOT.iterdir() if 'alive' in p.name),
                         ['last-alive.json', 'last-alive.previous.json'])


class Indexing(Base):
    def capture(self, name):
        directory = results.TOOLS / 'capture/captures'; directory.mkdir(parents=True, exist_ok=True)
        (directory / name).write_bytes(b'pcap')

    def names(self):
        return sorted(a['name'] for a in results.listing()['artifacts'])

    def test_unchanged_tree_does_not_open_the_database(self):
        self.capture('first.pcap')
        self.assertTrue(results.index_files())
        with patch.object(results, 'database', side_effect=AssertionError('database opened')):
            for _ in range(10):
                self.assertFalse(results.index_files())

    def test_finished_capture_is_listed_on_the_next_sample(self):
        clock = [1000.0]
        with patch.object(results.time, 'monotonic', lambda: clock[0]):
            self.capture('first.pcap'); results.index_files()
            clock[0] += 15
            self.capture('second.pcapng')
            self.assertTrue(results.index_files())  # the next 15 s sample
            self.assertEqual(self.names(), ['first.pcap', 'second.pcapng'])

    def test_full_rescan_every_few_minutes_even_without_a_directory_change(self):
        clock = [1000.0]
        with patch.object(results.time, 'monotonic', lambda: clock[0]):
            self.capture('first.pcap'); results.index_files()
            clock[0] += results.FULL_INDEX_SECONDS - 1
            self.assertFalse(results.index_files())
            clock[0] += 2
            self.assertTrue(results.index_files())


class Storage(Base):
    def test_schema_and_mode_are_set_once_per_process(self):
        chmods = []
        real = Path.chmod
        with patch.object(Path, 'chmod', lambda self, mode: chmods.append(self.name) or real(self, mode)):
            for _ in range(5):
                with results.database() as db:
                    db.execute('SELECT 1')
        self.assertEqual(chmods.count('index.sqlite'), 1)
        self.assertEqual((results.ROOT / 'index.sqlite').stat().st_mode & 0o777, 0o600)

    def test_former_health_table_is_retired_without_leaving_an_orphan(self):
        results.ROOT.mkdir(parents=True)
        db = sqlite3.connect(results.ROOT / 'index.sqlite')
        db.execute('CREATE TABLE health (created INTEGER PRIMARY KEY, value TEXT)')
        db.executemany('INSERT INTO health VALUES (?,?)', [(i, 'x' * 2000) for i in range(2000)])
        db.commit(); db.close()
        before = (results.ROOT / 'index.sqlite').stat().st_size
        self.assertTrue(results.retire_health())
        with results.database() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='health'").fetchone())
        self.assertLess((results.ROOT / 'index.sqlite').stat().st_size, before // 10)
        self.assertFalse(results.retire_health())


class OrbSettings(unittest.TestCase):
    def test_unchanged_settings_are_not_rewritten_by_reconcile(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(orb, 'DATA', Path(temp)):
            writes = []
            real = orb.atomic
            with patch.object(orb, 'atomic', side_effect=lambda *a, **k: writes.append(a[0]) or real(*a, **k)):
                value = {'enabled': True, 'holds': {}, 'updates': False}
                for _ in range(20):
                    orb.save(value)
                self.assertEqual(len(writes), 1)
                orb.save({**value, 'enabled': False})
                self.assertEqual(len(writes), 2)


class MqttHeartbeat(unittest.TestCase):
    def test_publisher_heartbeat_is_written_to_ram_not_data(self):
        class Stop(Exception):
            pass
        written = []
        def fake_atomic(path, *args, **kwargs):
            written.append(Path(path))
            raise Stop
        with tempfile.TemporaryDirectory() as temp, \
             patch.object(store, 'ROOT', Path(temp) / 'data/integrations'), \
             patch.object(mqtt, 'STATUS', Path(temp) / 'run/status.json'), \
             patch.object(mqtt, 'atomic', fake_atomic), \
             patch.object(mqtt, 'directory', lambda: Path(temp) / 'data/integrations/mqtt'), \
             patch.object(wc_time, 'snapshot', return_value={'certificate_ready': False, 'reason': 'test'}):
            old = Path(temp) / 'data/integrations/mqtt/status.json'
            old.parent.mkdir(parents=True); old.write_text('{"state": "connected", "time": 0}')
            with self.assertRaises(Stop):
                mqtt.run()
            self.assertEqual(written, [Path(temp) / 'run/status.json'])
            self.assertFalse((Path(temp) / 'data/integrations/mqtt/status.json').exists())
            self.assertFalse(any((Path(temp) / 'data').rglob('status.json')))

    def test_status_reads_the_ram_heartbeat_and_treats_stale_as_unavailable(self):
        with tempfile.TemporaryDirectory() as temp, \
             patch.object(store, 'ROOT', Path(temp) / 'data/integrations'), \
             patch.object(mqtt, 'STATUS', Path(temp) / 'run/status.json'):
            mqtt.configure({'enabled': True, 'host': 'broker.example'})
            self.assertEqual(mqtt.status()['publisher'], {'state': 'unavailable'})
            mqtt.STATUS.parent.mkdir(parents=True)
            mqtt.STATUS.write_text(json.dumps({'state': 'connecting', 'time': time.time(), 'reason': None}))
            self.assertEqual(mqtt.status()['publisher']['state'], 'connecting')


if __name__ == '__main__':
    unittest.main()
