#!/usr/bin/env python3
"""No unattended Debian upgrades on any board's image; apt itself stays for the owner."""
import os
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
UNIFIED = ROOT/'packaging/unified'
sys.path.insert(0, str(UNIFIED))
import apt_timers


class Timers(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        # As Debian's apt package leaves a root: the timers enabled, apt present.
        wants = self.root/'etc/systemd/system/timers.target.wants'; wants.mkdir(parents=True)
        for timer in ('apt-daily.timer', 'apt-daily-upgrade.timer', 'fstrim.timer'):
            os.symlink('/usr/lib/systemd/system/' + timer, wants/timer)
        (self.root/'usr/bin').mkdir(parents=True); (self.root/'usr/bin/apt-get').write_text('apt')

    def test_a_debian_root_fails_until_masked(self):
        with self.assertRaisesRegex(ValueError, 'apt-daily.timer is not masked'):
            apt_timers.validate(self.root)
        self.assertEqual(apt_timers.install(self.root), list(apt_timers.UNITS))
        self.assertEqual(apt_timers.validate(self.root), list(apt_timers.UNITS))
        system = self.root/'etc/systemd/system'
        for unit in apt_timers.UNITS:
            self.assertEqual(os.readlink(system/unit), '/dev/null', unit)
        self.assertEqual(sorted(p.name for p in (system/'timers.target.wants').iterdir()), ['fstrim.timer'])
        self.assertTrue((self.root/'usr/bin/apt-get').exists())        # the owner's apt is untouched
        apt_timers.install(self.root)                                    # idempotent
        apt_timers.validate(self.root)

    def test_an_enabled_or_unmasked_unit_or_missing_apt_fails(self):
        apt_timers.install(self.root)
        system = self.root/'etc/systemd/system'
        os.symlink('/usr/lib/systemd/system/apt-daily-upgrade.timer', system/'timers.target.wants/apt-daily-upgrade.timer')
        with self.assertRaisesRegex(ValueError, 'still enabled'):
            apt_timers.validate(self.root)
        apt_timers.install(self.root)
        (system/'apt-daily-upgrade.service').unlink()
        with self.assertRaisesRegex(ValueError, 'apt-daily-upgrade.service is not masked'):
            apt_timers.validate(self.root)
        apt_timers.install(self.root)
        (self.root/'usr/bin/apt-get').unlink()
        with self.assertRaisesRegex(ValueError, 'run apt by hand'):
            apt_timers.validate(self.root)


class EveryBoard(unittest.TestCase):
    """The runtime installer masks them."""

    def test_the_installer_calls_it(self):
        for path, call in (('unified/install-runtime.py', 'apt_timers.install(root)'),
                           ):
            self.assertIn(call, (UNIFIED.parent/path).read_text(), path)


if __name__ == '__main__':
    unittest.main()
