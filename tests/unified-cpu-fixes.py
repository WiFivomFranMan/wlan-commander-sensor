#!/usr/bin/env python3
"""The parts that run all the time must not start programs or read files again for nothing.

On a slow board (Cortex-A53) that once cost about 1 s of CPU in every 15 s for the health sampler,
nearly all of it start-up and imports, and a quarter of a core for the display helper.
"""
import os as _os, tempfile as _tempfile
_os.environ.setdefault('WC_RUNTIME_ROOT', _tempfile.mkdtemp(prefix='wc-run-'))
import ast
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / 'packaging/unified/runtime'
sys.path.insert(0, str(RUNTIME))
import wc_display_setup
import wc_kiosk
import wc_orb
import wc_slate7pro


class SamplerImports(unittest.TestCase):
    def test_the_sampler_does_not_import_asyncio(self):
        # snapshot() reads the clock's status file; importing the clock
        # daemon's event loop for that was about 200 ms per sample.
        code = ('import sys; sys.path.insert(0, %r)\n'
                'import wc_console, wc_time, wc_storage\n'
                'wc_time.snapshot(runtime=%r)\n'
                'print("asyncio" in sys.modules)') % (str(RUNTIME), tempfile.gettempdir())
        out = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True, check=True,
                             env={**os.environ, 'PYTHONDONTWRITEBYTECODE': '1'}).stdout.strip()
        self.assertEqual(out, 'False')

    def test_one_interpreter_per_sample(self):
        starts = [l for l in (RUNTIME / 'wc-console-sample.service').read_text().splitlines() if l.startswith('ExecStart=')]
        self.assertEqual(starts, ['ExecStart=/usr/bin/python3 /usr/local/lib/wc-unified/wc_console.py sample'])
        # ...and that process still reconciles Orb, after the sample.
        tree = ast.parse((RUNTIME / 'wc_console.py').read_text())
        main = next(n for n in tree.body if isinstance(n, ast.If) and 'sample' in ast.unparse(n))
        branch = next(n for n in ast.walk(main) if isinstance(n, ast.If) and "['sample']" in ast.unparse(n.test))
        calls = [ast.unparse(s) for s in branch.body]
        self.assertEqual(calls, ['sample()', 'wc_orb.reconcile()'])


class TimeStatus(unittest.TestCase):
    def test_status_is_written_on_change_and_heartbeat_not_every_tick(self):
        import wc_time
        with tempfile.TemporaryDirectory() as tmp:
            clock = [100.0]
            status = wc_time.StatusWriter(Path(tmp) / 'status.json', clock=lambda: clock[0])
            writes, last = [], None
            for second in range(60):  # one minute of 1 s ticks, two writes per tick as serve() makes them
                value = dict(schema=1, boottime_ns=int(clock[0] * 1e9), utc=1e9 + clock[0], age_seconds=second,
                             estimated_error_seconds=0.001 * second, certificate_ready=second >= 30, reason=None)
                for _ in range(2):
                    if status.write(value):
                        writes.append(clock[0])
                        written = json.loads((Path(tmp) / 'status.json').read_text())
                        self.assertEqual(written['certificate_ready'], value['certificate_ready'])
                clock[0] += 1
            self.assertIn(130.0, writes, 'a state change is written at once')
            self.assertLessEqual(len(writes), 14)
            self.assertLessEqual(max(b - a for a, b in zip(writes, writes[1:])), wc_time.STATUS_HEARTBEAT_SECONDS)

    def test_serve_writes_status_only_through_the_writer(self):
        import ast
        tree = ast.parse((RUNTIME / 'wc_time.py').read_text())
        serve = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == 'serve')
        direct = [ast.unparse(n) for n in ast.walk(serve) if isinstance(n, ast.Call) and ast.unparse(n.func) == 'atomic']
        self.assertEqual(direct, [])


