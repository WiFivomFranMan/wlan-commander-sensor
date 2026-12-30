#!/usr/bin/env python3
"""Grafana + Prometheus as an optional add-on: image gate, pin, lifecycle, upgrade path."""
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'packaging/unified'))
sys.path.insert(0, str(ROOT/'packaging/unified/runtime'))
os.environ.setdefault('WC_RUNTIME_ROOT', tempfile.mkdtemp(prefix='wc-run-'))
import monitoring_addon
import wc_console
import wc_monitoring
import wc_runtime

BUNDLE = b'pretend squashfs bundle ' * 1000


def status(*names):
    return '\n\n'.join(f'Package: {n}\nStatus: install ok installed\nVersion: 1\nArchitecture: arm64' for n in names) + '\n'


class Sensor:
    """A temporary DATA and console configuration with systemctl recorded."""

    def __init__(self, payload=BUNDLE):
        self.temp = tempfile.TemporaryDirectory()
        base = Path(self.temp.name)
        self.data, self.calls, self.running = base/'data', [], set()
        self.data.mkdir()
        self.pin = base/'pin.json'
        self.pin.write_text(json.dumps(dict(version='1.0.0', filename='addon.squashfs', url='https://example.invalid/a',
                                            sha256=hashlib.sha256(payload).hexdigest(), bytes=len(payload), unpacked_bytes=9)))
        monitoring = self.data/'monitoring'
        self.patches = [patch.object(wc_monitoring, 'PIN', self.pin), patch.object(wc_monitoring, 'DATA', self.data),
                        patch.object(wc_monitoring, 'MONITORING', monitoring), patch.object(wc_monitoring, 'BASE', monitoring/'addon'),
                        patch.object(wc_monitoring, 'BUNDLE', monitoring/'addon/monitoring.squashfs'),
                        patch.object(wc_monitoring, 'RECORD', monitoring/'addon/installed.json'),
                        patch.object(wc_monitoring, 'MOUNT', base/'opt-wc-monitoring'),
                        patch.object(wc_monitoring, 'RESERVE', 0),
                        patch.object(wc_monitoring.os.path, 'ismount', side_effect=lambda p: Path(p) == self.data),
                        patch.object(wc_monitoring, 'command', side_effect=self.command),
                        patch.object(wc_console, 'command', side_effect=self.command),
                        patch.object(wc_console, 'CONFIG', base/'console'),
                        patch.object(wc_console, 'GRAFANA_INI', monitoring/'grafana/grafana.ini'),
                        patch.object(wc_console, 'monitoring_directories', side_effect=lambda: [(monitoring/n).mkdir(parents=True, exist_ok=True) for n in ('grafana', 'prometheus')]),
                        patch.object(wc_console.os, 'chown'), patch('grp.getgrnam', return_value=type('G', (), {'gr_gid': os.getgid()})()),
                        patch('wc_identity.read_state', return_value={'mode': 'configured'})]

    def command(self, *args, check=True):
        self.calls.append(args)
        if args[:2] == ('systemctl', 'start'):
            self.running.update(args[2:])
        if args[:2] == ('systemctl', 'stop'):
            self.running.difference_update(args[2:])
        code = 0 if args[:3] != ('systemctl', 'is-active', '--quiet') or args[3] in self.running else 3
        return type('R', (), {'returncode': code, 'stdout': '', 'stderr': ''})()

    def __enter__(self):
        for item in self.patches:
            item.start()
        return self

    def __exit__(self, *exc):
        for item in reversed(self.patches):
            item.stop()
        self.temp.cleanup()

    def install(self, payload=BUNDLE):
        receiver = wc_monitoring.Receiver()
        for start in range(0, len(payload), 4096):
            receiver.feed(payload[start:start + 4096])
        return receiver.finish()


class ImageGate(unittest.TestCase):
    def test_firmware_pins_a_real_bundle_and_ships_inert_units(self):
        pin = json.loads((ROOT/'packaging/unified/monitoring-addon.json').read_text())
        self.assertEqual(len(pin['sha256']), 64); self.assertGreater(pin['bytes'], 0)
        self.assertTrue(pin['url'].startswith('https://') and pin['url'].endswith(pin['filename']))
        runtime = ROOT/'packaging/unified/runtime'
        for unit in ('wc-grafana.service', 'wc-prometheus.service', 'opt-wc-monitoring.mount'):
            text = (runtime/unit).read_text()
            self.assertNotIn('[Install]', text, unit)  # started only by the console
        self.assertIn('ProtectSystem=strict', (runtime/'wc-grafana.service').read_text())


