#!/usr/bin/env python3
"""Clock policy tests use an injected clock: they cannot change the host clock."""
from contextlib import contextmanager
import importlib.util
import json
from pathlib import Path
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'packaging/unified/runtime'))
import wc_time as clock
from wc_time_system import tracking

UTC = 1792252800


class FakeSystem:
    boot_id = 'test-boot'

    def __init__(self):
        self.at, self.wall = 60., float(UTC)
        self.busy = False
        self.network_value = None
        self.steps, self.events, self.inputs, self.rejected = [], [], [], []
        self.chip = None

    def uptime(self):
        return self.at

    def utc(self):
        return self.wall

    def advance(self, seconds, drift=0):
        self.at += seconds
        self.wall += seconds + drift

    def network(self):
        return self.network_value

    def controller_time(self, utc, reset=False):
        self.inputs.append((utc, reset))

    def network_enabled(self, enabled):
        self.network_on = enabled

    def reject_network(self, identity):
        self.rejected.append(identity)

    @contextmanager
    def maintenance(self):
        if self.busy:
            raise ValueError('Busy: phone capture')
        yield

    def pause_consumers(self):
        self.paused = True

    def step(self, utc):
        self.steps.append(utc)
        self.wall = utc

    def event(self, value):
        self.events.append(value)

    def save_clock_chip(self, utc):
        self.chip = utc

    def configure(self, value):
        self.configuration = value


