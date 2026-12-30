#!/usr/bin/env python3
"""Owner settings and state survive a power cut: temp file, fsync it, rename, fsync the directory.

Without the directory fsync, a rename can be lost after the data was made
durable, and the owner's change silently reverts. Every atomic writer of
owner settings is checked for the whole sequence, in order.
"""
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'packaging/unified'))
sys.path.insert(0, str(ROOT/'packaging/unified/runtime'))
import wc_ab
import wc_c5_updater
import wc_identity
import wc_modes
import wc_rf_approval
import wc_servers
import wc_time
import wc_userlayer


class Recorder:
    """os.fsync and os.replace, in the order they happen, with what was synced."""

    def __init__(self, directory):
        self.directory, self.events = Path(directory), []
        self.real_fsync, self.real_replace = os.fsync, os.replace

    def fsync(self, fd):
        info = os.fstat(fd)
        if stat.S_ISDIR(info.st_mode):
            here = os.stat(self.directory)
            self.events.append('fsync directory' if (info.st_dev, info.st_ino) == (here.st_dev, here.st_ino)
                               else 'fsync another directory')
        else:
            self.events.append('fsync file')
        return self.real_fsync(fd)

    def replace(self, source, target):
        self.events.append('rename')
        return self.real_replace(source, target)

    def __enter__(self):
        self.patches = [patch('os.fsync', side_effect=self.fsync), patch('os.replace', side_effect=self.replace)]
        for p in self.patches: p.start()
        return self

    def __exit__(self, *exc):
        for p in reversed(self.patches): p.stop()


DURABLE = ['fsync file', 'rename', 'fsync directory']


class DurableWriters(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.dir = Path(self.temp.name)/'settings'
        self.dir.mkdir()

    def written(self, write, path):
        with Recorder(self.dir) as recorder:
            write()
        self.assertTrue(Path(path).is_file())
        return recorder.events

    def test_wc_identity_atomic(self):
        # Orb, console, display, Tailscale, gateway, MQTT, RADIUS settings and
        # certificates all write through this one.
        path = self.dir/'settings.json'
        self.assertEqual(self.written(lambda: wc_identity.atomic(path, '{"enabled": true}\n'), path), DURABLE)
        self.assertEqual([p.name for p in self.dir.iterdir()], ['settings.json'])

    def test_wc_userlayer_atomic(self):
        path = self.dir/'choices.json'
        self.assertEqual(self.written(lambda: wc_userlayer.atomic(path, '{}\n'), path), DURABLE)

    def test_wc_servers_settings(self):
        path = self.dir/'test-servers.json'
        with patch.object(wc_servers, 'SETTINGS', path):
            self.assertEqual(self.written(lambda: wc_servers._save({'servers': []}), path), DURABLE)

    def test_wc_rf_approval_permit(self):
        with patch.object(wc_rf_approval, 'ROOT', self.dir), patch.object(wc_rf_approval, 'verify', return_value={'ok': True}):
            path = wc_rf_approval.path_for('02:00:00:00:00:01')
            self.assertEqual(self.written(lambda: wc_rf_approval.install('02:00:00:00:00:01', 'permit'), path), DURABLE)

    # Already durable; pinned so they stay that way.
    def test_wc_time_atomic(self):
        path = self.dir/'time.json'
        self.assertEqual(self.written(lambda: wc_time.atomic(path, {'a': 1}), path), DURABLE)

    def test_wc_modes_atomic(self):
        path = self.dir/'desired.json'
        self.assertEqual(self.written(lambda: wc_modes.atomic(path, '{}\n'), path), DURABLE)

    def test_wc_ab_atomic(self):
        path = self.dir/'staged.json'
        self.assertEqual(self.written(lambda: wc_ab.atomic(path, '{}\n'), path), DURABLE)

    def test_wc_c5_updater_atomic(self):
        path = self.dir/'state.json'
        self.assertEqual(self.written(lambda: wc_c5_updater.atomic(path, {'a': 1}), path), DURABLE)

    def test_a_failed_write_leaves_the_old_file_and_no_temp(self):
        path = self.dir/'settings.json'
        path.write_text('old\n')
        with patch('os.fsync', side_effect=OSError(5, 'I/O error')):
            with self.assertRaises(OSError):
                wc_identity.atomic(path, 'new\n')
        self.assertEqual(path.read_text(), 'old\n')
        self.assertEqual([p.name for p in self.dir.iterdir()], ['settings.json'])


if __name__ == '__main__':
    unittest.main()