class Lifecycle(unittest.TestCase):
    def test_a_file_that_does_not_match_the_pin_is_refused_and_removed(self):
        with Sensor() as sensor:
            with self.assertRaisesRegex(ValueError, 'not the monitoring add-on'):
                sensor.install(BUNDLE[:-1] + b'!')
            self.assertFalse(wc_monitoring.installed())
            self.assertEqual(list(wc_monitoring.BASE.glob('*squashfs*')) + list(wc_monitoring.BASE.glob('.incoming')), [])
            receiver = wc_monitoring.Receiver()
            with self.assertRaisesRegex(ValueError, 'larger'):
                receiver.feed(BUNDLE + b'x')

    def test_space_is_checked_before_anything_is_written(self):
        with Sensor() as sensor, patch.object(wc_monitoring.shutil, 'disk_usage', return_value=type('U', (), {'free': len(BUNDLE) - 1})()):
            with self.assertRaisesRegex(ValueError, 'Not enough space'):
                wc_monitoring.Receiver()
            self.assertFalse((wc_monitoring.BASE/'.incoming').exists())

    def test_install_enable_disable_remove_and_reinstall(self):
        with Sensor() as sensor:
            self.assertFalse(wc_console.dashboards()['installed'])
            with self.assertRaisesRegex(ValueError, 'Install the monitoring add-on first'):
                wc_console.monitoring(True, 'https://sensor.example')
            self.assertEqual(sensor.install(), {'installed': True, 'version': '1.0.0'})
            self.assertTrue(wc_console.dashboards()['installed'])
            wc_console.monitoring(True, 'https://sensor.example')
            self.assertEqual(sensor.running, {'wc-prometheus.service', 'wc-grafana.service'})
            self.assertIn('/opt/wc-monitoring/commander/provisioning', wc_console.GRAFANA_INI.read_text())
            self.assertTrue(wc_console.dashboards()['active'])
            wc_console.monitoring(False, 'https://sensor.example')
            self.assertEqual(sensor.running, set())
            self.assertIn(('systemctl', 'stop', wc_monitoring.MOUNT_UNIT), sensor.calls)
            (wc_monitoring.MONITORING/'grafana/grafana.db').write_text('dashboards')
            wc_console.monitoring(True, 'https://sensor.example')
            self.assertEqual(wc_console.remove_dashboards(False), {'installed': False, 'data_deleted': False})
            self.assertEqual(sensor.running, set())
            self.assertFalse(wc_monitoring.BUNDLE.exists())
            self.assertTrue((wc_monitoring.MONITORING/'grafana/grafana.db').exists())  # data kept
            self.assertFalse(wc_console.dashboards()['enabled'])
            sensor.install()
            wc_console.monitoring(True, 'https://sensor.example')
            self.assertTrue(wc_console.dashboards()['active'])
            wc_console.remove_dashboards(True)
            self.assertFalse((wc_monitoring.MONITORING/'grafana').exists())

    def test_enable_refuses_a_bundle_damaged_after_install(self):
        with Sensor() as sensor:
            sensor.install()
            data = bytearray(wc_monitoring.BUNDLE.read_bytes()); data[0] ^= 1
            wc_monitoring.BUNDLE.write_bytes(bytes(data))
            with self.assertRaisesRegex(ValueError, 'damaged'):
                wc_console.monitoring(True, 'https://sensor.example')
            self.assertEqual(sensor.running, set())

    def test_installation_state_lives_only_on_data(self):
        # A slot switch or OTA replaces the root; nothing here reads it.
        with Sensor() as sensor:
            sensor.install()
            pin = wc_monitoring.PIN.read_bytes()
            with patch.object(wc_monitoring, 'PIN', wc_monitoring.PIN.with_name('other-slot-pin.json')):
                wc_monitoring.PIN.write_bytes(pin)
                self.assertTrue(wc_monitoring.installed())


