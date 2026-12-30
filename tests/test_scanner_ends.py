"""A scan started from the web page ends by itself, as a capture does, and its radio is free again."""
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / 'packaging/unified/runtime'))
import wc_jobs as jobs  # noqa: E402

RADIO = [dict(resource='phy0', interfaces=['wlan0'], verified=True, modes=['managed', 'monitor', 'AP'],
              frequencies=[dict(mhz=2437, channel=6, disabled=False, no_ir=False, radar=False)])]


class Limit(unittest.TestCase):
    def limits(self, tool, frequency=None, **more):
        """RuntimeMaxSec as systemd-run is given it."""
        with tempfile.TemporaryDirectory() as folder:
            requests, asked = pathlib.Path(folder), []

            def run(argv, **_):
                if argv[0] == 'systemd-run':
                    asked.extend(argv)
                    (requests / (tool + '.ready')).write_text('t')
                return subprocess.CompletedProcess(argv, 0)
            with patch.object(jobs, 'REQUESTS', requests), patch.object(jobs, 'DATA', requests / 'tools'), patch.object(jobs.wc_capabilities, 'radio_inventory', return_value=RADIO), \
                    patch.object(jobs.wc_resources, 'call', return_value={'token': 't'}), patch('wc_capture.preflight'), \
                    patch.object(jobs.subprocess, 'run', side_effect=run):
                jobs._start(tool, 'wlan0', frequency, **more)
            return [part for part in asked if part.startswith('--property=RuntimeMaxSec=')]

    def test_scanner_and_capture_end_after_fifteen_minutes(self):
        for tool in ('scanner', 'capture'):
            self.assertEqual(self.limits(tool), ['--property=RuntimeMaxSec=900s'], tool)

    def test_a_shorter_limit_is_kept(self):
        self.assertEqual(self.limits('scanner', runtime_seconds=20), ['--property=RuntimeMaxSec=20s'])

    def test_what_an_owner_leaves_running_has_no_limit(self):
        self.assertEqual(self.limits('kismet'), [])
        self.assertEqual(self.limits('profiler', 2437), [])


if __name__ == '__main__':
    unittest.main()
