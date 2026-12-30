#!/usr/bin/env python3
"""The kernel's last words of a crashed start reach the card (packaging/unified/runtime/wc-crash-log)."""
import contextlib
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
import io
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

UNIFIED = Path(__file__).resolve().parents[1] / 'packaging/unified'
sys.path.insert(0, str(UNIFIED / 'runtime'))
loader = SourceFileLoader('wc_crash_log', str(UNIFIED / 'runtime/wc-crash-log'))
loader.exec_module(log := module_from_spec(spec_from_loader('wc_crash_log', loader)))


class CrashLog(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store, self.kept = Path(folder.name) / 'pstore', Path(folder.name) / 'crashes'
        self.store.mkdir()
        release = Path(folder.name) / 'release'
        release.write_text('WC_PRODUCT=x\nWC_VERSION=2.1.63\n')
        self.enterContext(patch.object(log, 'RELEASE', release))

    def test_a_proper_start_writes_nothing(self):
        self.assertEqual(log.collect(self.store, self.kept), [])
        self.assertFalse(self.kept.exists())

    def test_it_is_moved_and_only_root_can_read_it(self):
        (self.store / 'dmesg-ramoops-0').write_bytes(b'<0>[ 42.6] Kernel panic - not syncing\n\xff\n')
        made = log.collect(self.store, self.kept)
        self.assertEqual([p.name for p in made], ['crash-1.txt'])
        self.assertEqual(made[0].read_bytes(), b'# dmesg-ramoops-0, found by 2.1.63\n<0>[ 42.6] Kernel panic - not syncing\n\xff\n')
        self.assertEqual(made[0].stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.kept.stat().st_mode & 0o777, 0o700)
        self.assertEqual(list(self.store.iterdir()), [])            # room for the next one
        self.assertEqual(log.collect(self.store, self.kept), [])

    def test_the_newest_five_stay_also_past_nine(self):
        for n in range(12):
            (self.store / 'dmesg-ramoops-0').write_text(f'crash number {n + 1}')
            log.collect(self.store, self.kept)
        self.assertEqual(sorted((p.name for p in self.kept.iterdir()), key=lambda n: int(n[6:-4])),
                         [f'crash-{n}.txt' for n in range(8, 13)])
        self.assertIn('crash number 12', (self.kept / 'crash-12.txt').read_text())

    def test_nothing_makes_the_service_fail(self):
        """A failed service would send a good update back."""
        for problem in (subprocess.CalledProcessError(1, 'modprobe', stderr='No such device'), FileNotFoundError('modprobe'),
                        subprocess.TimeoutExpired('modprobe', 30)):
            said = io.StringIO()
            with self.subTest(problem), patch.object(log.subprocess, 'run', side_effect=problem), contextlib.redirect_stderr(said):
                log.main()
            self.assertIn('wc-crash-log', said.getvalue())

if __name__ == '__main__':
    unittest.main()