class PhoneRelay(unittest.TestCase):
    """The contract the phone apps drive over SSH (sudo -n wc-monitoring ...)."""

    def setUp(self):
        self.sensor = Sensor(); self.sensor.__enter__(); self.addCleanup(self.sensor.__exit__, None, None, None)
        self.relay = self.sensor.data/'home/wlanpi'
        self.relay.mkdir(parents=True)
        for item in (patch.object(wc_monitoring, 'RELAY', self.relay),):
            item.start(); self.addCleanup(item.stop)
        self.path = self.relay/'addon.squashfs'

    def test_only_the_pinned_name_in_the_relay_folder_as_a_regular_file_is_accepted(self):
        self.path.write_bytes(BUNDLE)
        (self.relay/'other.squashfs').write_bytes(BUNDLE)
        os.symlink(self.path, self.relay/'link.squashfs')
        outside = self.sensor.data/'addon.squashfs'; outside.write_bytes(BUNDLE)
        for candidate, reason in ((self.relay/'other.squashfs', 'Copy the add-on to'),
                                  (outside, 'Copy the add-on to'),
                                  (Path(str(self.relay) + '/../wlanpi/addon.squashfs'), 'Copy the add-on to')):
            with self.assertRaisesRegex(ValueError, reason):
                wc_monitoring.install_file(candidate)
        self.path.unlink(); os.symlink(outside, self.path)
        with self.assertRaisesRegex(ValueError, 'regular file'):
            wc_monitoring.install_file(self.path)
        self.assertEqual(self.sensor.calls, [])                      # no job started for any refusal

    def test_install_file_starts_a_job_and_reports_progress_immediately(self):
        self.path.write_bytes(BUNDLE)
        value = wc_monitoring.install_file(self.path)
        self.assertEqual((value['state'], value['total']), ('starting', len(BUNDLE)))
        self.assertEqual(self.sensor.calls[-1][-2:], ('install-file-job', str(self.path)))

    def test_a_matching_file_is_renamed_into_place_without_a_copy(self):
        self.path.write_bytes(BUNDLE)
        inode = os.stat(self.path).st_ino
        with patch.object(wc_monitoring.os, 'chown'):
            wc_monitoring.install_file_job(self.path)
        self.assertEqual(os.stat(wc_monitoring.BUNDLE).st_ino, inode)
        self.assertFalse(self.path.exists())
        self.assertTrue(wc_monitoring.installed())
        self.assertEqual(wc_monitoring.progress()['state'], 'installed')
        self.path.write_bytes(BUNDLE)
        with self.assertRaisesRegex(ValueError, 'already installed'):
            wc_monitoring.install_file(self.path)

    def test_a_mismatched_file_is_deleted_and_reported_failed(self):
        self.path.write_bytes(BUNDLE[:-1] + b'!')
        with self.assertRaisesRegex(ValueError, 'not the monitoring add-on'):
            wc_monitoring.install_file_job(self.path)
        self.assertFalse(self.path.exists())
        self.assertFalse(wc_monitoring.installed())
        value = wc_monitoring.progress()
        self.assertEqual(value['state'], 'failed'); self.assertIn('was deleted', value['error'])

    def test_enable_and_disable_round_trip_through_the_console_path(self):
        self.path.write_bytes(BUNDLE)
        with patch.object(wc_monitoring.os, 'chown'):
            wc_monitoring.install_file_job(self.path)
        on = wc_monitoring.cli_enable(True)
        self.assertTrue(on['enabled'] and on['active'])
        self.assertEqual(self.sensor.running, {'wc-prometheus.service', 'wc-grafana.service'})
        off = wc_monitoring.cli_enable(False)
        self.assertFalse(off['enabled'] or off['active'])
        self.assertEqual(self.sensor.running, set())

    def test_status_matches_the_golden_the_apps_parse(self):
        golden = json.loads((ROOT/'tests/fixtures/monitoring-addon-status.json').read_text())
        real_pin = json.loads((ROOT/'packaging/unified/monitoring-addon.json').read_text())
        wc_monitoring.PIN.write_text(json.dumps(real_pin))
        with patch.object(wc_monitoring.shutil, 'disk_usage', return_value=type('U', (), {'free': 3_000_000_000})()), \
             patch.object(wc_monitoring.time, 'time', return_value=1760918400.0), \
             patch.object(wc_monitoring, 'RESERVE', 512 * 1024**2), patch.object(wc_monitoring, 'RELAY', Path('/data/home/wlanpi')):
            wc_monitoring.report(state='failed', received=1048576, total=real_pin['bytes'],
                                 error='This file is not the monitoring add-on pinned by this firmware (version 1.0.0); it was deleted and nothing was installed')
            value = wc_monitoring.cli_status()
        self.assertEqual(value, golden)