class Policy(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.system = FakeSystem()
        self.manager = clock.ClockManager(self.system, self.root)

    def sample(self, utc=UTC, principal='phone-a', source='phone', **extra):
        probe = self.manager.probe(principal, source)
        request = dict(nonce=probe['nonce'], boot_id=probe['boot_id'], utc_ns=int(utc * 1e9), rtt_ns=20_000_000, **extra)
        return self.manager.sample(request, principal, source)

    def test_the_clock_chip_gets_only_a_corrected_time(self):
        self.manager.checkpoint()
        self.assertIsNone(self.system.chip, 'an estimated time went into the chip')
        self.system.wall -= 1371  # A start from the saved time, minutes behind.
        self.system.busy = True
        self.sample()
        self.system.advance(clock.CHECKPOINT_SECONDS)
        self.manager.tick()
        self.assertIsNone(self.system.chip, 'a time still to be corrected went into the chip')
        self.system.busy = False
        self.manager.tick()
        self.assertAlmostEqual(self.system.chip, self.system.wall, delta=1)

    def test_the_clock_chip_is_set_in_utc_and_may_be_missing(self):
        from wc_time_system import RTC_SET_TIME, System
        calls = []
        with patch('fcntl.ioctl', lambda chip, request, value: calls.append((request, struct.unpack('9i', value)))):
            self.assertTrue(System.save_clock_chip(UTC + 0.6, device='/dev/null'))
        self.assertEqual(calls, [(RTC_SET_TIME, (1, 0, 16, 17, 9, 126, 0, 0, 0))])
        self.assertFalse(System.save_clock_chip(UTC, device=str(self.root / 'none')))

    def test_saved_date_after_real_reboot_never_establishes_certificate_readiness(self):
        self.assertTrue(self.sample()['certificate_ready'])
        self.system.boot_id = 'new-boot'
        self.system.at = 10
        self.system.wall += 86400 * 30
        rebooted = clock.ClockManager(self.system, self.root)
        self.assertIsNone(rebooted.anchor)
        self.assertEqual(rebooted.status()['quality'], 'estimated')
        self.assertFalse(rebooted.status()['certificate_ready'])

    def test_daemon_restart_in_same_boot_preserves_bounded_holdover(self):
        self.sample()
        self.system.advance(100)
        restarted = clock.ClockManager(self.system, self.root)
        self.assertTrue(restarted.status()['certificate_ready'])
        self.assertEqual(restarted.status()['age_seconds'], 100)

    def test_bad_date_can_be_corrected_in_both_directions(self):
        for offset in (-86400 * 80, 86400 * 80):
            self.system.wall = UTC + offset
            self.manager = clock.ClockManager(self.system, self.root)
            self.manager.anchor = None
            result = self.sample()
            self.assertTrue(result['certificate_ready'])
            self.assertEqual(self.system.wall, UTC)
            self.assertEqual(self.system.events[-1]['before_utc'], UTC + offset)

    def test_consumer_pause_delay_is_projected_and_resolved_failure_clears(self):
        self.system.wall -= 5
        self.system.pause_consumers = lambda: self.system.advance(2)
        result = self.sample()
        self.assertFalse(result['correction_pending'])
        self.assertEqual(self.system.wall, UTC + 2)
        self.manager.failure = 'Old transient step failure'
        self.assertIsNone(self.manager.tick()['failure'])

    def test_large_correction_during_capture_waits_and_projects_target_at_idle(self):
        self.system.wall -= 86400
        self.system.busy = True
        value = self.sample()
        self.assertFalse(value['certificate_ready'])
        self.assertTrue(value['correction_pending'])
        self.assertFalse(self.system.steps)
        self.system.advance(3600)
        self.manager.tick()
        self.assertFalse(self.system.steps)
        self.system.busy = False
        value = self.manager.tick()
        self.assertTrue(value['certificate_ready'])
        self.assertEqual(self.system.steps[-1], UTC + 3600)

    def test_old_unapplied_sample_cannot_unlock_certificates_after_long_capture(self):
        self.system.wall -= 86400
        self.system.busy = True
        self.sample()
        self.system.advance(86400 * 4)
        self.system.busy = False
        self.assertFalse(self.manager.tick()['certificate_ready'])

    def test_same_boot_holdover_ages_by_monotonic_time_including_suspend(self):
        self.sample()
        self.system.advance(3600)
        self.assertEqual(self.manager.tick()['quality'], 'holdover')
        self.assertTrue(self.manager.status()['certificate_ready'])
        self.system.advance(86400 * 4)
        self.assertFalse(self.manager.tick()['certificate_ready'])

    def test_pending_utc_target_does_not_follow_a_frequency_adjusted_boot_clock(self):
        raw = [self.system.at]
        self.system.stable_uptime = lambda: raw[0]
        self.sample()
        raw[0] += 1000
        self.system.advance(1000.5)  # chrony slews BOOTTIME and REALTIME together.
        self.assertAlmostEqual(self.manager.expected(), UTC + 1000)
        self.assertAlmostEqual(self.manager.error(), 6.61, places=2)

    def test_tokens_reject_replay_wrong_owner_wrong_source_and_reboot(self):
        for replacement in ({'principal': 'other'}, {'source': 'browser'}, {'boot_id': 'other-boot'}):
            probe = self.manager.probe('phone-a', 'phone')
            request = dict(nonce=probe['nonce'], boot_id=replacement.get('boot_id', probe['boot_id']), utc_ns=UTC * 10**9, rtt_ns=0)
            with self.assertRaisesRegex(ValueError, 'mismatched'):
                self.manager.sample(request, replacement.get('principal', 'phone-a'), replacement.get('source', 'phone'))
            with self.assertRaises(ValueError):
                self.manager.sample(request, 'phone-a', 'phone')

    def test_challenges_and_delay_bounds_fail_closed(self):
        probe = self.manager.probe('phone-a', 'phone')
        self.system.advance(11)
        with self.assertRaises(ValueError):
            self.manager.sample(dict(nonce=probe['nonce'], boot_id=probe['boot_id'], utc_ns=UTC * 10**9, rtt_ns=0), 'phone-a', 'phone')
        for extra in ({'rtt_ns': 2_000_000_001}, {'rtt_ns': -1}, {'utc_ns': True}, {'utc_ns': 0}, {'utc_ns': int(1e30)}):
            probe = self.manager.probe('phone-a', 'phone')
            request = dict(nonce=probe['nonce'], boot_id=probe['boot_id'], utc_ns=UTC * 10**9, rtt_ns=0)
            request.update(extra)
            with self.assertRaises(ValueError):
                self.manager.sample(request, 'phone-a', 'phone')
        self.assertIsNone(self.manager.anchor)

    def test_probe_reference_prevents_submission_delay_from_making_time_old(self):
        probe = self.manager.probe('phone-a', 'phone')
        self.system.advance(4)
        self.manager.sample(dict(nonce=probe['nonce'], boot_id=probe['boot_id'], utc_ns=UTC * 10**9, rtt_ns=0), 'phone-a', 'phone')
        self.assertAlmostEqual(self.manager.expected(), UTC + 4)

    def test_healthy_ntp_wins_and_conflicting_controller_is_reported(self):
        self.system.network_value = dict(utc=UTC, error=.01, drift_ppm=100, source='ntp', identity='192.0.2.1', sample_id='1')
        self.manager.tick()
        result = self.sample(UTC + 86400)
        self.assertEqual(result['source'], 'ntp')
        self.assertEqual(result['quality'], 'conflict')
        self.assertTrue(result['certificate_ready'])
        self.assertFalse(self.system.inputs)

    def test_explicit_owner_choice_can_replace_healthy_network_source(self):
        self.system.network_value = dict(utc=UTC, error=.01, drift_ppm=100, source='ntp', identity='192.0.2.1', sample_id='1')
        self.manager.tick()
        result = self.sample(UTC + 86400, force=True)
        self.assertEqual(result['source'], 'phone')
        self.assertFalse(self.system.network_on)
        self.assertTrue(result['certificate_ready'])

    def test_conflicting_new_network_source_is_not_accepted_over_fresh_phone(self):
        self.sample()
        self.system.network_value = dict(utc=UTC + 86400, error=.01, drift_ppm=100, source='ntp', identity='192.0.2.1', sample_id='1')
        value = self.manager.tick()
        self.assertEqual(value['source'], 'phone')
        self.assertTrue(value['certificate_ready'])
        self.assertEqual(self.system.rejected, ['192.0.2.1'])
        self.manager.select_network()
        value = self.manager.tick()
        self.assertEqual(value['source'], 'ntp')
        self.assertTrue(value['certificate_ready'])

    def test_external_step_revokes_readiness_and_is_not_saved_as_accepted_time(self):
        self.sample()
        self.system.advance(10)
        self.system.wall += 86400
        self.assertFalse(self.manager.tick()['certificate_ready'])
        self.manager.checkpoint()
        saved = json.loads((self.root / 'checkpoint.json').read_text())
        self.assertEqual(saved['utc'], UTC + 10)
        self.assertIsNone(saved['anchor'])

    def test_corrupt_checkpoint_uses_previous_and_atomic_writes_have_private_permissions(self):
        self.sample()
        self.system.advance(300)
        self.manager.tick()
        (self.root / 'checkpoint.json').write_text('{broken')
        restored = clock.ClockManager(self.system, self.root)
        self.assertIsNotNone(restored.saved)
        self.assertEqual((self.root / 'previous.json').stat().st_mode & 0o777, 0o600)

    def test_server_configuration_rejects_injection_and_malformed_sources(self):
        for host in ('a\nmakestep 1 -1', 'a;reboot', 'https://ntp.example', '-x', 'a b', 'bad..example'):
            with self.assertRaises(ValueError):
                self.manager.configure(dict(public_fallback=True, servers=[dict(host=host, nts=False)]))
        with self.assertRaises(ValueError):
            self.manager.configure(dict(public_fallback='yes', servers=[]))
        self.manager.configure(dict(public_fallback=False, servers=[dict(host='2001:db8::1', nts=True)]))
        self.assertFalse(self.manager.settings['public_fallback'])

    def test_runtime_readiness_requires_current_boot_and_live_daemon(self):
        self.sample()
        clock.atomic(self.root / 'status.json', self.manager.status(), mode=0o644)
        read = lambda: clock.snapshot(self.root, self.system.uptime, lambda: self.system.boot_id)
        self.assertTrue(read()['certificate_ready'])
        self.system.advance(11)
        self.assertFalse(read()['certificate_ready'])
        self.system.at -= 11
        self.system.boot_id = 'another-boot'
        self.assertFalse(read()['certificate_ready'])

    def test_failed_service_resume_does_not_withdraw_valid_clock_readiness(self):
        self.sample()
        self.system.reconcile_consumers = lambda ready: (_ for _ in ()).throw(ValueError('Radiator could not start'))
        value = clock.notify_consumers(self.system, self.manager.status())
        self.assertTrue(value['certificate_ready'])
        self.assertIn('Radiator', value['consumer_failure'])


class ChronyParser(unittest.TestCase):
    # One `chronyc -n -c -m tracking sources authdata` report. The layout is
    # pinned by the real chrony 4.6.1 captures in fixtures/chrony-4.6.1.
    TRACKING = 'C0000201,192.0.2.1,3,1792368000.000000000,100.500000000,0,0,0,0,0.4,0.020,0.030,64.0,Normal'
    SOURCE = '^,*,192.0.2.1,2,6,377,12,0.001,0.001,0.010'
    FIXTURES = Path(__file__).resolve().parent / 'fixtures/chrony-4.6.1'

    def test_manual_time_projects_slow_command_latency_before_rounding(self):
        from wc_time_system import System
        system = System.__new__(System)
        at = [100.0]
        calls = []
        system.stable_uptime = lambda: at[0]
        def command(*args):
            calls.append(args)
            at[0] += 1.2
        system.chronyc = command
        system.controller_time(UTC + .2)
        from datetime import datetime, timezone
        expected = datetime.fromtimestamp(UTC + 3, timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')
        self.assertEqual(calls[-1], ('settime', expected))

    def test_network_sample_contains_source_error_and_unapplied_offset_separately(self):
        result = tracking(self.TRACKING + '\n' + self.SOURCE, UTC)  # 100.5 s slow of NTP time
        self.assertEqual(result['utc'], UTC + 100.5)
        self.assertAlmostEqual(result['error'], .04)
        self.assertEqual(result['drift_ppm'], 100)
        self.assertEqual(result['source'], 'ntp')

    def test_unreachable_or_unsynchronized_or_controller_only_is_not_network_time(self):
        for source in ('^,?,192.0.2.1,2,6,0,4294967295,0,0,0', '^,*,192.0.2.1,2,6,377,3600,0,0,0', '#,*,CTRL,0,0,377,1,0,0,0'):
            self.assertIsNone(tracking(self.TRACKING + '\n' + source, UTC))
        self.assertIsNone(tracking(self.TRACKING.replace('Normal', 'Not synchronised') + '\n' + self.SOURCE, UTC))
        manual = self.TRACKING.replace('C0000201,192.0.2.1', '7F7F0101,127.127.1.1')
        self.assertIsNone(tracking(manual + '\n' + self.SOURCE, UTC))

    def test_restore_reowns_the_chrony_state_files_after_an_account_move(self):
        import wc_time_system
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root/'chrony/nts').mkdir(parents=True)
            (root/'chrony/drift').write_text('1.0 0.1\n')
            (root/'chrony/nts/ntskeys').write_text('x')
            chowned = []
            system = wc_time_system.System.__new__(wc_time_system.System)
            system.root, system.runtime = root, root/'run'; system.runtime.mkdir()
            system.configure = lambda *a, **k: None
            with patch('shutil.chown', side_effect=lambda path, user, group: chowned.append(Path(path).name)), \
                 patch.object(wc_time_system.time, 'clock_settime'), patch.object(clock.ClockManager, '__init__', lambda self, *a: setattr(self, 'saved', None) or setattr(self, 'settings', {})):
                system.restore()
            self.assertTrue({'chrony', 'nts', 'drift', 'ntskeys'} <= set(chowned))

    def test_chrony_can_read_its_sources_under_the_service_umask(self):
        # wc-time.service runs with UMask=0077; chronyd reads sources.d as _chrony.
        import os, types, wc_time_system
        with tempfile.TemporaryDirectory() as tmp:
            system = wc_time_system.System.__new__(wc_time_system.System)
            system.runtime, system.last_links, system.suppressed = Path(tmp) / 'run', None, False
            system.runtime.mkdir()
            previous = os.umask(0o077)
            try:
                with patch.object(wc_time_system, 'command', return_value=types.SimpleNamespace(stdout='', returncode=0)):
                    system.chronyc = lambda *a: ''
                    system.network_enabled = lambda enabled: None
                    system.configure({'public_fallback': True, 'servers': []}, reload=False)
                    system.refresh_links()
            finally:
                os.umask(previous)
            directory = system.runtime / 'sources.d'
            self.assertEqual(directory.stat().st_mode & 0o777, 0o755)
            self.assertEqual((directory / 'configured.sources').stat().st_mode & 0o777, 0o644)

    def test_real_chrony_reports(self):
        UTC_NOW = 1792510160.0
        synced = tracking((self.FIXTURES / 'synced.csv').read_text(), UTC_NOW)
        self.assertEqual(synced['identity'], '216.239.35.0')
        self.assertEqual(synced['source'], 'ntp')
        self.assertAlmostEqual(synced['utc'], UTC_NOW - 0.000701123)  # 0.000701 s fast of NTP time
        self.assertAlmostEqual(synced['error'], 0.000207170 + 0.009230558 / 2)
        for name in ('unsynced', 'stale', 'manual'):
            self.assertIsNone(tracking((self.FIXTURES / (name + '.csv')).read_text(), UTC_NOW), name)

    def test_nts_comes_from_the_selected_source_authdata(self):
        report = (self.FIXTURES / 'synced.csv').read_text().replace('216.239.35.0,-,0,0,0,', '216.239.35.0,NTS,1,30,256,')
        self.assertEqual(tracking(report, 1792510160.0)['source'], 'nts')

    def test_an_unexpected_layout_fails_closed(self):
        for report in ('', self.TRACKING[:-7], self.TRACKING + '\n^,*,192.0.2.1,2,6,377,12'):
            self.assertIsNone(tracking(report, UTC))


if __name__ == '__main__':
    unittest.main()
