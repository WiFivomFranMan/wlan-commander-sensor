#!/usr/bin/env python3
from pathlib import Path
import sys
import os
import pwd
import subprocess
import tempfile
import unittest
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'packaging/unified/runtime'))
import wc_jobs as jobs
import wc_resources
import wc_capture


class JobSafety(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        item = patch.object(jobs, 'REQUESTS', Path(temporary.name) / 'requests')
        item.start()
        self.addCleanup(item.stop)
        item = patch.object(jobs, 'DATA', Path(temporary.name) / 'tools')
        item.start()
        self.addCleanup(item.stop)

    def radio(self, **flags):
        channel = dict(mhz=5180, disabled=False, no_ir=False, radar=False)
        channel.update(flags)
        return [dict(resource='phy0', interfaces=['wlan0'], verified=True,
                     modes=['AP', 'monitor'], frequencies=[channel])]

    def test_busy_capture_never_reaches_process_launch(self):
        with patch.object(jobs.wc_capabilities, 'radio_inventory', return_value=self.radio()), \
                patch.object(jobs.wc_resources, 'call', side_effect=wc_resources.BusyError('Phone capture')), \
                patch.object(jobs.subprocess, 'run') as launch:
            with self.assertRaisesRegex(wc_resources.BusyError, 'Phone capture'):
                jobs.start('profiler', 'wlan0', 5180)
            launch.assert_not_called()

    def test_a_capture_that_could_not_be_kept_is_refused_before_it_starts(self):
        from types import SimpleNamespace
        with patch('shutil.disk_usage', return_value=SimpleNamespace(free=500 * 1024 ** 2)), \
                patch.object(jobs.wc_capabilities, 'radio_inventory', return_value=self.radio()), \
                patch.object(wc_capture, 'preflight'), patch.object(jobs.wc_resources, 'call') as reserve:
            with self.assertRaisesRegex(ValueError, 'Storage is nearly full'):
                jobs.start('capture', 'wlan0', 5180)
            reserve.assert_not_called()

    def test_restricted_ap_frequencies_do_not_reserve_or_change_radio(self):
        for flag in ('disabled', 'no_ir', 'radar'):
            with self.subTest(flag=flag), \
                    patch.object(jobs.wc_capabilities, 'radio_inventory', return_value=self.radio(**{flag: True})), \
                    patch.object(jobs.wc_resources, 'call') as reserve, \
                    patch.object(jobs.subprocess, 'run') as launch:
                with self.assertRaisesRegex(ValueError, 'on that channel'):
                    jobs.start('profiler', 'wlan0', 5180)
                reserve.assert_not_called()
                launch.assert_not_called()

    def test_arguments_cannot_select_other_services_or_shell_commands(self):
        for tool, iface in [('ssh', 'wlan0'), ('kismet', '-x'), ('profiler', 'wlan0;reboot')]:
            with self.assertRaises(ValueError):
                jobs.command(tool, iface, 5180)
        with self.assertRaises(ValueError):
            jobs.stop('../../ssh')

    def test_stop_of_a_tool_that_is_not_running_is_not_a_failure(self):
        # systemctl exits 5 for a unit that does not exist, which is what a stopped tool is.
        import subprocess
        import wc_servers
        for module, name in ((jobs, 'capture'), (wc_servers, 'xfr')):
            with self.subTest(name), patch.object(module.subprocess, 'run') as run:
                run.return_value = subprocess.CompletedProcess(['systemctl'], 5)
                module.stop(name)
                run.return_value = subprocess.CompletedProcess(['systemctl'], 1)
                with self.assertRaises(subprocess.CalledProcessError):
                    module.stop(name)

    def test_the_workers_own_reason_reaches_the_owner(self):
        import subprocess
        jobs.REQUESTS.mkdir(exist_ok=True)
        radio = self.radio(); radio[0]['modes'].append('monitor')
        def run(argv, **_):
            if argv[0] == 'systemd-run':    # the worker, in a service of its own, finds the radio in use
                self.assertFalse((jobs.REQUESTS / 'kismet.failed').exists())
                if self.reason: (jobs.REQUESTS / 'kismet.failed').write_text(self.reason)
            return subprocess.CompletedProcess(argv, 3 if 'is-active' in argv else 0)
        for self.reason, words in (('The radio refused this channel.', 'refused this channel'), ('', 'stopped while it was starting')):
            (jobs.REQUESTS / 'kismet.failed').write_text('an older failure')
            with patch.object(jobs.wc_capabilities, 'radio_inventory', return_value=radio), patch.object(jobs.wc_resources, 'call', return_value={'token': 't'}), \
                    patch.object(jobs.subprocess, 'run', side_effect=run), self.assertRaisesRegex(ValueError, words):
                jobs.start('kismet', 'wlan0')

    def test_dns_check_tells_a_failed_server_from_a_missing_name(self):
        import subprocess
        import wc_diagnostics
        header = ';; Got answer:\n;; ->>HEADER<<- opcode: QUERY, status: {}, id: 1\n;; flags: qr rd ra; QUERY: 1\n\n;; OPT PSEUDOSECTION:\n; EDNS: version: 0, flags:; udp: 65494\n'
        for status, answer in (('SERVFAIL', ''), ('NXDOMAIN', ''), ('NOERROR', 'x.test.\t60\tIN\tA\t192.0.2.1')):
            with patch.object(wc_diagnostics.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, header.format(status) + (';; ANSWER SECTION:\n' + answer if answer else ''), '')):
                result = wc_diagnostics.run('dns', 'x.test')
            self.assertEqual((result['dns_status'], result['output']), (status, answer))

    def test_old_automation_owner_cannot_stop_a_new_radio_run(self):
        jobs.REQUESTS.mkdir()
        marker = jobs.REQUESTS / 'capture.automation'
        marker.write_text('b' * 32)
        with patch.object(jobs, 'stop') as stop:
            jobs.stop_automation('capture', 'a' * 32)
            stop.assert_not_called()
            jobs.stop_automation('capture', 'b' * 32)
            stop.assert_called_once_with('capture')
        self.assertFalse(marker.exists())

    def test_automated_scan_refuses_associated_station_before_reserving_radio(self):
        radio = self.radio()
        radio[0]['modes'].append('managed')
        with patch.object(jobs.wc_capabilities, 'radio_inventory', return_value=radio), \
                patch('wc_capture.preflight', side_effect=ValueError('Associated station is protected')), \
                patch.object(jobs.wc_resources, 'call') as reserve, patch.object(jobs.subprocess, 'run') as launch:
            with self.assertRaisesRegex(ValueError, 'Associated station'):
                jobs.start('scanner', 'wlan0', runtime_seconds=20, run_id='a' * 32)
            reserve.assert_not_called()
            launch.assert_not_called()

    def test_capture_collection_never_follows_parser_symlinks(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary); source = base / 'source'; source.mkdir()
            destination = base / 'results'; destination.mkdir(mode=0o700)
            secret = base / 'secret'; secret.write_bytes(b'protected')
            (source / 'capture.pcap0').symlink_to(secret)
            os.link(secret, source / 'capture.pcap2')
            (source / 'capture.pcap1').write_bytes(b'capture')
            (source / 'unrelated').write_bytes(b'ignored')
            wc_capture.collect_capture(source, destination)
            self.assertEqual([p.name for p in destination.iterdir()], ['capture.pcap1'])
            self.assertEqual((destination / 'capture.pcap1').read_bytes(), b'capture')
            self.assertEqual((destination / 'capture.pcap1').stat().st_mode & 0o777, 0o600)
            self.assertEqual(secret.read_bytes(), b'protected')

    def test_capture_collection_is_bounded_and_preserves_previous_results(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary); source = base / 'source'; source.mkdir()
            destination = base / 'results'; destination.mkdir()
            (source / 'capture.pcap0').write_bytes(b'x' * 1025)
            with patch.object(wc_capture, 'MAX_CAPTURE_FILE_BYTES', 1024):
                wc_capture.collect_capture(source, destination)
            self.assertFalse(list(destination.iterdir()))
            (source / 'capture.pcap0').write_bytes(b'new')
            (destination / 'capture.pcap0').write_bytes(b'previous')
            with self.assertRaises(FileExistsError):
                wc_capture.collect_capture(source, destination)
            self.assertEqual((destination / 'capture.pcap0').read_bytes(), b'previous')

    @unittest.skipUnless(os.geteuid() == 0, 'real Linux privilege-drop test requires root')
    def test_tcpdump_account_can_write_spool_but_not_protected_results(self):
        account = pwd.getpwnam('tcpdump')
        with tempfile.TemporaryDirectory(dir='/tmp') as temporary:
            base = Path(temporary); base.chmod(0o711)
            destination = base / 'results'; destination.mkdir(mode=0o700)
            with patch.object(wc_capture, 'SPOOL', base / 'spool'):
                with wc_capture.capture_output(destination) as (scratch, name):
                    self.assertEqual(name, 'tcpdump')
                    code = "import os,sys;os.setgroups([]);os.setgid(int(sys.argv[1]));os.setuid(int(sys.argv[2]));open(sys.argv[3],'wb').write(b'capture');\ntry: open(sys.argv[4],'wb')\nexcept PermissionError: pass\nelse: raise AssertionError('Protected result directory was writable')"
                    subprocess.run(['/usr/bin/python3', '-c', code, str(account.pw_gid), str(account.pw_uid), str(scratch / 'capture.pcap0'), str(destination / 'unexpected')], check=True)
                self.assertFalse(scratch.exists())
                result = destination / 'capture.pcap0'
                self.assertEqual(result.read_bytes(), b'capture')
                self.assertEqual(result.stat().st_uid, 0)
                self.assertEqual(result.stat().st_mode & 0o777, 0o600)


if __name__ == '__main__':
    unittest.main()
