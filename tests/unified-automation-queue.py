#!/usr/bin/env python3
"""Automation job poll: no per-second database churn, no slower job start."""
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'packaging/unified/runtime'))
import wc_automation as jobs
import wc_integrations as auth
import wc_radius_jobs


class Queue(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patches = [patch.object(auth, 'ROOT', Path(self.tmp.name) / 'integrations'),
                        patch.object(wc_radius_jobs, 'recover'), patch.object(jobs, 'reconcile'),
                        patch.object(jobs.signal, 'signal')]  # the worker runs in a thread here
        for p in self.patches:
            p.start()
        jobs.STOP.clear()
        self.started = []
        self.picked = threading.Event()

    def tearDown(self):
        jobs.STOP.set()
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def execute(self, job):
        self.started.append((time.monotonic(), job['id']))
        jobs.update(job['id'], 'completed', {})
        self.picked.set()

    def worker(self):
        thread = threading.Thread(target=jobs.run, daemon=True)
        thread.start()
        deadline = time.monotonic() + 5
        while not (auth.ROOT / 'integrations.sqlite').exists() and time.monotonic() < deadline:
            time.sleep(.01)
        time.sleep(.2)
        return thread

    def test_idle_worker_neither_reopens_the_database_nor_churns_its_wal(self):
        connects = []
        real = sqlite3.connect
        with patch.object(jobs, 'execute', self.execute), \
             patch.object(auth.sqlite3, 'connect', side_effect=lambda *a, **k: connects.append(a[0]) or real(*a, **k)):
            thread = self.worker()
            opened = len(connects)
            wal = auth.ROOT / 'integrations.sqlite-wal'
            presence = set()
            end = time.monotonic() + 3.5
            while time.monotonic() < end:
                presence.add(wal.exists())
                time.sleep(.02)
            self.assertEqual(len(connects), opened, 'the idle poll opened the database')
            self.assertEqual(presence, {True}, 'WAL file was created and deleted while idle')
            # The idle reader holds no snapshot, so a checkpoint can complete.
            db = real(auth.ROOT / 'integrations.sqlite')
            self.assertEqual(db.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()[0], 0)
            db.close()
            jobs.STOP.set(); thread.join(3)
            self.assertFalse(thread.is_alive())

    def test_job_start_latency_is_within_one_poll(self):
        with patch.object(jobs, 'execute', self.execute):
            thread = self.worker()
            submitted = time.monotonic()
            value = jobs.submit({'kind': 'browser'}, 'latency', {'kind': 'ping', 'target': '192.0.2.1', 'seconds': 5})
            self.assertTrue(self.picked.wait(5))
            latency = self.started[0][0] - submitted
            self.assertEqual(self.started[0][1], value['id'])
            self.assertLess(latency, jobs.POLL_SECONDS + 0.5)
            jobs.STOP.set(); thread.join(3)

    def test_stop_interrupts_the_idle_wait(self):
        with patch.object(jobs, 'execute', self.execute):
            thread = self.worker()
            stopped = time.monotonic()
            jobs.STOP.set(); thread.join(3)
            self.assertFalse(thread.is_alive())
            self.assertLess(time.monotonic() - stopped, 0.5)


class Schema(unittest.TestCase):
    def test_modes_and_schema_are_set_once_and_restored_if_the_file_vanishes(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(auth, 'ROOT', Path(temp) / 'integrations'):
            chmods = []
            real = Path.chmod
            with patch.object(Path, 'chmod', lambda self, mode: chmods.append(self.name) or real(self, mode)):
                for _ in range(5):
                    with auth.database() as db:
                        db.execute('SELECT COUNT(*) FROM jobs').fetchone()
                self.assertLessEqual(chmods.count('integrations.sqlite'), 1)
                (auth.ROOT / 'integrations.sqlite').unlink()
                with auth.database() as db:
                    db.execute('SELECT COUNT(*) FROM jobs').fetchone()
            self.assertEqual((auth.ROOT / 'integrations.sqlite').stat().st_mode & 0o777, 0o600)


if __name__ == '__main__':
    unittest.main()