class ChronyCadence(unittest.TestCase):
    """wc-time asks chronyc every 2 s only while something wants the clock."""
    REPORT = (ROOT / 'tests/fixtures/chrony-4.6.1/synced.csv').read_text()

    def run_minute(self, demand_every=None, start=1000.0):
        import types
        import wc_time_system
        calls = []
        clock = [start]
        def command(*args, check=True):
            calls.append(args)
            return types.SimpleNamespace(stdout=self.REPORT if '-m' in args else '', returncode=0)
        with tempfile.TemporaryDirectory() as tmp, patch.object(wc_time_system, 'command', side_effect=command), \
             patch.object(wc_time_system.wc_time, 'boot_id', return_value='b'), \
             patch.object(wc_time_system.System, 'uptime', staticmethod(lambda: clock[0])), \
             patch.object(wc_time_system.System, 'utc', staticmethod(lambda: 1792510160.0)):
            system = wc_time_system.System(root=Path(tmp) / 'root', runtime=Path(tmp) / 'run')
            system.network(); calls.clear()  # the boot-time first read
            for second in range(60):
                if demand_every and second % demand_every == 0:
                    system.demand()
                system.network()
                clock[0] += 1
            return system, list(calls)  # every chronyc process, batched or not

    def test_idle_asks_chronyc_once_a_minute_in_one_process(self):
        _, reports = self.run_minute()
        self.assertLessEqual(len(reports), 1)  # three reports every 2 s would be 90
        self.assertTrue(all(c[1:] == ('-n', '-c', '-m', 'tracking', 'sources', 'authdata') for c in reports))

    def test_a_polling_phone_keeps_the_two_second_cadence(self):
        _, reports = self.run_minute(demand_every=5)
        self.assertGreaterEqual(len(reports), 29)
        self.assertLessEqual(len(reports), 31)  # one process per refresh, not three

    def test_the_first_request_after_a_quiet_spell_refreshes_at_once(self):
        import types
        import wc_time_system
        system, _ = self.run_minute()
        refreshed = []
        with patch.object(wc_time_system, 'command', side_effect=lambda *a, **k: refreshed.append(a) or types.SimpleNamespace(stdout=self.REPORT, returncode=0)), \
             patch.object(wc_time_system.System, 'uptime', staticmethod(lambda: system.last_network_at + 5)), \
             patch.object(wc_time_system.System, 'utc', staticmethod(lambda: 1792510160.0)):
            self.assertTrue(system.demand())
            system.network()
        self.assertEqual(len([c for c in refreshed if '-m' in c]), 1)

    def test_a_request_after_idle_ticks_before_answering(self):
        import wc_time
        manager = wc_time.ClockManager.__new__(wc_time.ClockManager)
        ticks = []
        manager.backend = types.SimpleNamespace(demand=lambda: True)
        manager.tick = lambda: ticks.append(1)
        manager.status = lambda: {'ok': True}
        self.assertEqual(manager.dispatch({'op': 'demand'}), {'ok': True})
        self.assertEqual(manager.dispatch({'op': 'status'}), {'ok': True})
        self.assertEqual(len(ticks), 2)