class Redirect(unittest.TestCase):
    def test_download_follows_a_release_redirect(self):
        import http.server, threading
        payload = BUNDLE
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == '/releases/download/monitoring-addon-v1.0.0/addon.squashfs':
                    self.send_response(302); self.send_header('Location', '/objects/addon'); self.end_headers()
                else:
                    self.send_response(200); self.send_header('Content-Length', str(len(payload))); self.end_headers()
                    self.wfile.write(payload)
            def log_message(self, *args): pass
        server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        url = f'http://127.0.0.1:{server.server_port}/releases/download/monitoring-addon-v1.0.0/addon.squashfs'
        with Sensor() as sensor:
            pinned = json.loads(wc_monitoring.PIN.read_text())
            with patch.object(wc_monitoring, 'pin', return_value=dict(pinned, url=url)), \
                 patch.dict(os.environ, {'NO_PROXY': '*', 'no_proxy': '*'}):
                self.assertEqual(wc_monitoring.download()['installed'], True)
            self.assertTrue(wc_monitoring.installed())

    def test_start_download_refuses_when_another_download_or_upload_is_in_progress(self):
        # sensor-known-faults gap: only one add-on download or upload may run at a time,
        # and a second start_download must not overwrite the active job's progress or spawn systemd-run.
        with Sensor() as sensor:
            receiver = wc_monitoring.Receiver()
            self.addCleanup(receiver.abort)
            wc_monitoring.report(state='downloading', received=4096, total=len(BUNDLE))
            calls_before = list(sensor.calls)
            with self.assertRaisesRegex(ValueError, 'Another add-on installation is in progress'):
                wc_monitoring.start_download()
            self.assertEqual(sensor.calls, calls_before)
            self.assertEqual(wc_monitoring.progress()['state'], 'downloading')
            self.assertEqual(wc_monitoring.progress()['received'], 4096)


class UpgradePath(unittest.TestCase):
    def test_an_image_without_grafana_keeps_the_setting_and_data_and_offers_the_add_on(self):
        with Sensor() as sensor, patch.object(wc_console.wc_results, 'reconcile'), \
             patch.object(wc_console.wc_results, 'retire_health'), patch.object(wc_console.wc_orb, 'boot'):
            # Written by an older image whose root carried Grafana.
            wc_console.CONFIG.mkdir(parents=True)
            (wc_console.CONFIG/'monitoring.json').write_text(json.dumps({'enabled': True, 'origin': 'https://sensor.example'}))
            (wc_monitoring.MONITORING/'grafana').mkdir(parents=True)
            (wc_monitoring.MONITORING/'grafana/grafana.db').write_text('dashboards')
            wc_console.boot()
            value = wc_console.dashboards()
            self.assertTrue(value['restore_required']); self.assertTrue(value['data_kept'])
            self.assertEqual(sensor.running, set())
            self.assertTrue((wc_monitoring.MONITORING/'grafana/grafana.db').exists())
            sensor.install()
            wc_console.boot()  # the next boot restores them, without rereading the bundle
            self.assertEqual(sensor.running, {'wc-prometheus.service', 'wc-grafana.service'})
            self.assertFalse(wc_console.dashboards()['restore_required'])


    def test_an_orb_failure_never_skips_the_dashboards_restore(self):
        with Sensor() as sensor, patch.object(wc_console.wc_results, 'reconcile'), \
             patch.object(wc_console.wc_results, 'retire_health'), \
             patch.object(wc_console.wc_orb, 'boot', side_effect=ValueError('Orb migration backup already exists')):
            wc_console.CONFIG.mkdir(parents=True)
            (wc_console.CONFIG/'monitoring.json').write_text(json.dumps({'enabled': True, 'origin': 'https://sensor.example'}))
            sensor.install()
            with self.assertRaisesRegex(RuntimeError, 'orb: Orb migration backup already exists'):
                wc_console.boot()                    # still reported, so the unit and the trial see it
            self.assertEqual(sensor.running, {'wc-prometheus.service', 'wc-grafana.service'})

if __name__ == '__main__': unittest.main()
