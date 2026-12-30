#!/usr/bin/env python3
"""wc-trial-guard: a trial that hangs goes back by itself, and any other start is left alone."""
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock
import zlib

ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / 'packaging/unified'
sys.path.insert(0, str(BASE))
import layout  # noqa: E402

SCRIPT = BASE / 'runtime/wc-trial-guard'
loader = importlib.machinery.SourceFileLoader('wc_trial_guard', str(SCRIPT))
guard = importlib.util.module_from_spec(importlib.util.spec_from_loader('wc_trial_guard', loader))
loader.exec_module(guard)


def record(serial, **values):
    text = b''.join(f'{k}={v}'.encode() + b'\0' for k, v in values.items()).ljust(layout.ENV_BYTES - 5, b'\0')
    return struct.pack('<IB', zlib.crc32(text), serial) + text


class Detection(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        (self.root / 'proc').mkdir()
        self.disk = self.root / 'disk'

    def on_trial(self, slot, first, second=None):
        (self.root / 'proc/cmdline').write_text(f'quiet root=PARTUUID=77637632-05 wc.slot={slot} rw\n')
        with open(self.disk, 'wb') as stream:
            for offset, copy in zip(layout.ENV_OFFSETS, (first, second or first)):
                stream.seek(offset)
                stream.write(copy)
        return guard.on_trial(self.root, self.disk)

    def test_the_layout_is_the_images(self):
        self.assertEqual((guard.ENV_BYTES, guard.ENV_OFFSETS), (layout.ENV_BYTES, layout.ENV_OFFSETS))

    def test_only_the_counted_start_of_the_other_slot_is_a_trial(self):
        trial = dict(wc_committed='A', wc_trial='B', upgrade_available=1, bootcount=1)
        self.assertTrue(self.on_trial('B', record(1, **trial)))
        for slot, change in (('A', {}), ('B', dict(upgrade_available=0)), ('B', dict(bootcount=0)),
                             ('B', dict(wc_committed='B')), ('B', dict(wc_trial='A'))):
            self.assertFalse(self.on_trial(slot, record(1, **trial | change)), (slot, change))

    def test_the_newer_valid_copy_decides(self):
        old = dict(wc_committed='A', wc_trial='B', upgrade_available=0, bootcount=0)
        new = old | dict(upgrade_available=1, bootcount=1)
        self.assertTrue(self.on_trial('B', record(4, **old), record(5, **new)))
        self.assertTrue(self.on_trial('B', record(0, **new), record(255, **old)))
        self.assertFalse(self.on_trial('B', record(5, **old), record(4, **new)))
        self.assertTrue(self.on_trial('B', record(9, **old)[:-1] + b'x', record(4, **new)))
        with self.assertRaises(ValueError):
            self.on_trial('B', b'\xff' * layout.ENV_BYTES)

    def test_a_raspberry_pi_says_so_itself(self):
        flag = self.root / 'proc/device-tree/chosen/bootloader/tryboot'
        flag.parent.mkdir(parents=True)
        for value in (0, 1):
            flag.write_bytes(value.to_bytes(4, 'big'))
            self.assertEqual(guard.on_trial(self.root), bool(value))


class Deciding(unittest.TestCase):
    def reason(self, active, uptimes):
        times = iter(uptimes)
        pauses = []
        with mock.patch.object(guard, 'active', side_effect=lambda *units: any(u in active for u in units)):
            result = guard.wait_for_a_reason(limit=100, uptime=lambda: next(times), pause=lambda: pauses.append(1))
        return result, len(pauses)

    def test_a_hang_ends_at_the_limit(self):
        result, pauses = self.reason((), (10, 50, 101))
        self.assertIn('not finished', result)
        self.assertEqual(pauses, 2)

    def test_repair_mode_ends_at_once(self):
        self.assertIn('repair', self.reason(('emergency.target',), (1,))[0])

    def test_a_return_that_waits_for_a_capture_is_not_cut_short(self):
        for unit in guard.RETURNING:
            with self.assertRaises(StopIteration):
                self.reason((unit,), (101, 5000))

    def test_a_return_that_waits_for_what_never_ends_is(self):
        # An iperf3 server on autostart starts again on the trial and holds its lease for good.
        for unit in guard.RETURNING:
            result, pauses = self.reason((unit,), (101, 5000, guard.BUSY_LIMIT, guard.BUSY_LIMIT + 1))
            self.assertIn('not finished', result)
            self.assertEqual(pauses, 3)

    def test_the_limit_is_longer_than_the_slowest_good_trial(self):
        text = (ROOT / 'vendor/wlanpiplus/source-codes/kali-arm/bsp/services/all/wc-update-confirm.service').read_text()
        confirm = int(text.split('TimeoutStartSec=')[1].split()[0])
        self.assertGreaterEqual(guard.LIMIT, confirm + 600)

    def test_the_reason_reaches_the_version_it_returns_to_and_never_replaces_a_better_one(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'pending-tryboot.json'
            guard.record('x', path)                                 # no record: nothing to do, no error
            path.write_text('{"version": "2.1.63"}')
            guard.record('it hung', path)
            guard.record('later', path)
            self.assertEqual(json.loads(path.read_text()), {'version': '2.1.63', 'failed': 'it hung'})
            self.assertEqual(os.listdir(folder), [path.name])


class HardwareTimer(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / 'watchdog0'

    def test_it_is_fed_and_let_go_with_the_agreed_byte(self):
        self.path.touch()
        dog = guard.Watchdog(str(self.path))
        with mock.patch.object(dog.done, 'wait', side_effect=[False, False, True]):
            dog.run()
        dog.release()
        self.assertEqual(self.path.read_bytes(), b'\0\0V')
        self.assertIsNone(dog.fd)

    def test_a_driver_that_loads_later_is_found(self):
        dog = guard.Watchdog(str(self.path))
        with mock.patch.object(dog.done, 'wait', side_effect=lambda _s: self.path.exists() and self.path.stat().st_size > 0
                               or self.path.touch()):
            dog.run()
        self.assertEqual(self.path.read_bytes(), b'\0')
        dog.release()

    def test_nothing_is_written_after_the_agreed_byte(self):
        for _ in range(200):
            self.path.write_bytes(b'')
            dog = guard.Watchdog(str(self.path))
            with mock.patch.object(dog.done, 'wait', side_effect=lambda _s: dog.done.is_set()):
                worker = threading.Thread(target=dog.run)
                worker.start()
                while not self.path.stat().st_size:
                    pass
                dog.release()
                worker.join(10)
            self.assertTrue(self.path.read_bytes().endswith(b'V'))

    def test_no_timer_on_the_board_is_no_failure(self):
        dog = guard.Watchdog(str(self.path))
        with mock.patch.object(dog.done, 'wait', side_effect=[False, True]):
            dog.run()
        dog.release()


class Service(unittest.TestCase):
    @unittest.skipUnless(sys.platform == 'linux', 'about the Python of the sensor')
    def test_it_needs_nothing_from_the_image_but_python(self):
        """What it guards against may be exactly what a runtime module would need."""
        code = ('import runpy, sys; before = set(sys.modules); runpy.run_path(%r, run_name="x"); '
                'import sysconfig; own = sysconfig.get_paths()["stdlib"]; '
                'print([m for m in set(sys.modules) - before if not str(getattr(sys.modules[m], "__file__", None) or own)'
                '.startswith(own)])' % str(SCRIPT))
        self.assertEqual(subprocess.run([sys.executable, '-I', '-c', code], capture_output=True, text=True).stdout, '[]\n')

    def test_its_own_fault_is_not_a_failed_service(self):
        # A newly failed service sends a trial back: a fault in here must not do that to a good update.
        code = ('import pathlib, runpy\ndef broken(self): raise RuntimeError("x")\npathlib.Path.exists = broken\n'
                f'runpy.run_path({str(SCRIPT)!r}, run_name="__main__")')
        result = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True)
        self.assertEqual((result.returncode, result.stderr), (0, ''))
        self.assertIn('without watching', result.stdout)

    def test_an_ordinary_start_runs_it_once(self):
        # Without this a Cubie A7Z started it six times in 10 s, which systemd calls a failure.
        self.assertIn('\nRemainAfterExit=yes\n', (ROOT / 'packaging/unified/runtime/wc-trial-guard.service').read_text())

    def test_it_starts_before_anything_can_hang_and_is_installed(self):
        unit = (BASE / 'runtime/wc-trial-guard.service').read_text()
        for line in ('DefaultDependencies=no', 'IgnoreOnIsolate=yes', 'WantedBy=sysinit.target'):
            self.assertIn(line + '\n', unit)
        self.assertNotIn('After=', unit)
        self.assertNotIn('CPUScheduling', unit)     # refused by the image's kernel: status 214/SETSCHEDULER
        install = (BASE / 'install-runtime.py').read_text()
        self.assertIn("'wc-trial-guard'", install)


if __name__ == '__main__':
    unittest.main()
