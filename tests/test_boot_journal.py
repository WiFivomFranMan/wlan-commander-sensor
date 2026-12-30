#!/usr/bin/env python3
"""The image must carry an empty /var/log/journal (see packaging/unified/boot_journal.py)."""
import os
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'packaging/unified'))
import boot_journal


class BootJournalTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / 'etc').mkdir()
        (self.root / 'var/log').mkdir(parents=True)
        # chown to one of our own groups needs no root, and it is not the group new folders get
        others = [g for g in os.getgroups() if g != (self.root / 'var/log').stat().st_gid]
        self.gid = (others or [os.getgid()])[0]
        (self.root / 'etc/group').write_text(f'root:x:0:\nsystemd-journal:x:{self.gid}:\n')
        self.folder = self.root / 'var/log/journal'

    def test_install_makes_the_folder_journald_would_and_can_run_twice(self):
        for _ in range(2):
            boot_journal.install(self.root)
            info = self.folder.stat()
            self.assertEqual((info.st_mode & 0o7777, info.st_gid), (0o2755, self.gid))

    def test_an_image_without_it_is_refused(self):
        with self.assertRaisesRegex(ValueError, 'lacks /var/log/journal'):
            boot_journal.validate(self.root)
        self.folder.symlink_to('/var/log.hdd/journal')
        with self.assertRaisesRegex(ValueError, 'lacks /var/log/journal'):
            boot_journal.validate(self.root)

    def test_wrong_permissions_and_left_over_logs_are_refused(self):
        boot_journal.install(self.root)
        self.folder.chmod(0o755)
        with self.assertRaisesRegex(ValueError, 'not readable'):
            boot_journal.validate(self.root)
        self.folder.chmod(0o2755)
        (self.folder / 'machine').mkdir()
        with self.assertRaisesRegex(ValueError, 'another machine'):
            boot_journal.validate(self.root)

    def test_no_journal_group_is_an_error(self):
        (self.root / 'etc/group').write_text('root:x:0:\n')
        with self.assertRaisesRegex(ValueError, 'no systemd-journal group'):
            boot_journal.install(self.root)

if __name__ == '__main__':
    unittest.main()