class OrbReconcile(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.units = {'orb.service': {'ActiveState': 'inactive', 'UnitFileState': 'disabled'},
                      'orb-update.timer': {'ActiveState': 'inactive', 'UnitFileState': 'disabled'}}
        self.calls = []
        def command(*args, **kwargs):
            self.calls.append(args)
            if args[1] == 'show':
                units = args[args.index('--') + 1:]
                text = '\n\n'.join('Id=%s\n' % u + ''.join('%s=%s\n' % kv for kv in self.units[u].items()) for u in units)
                return subprocess.CompletedProcess(args, 0, stdout=text, stderr='')
            return subprocess.CompletedProcess(args, 0, stdout='', stderr='')
        self.patches = [patch.object(wc_orb, 'DATA', Path(self.tmp.name)), patch.object(wc_orb, 'command', side_effect=command)]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def actions(self):
        return [c for c in self.calls if c[1] != 'show']

    def test_nothing_is_run_when_the_units_already_match(self):
        # Orb disabled and stopped, its timer disabled and stopped: the state
        # where a run has nothing to stop or disable.
        for _ in range(4):
            with wc_orb.locked():
                wc_orb.reconcile_locked({'enabled': False, 'updates': False, 'holds': {}})
        self.assertEqual(self.actions(), [])
        self.assertEqual(len(self.calls), 4)

    def test_a_difference_is_still_corrected(self):
        self.units['orb.service']['ActiveState'] = 'active'
        self.units['orb-update.timer']['UnitFileState'] = 'enabled'
        with wc_orb.locked():
            wc_orb.reconcile_locked({'enabled': False, 'updates': False, 'holds': {}})
        self.assertEqual(self.actions(), [('systemctl', 'stop', 'orb.service'),
                                          ('systemctl', '--no-reload', 'disable', 'orb-update.timer')])

    def test_an_unreadable_state_acts_as_before(self):
        self.units = {}
        def failing(*args, **kwargs):
            self.calls.append(args)
            return subprocess.CompletedProcess(args, 1 if args[1] == 'show' else 0, stdout='', stderr='')
        with patch.object(wc_orb, 'command', side_effect=failing), wc_orb.locked():
            wc_orb.reconcile_locked({'enabled': True, 'updates': False, 'holds': {}})
        self.assertEqual(self.actions(), [('systemctl', 'start', 'orb.service'),
                                          ('systemctl', '--no-reload', 'disable', 'orb-update.timer'),
                                          ('systemctl', 'stop', 'orb-update.timer')])


class TimeConsumers(unittest.TestCase):
    """wc-time reconciles its consumers every 5 s: one state query per tick."""
    def setUp(self):
        import wc_time_consumers
        self.consumers = wc_time_consumers
        self.state = {'freeradius.service': 'active', 'wc-certificates.service': 'active'}
        self.calls = []
        def run(args, **kwargs):
            self.calls.append(tuple(args))
            if args[1] == 'show':
                units = args[args.index('--') + 1:]
                text = '\n\n'.join('Id=%s\nActiveState=%s\n' % (u, self.state.get(u, 'inactive')) for u in units)
                return subprocess.CompletedProcess(args, 0, stdout=text, stderr='')
            if args[1] == 'is-active':
                return subprocess.CompletedProcess(args, 0 if self.state.get(args[-1]) == 'active' else 3, stdout='', stderr='')
            if args[1] in ('start', 'stop'):
                self.state[args[-1]] = 'active' if args[1] == 'start' else 'inactive'
            return subprocess.CompletedProcess(args, 0, stdout='', stderr='')
        self.patches = [patch.object(wc_time_consumers, 'units', return_value=set()),
                        patch.object(wc_time_consumers, 'radius_units', return_value={'freeradius.service'}),
                        patch.object(wc_time_consumers.subprocess, 'run', side_effect=run)]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()

    def queries(self):
        return [c for c in self.calls if c[1] in ('show', 'is-active')]

    def test_not_ready_pauses_with_one_state_query(self):
        self.consumers.reconcile(False)
        self.assertEqual(len(self.queries()), 1)
        self.assertEqual([c for c in self.calls if c[1] == 'stop'],
                         [('systemctl', 'stop', 'freeradius.service'), ('systemctl', 'stop', 'wc-certificates.service')])
        self.calls.clear()
        self.consumers.reconcile(False)  # already paused: one query, no action
        self.assertEqual(len(self.calls), 1)

    def test_ready_starts_the_consumer_with_one_state_query(self):
        self.state = {}
        self.consumers.reconcile(True)
        self.assertEqual(len(self.queries()), 1)
        self.assertIn(('systemctl', 'start', 'freeradius.service'), self.calls)

    def test_an_unreadable_state_falls_back_to_per_unit_checks(self):
        real = self.consumers.subprocess.run.side_effect
        def failing(args, **kwargs):
            if args[1] == 'show':
                self.calls.append(tuple(args))
                return subprocess.CompletedProcess(args, 1, stdout='', stderr='')
            return real(args, **kwargs)
        self.consumers.subprocess.run.side_effect = failing
        self.consumers.reconcile(False)
        self.assertEqual(self.state, {'freeradius.service': 'inactive', 'wc-certificates.service': 'inactive'})


class DisplayCertificate(unittest.TestCase):
    def test_an_unchanged_certificate_is_parsed_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            cert = Path(tmp) / 'cert.pem'
            cert.write_text('first')
            parsed = []
            def info():
                parsed.append(cert.read_text())
                return (cert.read_bytes(), 'host.local', cert.read_text())
            with patch.object(wc_display_setup, 'CERT', cert), patch.object(wc_display_setup, 'cert_info', side_effect=info):
                certificate = wc_display_setup.Certificate()
                for _ in range(30):  # thirty 1 s ticks
                    self.assertEqual(certificate.read()[2], 'first')
                self.assertEqual(parsed, ['first'])
                replacement = Path(tmp) / 'new.pem'
                replacement.write_text('second')
                os.replace(replacement, cert)  # renewal installs a new file
                self.assertEqual(certificate.read()[2], 'second')
                self.assertEqual(parsed, ['first', 'second'])

    def test_the_loop_checks_both_units_in_one_call(self):
        source = (RUNTIME / 'wc_display_setup.py').read_text()
        self.assertIn("['/usr/bin/systemctl','is-active','--quiet','wc-kiosk.service','wc-panel-xorg.service']", source)
        self.assertNotIn('for unit in (\'wc-kiosk.service\',\'wc-panel-xorg.service\')', source)

    def test_units_are_checked_every_ten_seconds_not_every_tick(self):
        clock = [0.0]
        with patch.object(wc_display_setup.subprocess, 'call', return_value=0) as call:
            units = wc_display_setup.Every(wc_display_setup.units_active, wc_display_setup.BASIC_SECONDS, clock=lambda: clock[0])
            for _ in range(30):  # thirty 1 s ticks
                self.assertTrue(units.get())
                clock[0] += 1
        self.assertEqual(call.call_count, 3)
        self.assertEqual(wc_display_setup.BASIC_SECONDS, 10)
        loop = (RUNTIME / 'wc_display_setup.py').read_text().split('certificate=Certificate()', 1)[1].split('\nif __name__', 1)[0]
        self.assertIn('active=units.get()', loop)
        self.assertNotIn('subprocess.call(', loop)


class SlateRunWrites(unittest.TestCase):
    """Three /run rewrites per 0.5 s kiosk tick were most of its worker's CPU, and a 1 s
    backlight rewrite kept udev and PID 1 busy."""
    def kiosk(self, directory, idle, clock):
        host = wc_kiosk.Host.__new__(wc_kiosk.Host)
        host.info = {}; host.origin = 'https://WC-sensor.local'; host.panel = {'profile': wc_kiosk.SLATE}
        host.browser = types.SimpleNamespace(process=types.SimpleNamespace(poll=lambda: None))
        host.idle = types.SimpleNamespace(seconds=lambda: idle[0])
        host.locked = True; host.minimum_idle = 0; host.ready = True; host.editing = False; host.last_status = 0
        host.GLib = types.SimpleNamespace(idle_add=lambda *a: None); host.label = types.SimpleNamespace(set_text=None)
        page = dict(state='complete', protocol='https:', helpers=True, root=True, ready=True, edit=False)
        def evaluate(expression):
            return page if 'activeElement' in expression else dict(available=True, pending=False, failures=0,
                age_ms=clock[0] * 1000 % 5000, overdue=False, reason=None, status=200)
        host.evaluate = evaluate
        (directory / 'browser.json').write_text('{}')
        (directory / 'basic.json').write_text(json.dumps(dict(hostname='h', addresses=[], uptime_seconds=60)))
        return host

    def test_a_locked_idle_console_writes_activity_every_two_seconds_and_state_on_change(self):
        clock = [1000.0]; idle = [8186.0]
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp); host = self.kiosk(directory, idle, clock)
            writes = []
            with patch.object(wc_kiosk, 'DISPLAY', directory), patch.object(wc_kiosk, 'RUN', directory), \
                    patch.object(wc_kiosk.time, 'monotonic', side_effect=lambda: clock[0]), \
                    patch.object(wc_kiosk, 'atomic', side_effect=lambda path, text: writes.append((path.name, clock[0]))):
                for _ in range(60):  # thirty seconds of 0.5 s ticks
                    host.update(); clock[0] += 0.5; idle[0] += 0.5
                names = [name for name, _ in writes]
                self.assertEqual(names.count('page-state.json'), 1)
                self.assertEqual(names.count('health-state.json'), 1)
                self.assertEqual(names.count('activity.json'), 15)
                stamps = [at for name, at in writes if name == 'activity.json']
                self.assertTrue(all(b - a <= wc_slate7pro.ACTIVITY_FRESH_SECONDS - 2 for a, b in zip(stamps, stamps[1:])))
                before = len(writes); idle[0] = 0.4  # a touch wakes the blanked panel
                host.update()
                self.assertEqual([name for name, _ in writes[before:]], ['activity.json'])

    def test_unchanged_backlight_is_not_rewritten(self):
        with tempfile.TemporaryDirectory() as tmp:
            node = Path(tmp) / 'backlight'; node.mkdir(); (node / 'max_brightness').write_text('120\n')
            (node / 'brightness').write_text('95\n')
            written = []
            original = Path.write_text
            def spy(path, text, *a, **k):
                written.append(text); return original(path, text, *a, **k)
            with patch.object(Path, 'write_text', spy):
                for _ in range(30):  # thirty 1 s display ticks at the same level
                    wc_slate7pro.backlight(95, sysfs=Path(tmp))
                wc_slate7pro.backlight(95, True, Path(tmp))
                for _ in range(30):
                    wc_slate7pro.backlight(95, True, Path(tmp))
            self.assertEqual(written, ['0'])
            self.assertEqual((node / 'brightness').read_text(), '0')

    def test_display_files_are_published_on_change_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            calls = []
            with patch.object(wc_display_setup, 'RUN', Path(tmp)), patch.dict(wc_display_setup.PUBLISHED, clear=True), \
                    patch.object(wc_display_setup.grp, 'getgrnam', return_value=types.SimpleNamespace(gr_gid=os.getgid())), \
                    patch.object(wc_display_setup, 'atomic', side_effect=lambda path, text, *a, **k: (calls.append(text), Path(path).write_text(text))):
                for _ in range(30):
                    wc_display_setup.publish('state.json', '{"ready": true}')
                wc_display_setup.publish('state.json', '{"ready": false}')
                (Path(tmp) / 'state.json').unlink()  # recreated if something removes it
                wc_display_setup.publish('state.json', '{"ready": false}')
            self.assertEqual(calls, ['{"ready": true}', '{"ready": false}', '{"ready": false}'])


if __name__ == '__main__':
    unittest.main()
