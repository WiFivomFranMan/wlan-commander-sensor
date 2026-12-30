#!/usr/bin/env python3
"""A board without a Bluetooth radio must not restart the two Bluetooth helpers every few seconds for ever."""
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

UNIFIED = Path(__file__).resolve().parents[1] / 'packaging/unified'
INSTALL = (UNIFIED / 'install-runtime.py').read_text()


class Restarts(unittest.TestCase):
    def test_every_image_makes_both_helpers_wait_longer_after_each_failure(self):
        """install-runtime.py runs for every image."""
        self.assertIn("\n    for name in ('bt-agent', 'bt-network'):\n        write('/etc/systemd/system/' + name + '.service.d/wc-restart.conf',\n"
                      "              '[Service]\\nRestartSteps=8\\nRestartMaxDelaySec=10min\\n')\n", INSTALL)

    def test_an_adapter_that_appears_later_starts_the_enabled_helpers_and_no_others(self):
        """Runs the rule's own shell lines against a stand-in systemctl."""
        rules = (UNIFIED / 'runtime/90-wc-bluetooth.rules').read_text()
        lines = re.findall(r"""^ACTION=="add", SUBSYSTEM=="bluetooth", KERNEL=="hci\[0-9\]\*", RUN\+="/bin/sh -c '(.*)'"$""", rules, re.M)
        self.assertEqual(len(lines), 2)
        for off in ((), ('bt-agent.service',), ('bt-network.service',)):
            with self.subTest(off=off), tempfile.TemporaryDirectory() as folder:
                calls = Path(folder) / 'calls'
                stand_in = Path(folder) / 'systemctl'
                stand_in.write_text('#!/bin/sh\n'
                                    'if [ "$2" = is-enabled ]; then case " $OFF " in *" $3 "*) exit 1;; esac; exit 0; fi\n'
                                    'echo "$*" >> "$CALLS"\n')
                stand_in.chmod(0o755)
                env = {'PATH': folder + ':/usr/bin:/bin', 'CALLS': str(calls), 'OFF': ' '.join(off)}
                for line in lines:
                    self.assertEqual(subprocess.run(['/bin/sh', '-c', line], env=env).returncode, 0)
                wanted = [f'--no-block restart {unit}' for unit in ('bt-agent.service', 'bt-network.service')
                          if unit not in off]
                self.assertEqual(calls.read_text().splitlines() if calls.exists() else [], wanted)

if __name__ == '__main__':
    unittest.main()
