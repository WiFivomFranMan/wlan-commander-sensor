#!/usr/bin/env python3
"""A power cut in the first start must not leave a sensor without a name or SSH keys for good.

ext4 keeps a new file and loses its content when the power goes before the content is written out,
which can be half a minute later. Runs the part of wc-board-setup that makes them, on a folder.
"""
import io
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
import unittest.mock

SOURCE = (Path(__file__).resolve().parents[1] / 'packaging/unified/runtime/wc-board-setup').read_text()
PART = SOURCE[SOURCE.index('def missing(path):'):SOURCE.index("user = pwd.getpwnam('wlanpi')")]
OWNER = SOURCE[SOURCE.index('def owners(path, user):'):SOURCE.index("identity = Path('/data/identity')")]
FOLDERS = SOURCE[SOURCE.index("for folder in ('.local'"):SOURCE.index('# Patched Broadcom firmware')]
KEYS = [f'data/identity/ssh/ssh_host_{kind}_key' for kind in ('ed25519', 'rsa', 'ecdsa')]


class FirstStart(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        for name in ('data/identity/ssh', 'data/settings', 'etc'):
            (self.root / name).mkdir(parents=True)
        (self.root / 'data/identity/machine-id').write_text('0' * 26 + 'abcdef\n')
        (self.root / 'etc/hosts').write_text('127.0.0.1\tlocalhost\n')

    def start(self):
        done = []

        def run(command, **_):
            if command[0] == 'ssh-keygen':
                key = Path(command[-1])
                assert not key.exists(), 'ssh-keygen would ask before it replaces a file, and wait'
                key.write_text('new key\n')
                key.with_name(key.name + '.pub').write_text('new public key\n')
            done.append(command[0])
            return subprocess.CompletedProcess(command, 0)
        names = {}
        fake = types.SimpleNamespace(O_RDONLY=os.O_RDONLY, close=os.close, fsync=lambda fd: done.append(names[fd]))

        def opened(path, flags):
            descriptor = os.open(path, flags)
            names[descriptor] = Path(path).name
            return descriptor
        fake.open = opened
        exec(PART, dict(Path=lambda name: self.root / name.lstrip('/'), model='raspberry-pi-5', sys=None,
                        subprocess=types.SimpleNamespace(run=run), os=fake))
        return done

    def test_what_is_made_is_written_out_before_anything_uses_it(self):
        keys = [['ssh-keygen', f'ssh_host_{kind}_key', f'ssh_host_{kind}_key.pub', 'ssh'] for kind in ('ed25519', 'rsa', 'ecdsa')]
        # Each file and its folder, and no os.sync(): that waited for everything else the first start unpacks.
        self.assertEqual(self.start(), ['hostname', 'settings', 'hostname', *sum(keys, [])])
        self.assertEqual(self.start(), ['hostname'])               # an ordinary start writes nothing

    def test_empty_files_are_made_again(self):
        for name in (*KEYS, 'data/settings/hostname'):
            (self.root / name).touch()
        self.start()
        self.assertEqual((self.root / 'data/settings/hostname').read_text(), 'WC-pi5-abcdef\n')
        self.assertEqual({(self.root / key).read_text() for key in KEYS}, {'new key\n'})

    def test_an_unusual_folder_of_the_owners_does_not_stop_the_start(self):
        # SSH, the web page and USB all wait for this service.
        home = self.root / 'data/home/wlanpi'
        home.mkdir(parents=True)
        user = types.SimpleNamespace(pw_uid=os.getuid(), pw_gid=os.getgid())

        def folders():
            errors = io.StringIO()
            names = dict(Path=lambda name: self.root / name.lstrip('/'), user=user, os=os,
                         sys=types.SimpleNamespace(stderr=errors))
            exec(OWNER + FOLDERS, names)
            return errors.getvalue()
        self.assertEqual(folders(), '')
        self.assertTrue((home / '.local/share').is_dir())
        shutil.rmtree(home / '.local')
        (home / '.local').symlink_to('/media/a-stick-that-is-not-there')
        self.assertIn('/home/wlanpi/.local/share', folders())
        self.assertTrue((home / '.local').is_symlink())
        (home / '.local').unlink()
        (home / '.local').write_text('a file\n')
        self.assertIn('/home/wlanpi/.local', folders())
        self.assertEqual((home / '.local').read_text(), 'a file\n')

    def test_the_owners_name_and_keys_stay(self):
        for name in KEYS:
            (self.root / name).write_text('in use\n')
        (self.root / 'data/settings/hostname').write_text('my-sensor\n')
        self.assertEqual(self.start(), ['hostname'])
        self.assertEqual((self.root / 'etc/hostname').read_text(), 'my-sensor\n')
        self.assertEqual({(self.root / key).read_text() for key in KEYS}, {'in use\n'})


class OneFailedRun(unittest.TestCase):
    def test_a_device_that_never_finishes_starting_stops_only_a_compute_module(self):
        part = SOURCE[SOURCE.index("settled = subprocess.run("):SOURCE.index('product = None')]
        for board, stops in ((b'raspberrypi,5-model-b\0brcm,bcm2712\0', False), (b'friendlyarm,nanopi-zero2\0', False),
                             (b'raspberrypi,4-compute-module\0brcm,bcm2711\0', True)):
            for settled in (0, 1):
                run = lambda *_, **__: subprocess.CompletedProcess([], settled)
                names = dict(Path=lambda _: types.SimpleNamespace(read_bytes=lambda: board), sys=sys,
                             subprocess=types.SimpleNamespace(run=run))
                with self.subTest(board=board, settled=settled), unittest.mock.patch.object(sys, 'stderr'):
                    if stops and settled:
                        self.assertRaises(SystemExit, exec, part, names)
                    else:
                        exec(part, names)

    def test_what_needs_these_services_waits_for_their_next_run(self):
        # Seen in a virtual machine: wc-board-setup ran into its time limit and worked at the second run,
        # but SSH and the web page had been cancelled for the whole start.
        for name in ('wc-board-setup', 'wc-identity-setup'):
            unit = (Path(__file__).resolve().parents[1] / f'packaging/unified/runtime/{name}.service').read_text()
            for line in ('Restart=on-failure', 'RestartMode=direct', 'StartLimitBurst=3', 'StartLimitIntervalSec=900'):
                self.assertIn('\n' + line + '\n', unit, name)


class OwnersFolders(unittest.TestCase):
    """~/.local belonged to root, so 'pip install --user' and pipx failed for the owner."""

    def folder(self, path, uid):
        changed = []
        real = Path.stat
        part = SOURCE[SOURCE.index('def owners(path, user):'):SOURCE.index("identity = Path('/data/identity')")]
        scope = dict(os=types.SimpleNamespace(chown=lambda p, u, g, follow_symlinks: changed.append((p, u, g, follow_symlinks))))
        exec(part, scope)
        with unittest.mock.patch.object(Path, 'stat', lambda self, **k: types.SimpleNamespace(
                st_uid=uid, st_mode=real(self, **k).st_mode)):
            scope['owners'](path, types.SimpleNamespace(pw_uid=1000, pw_gid=1000))
        return changed

    def test_the_home_folder_is_prepared_first(self):
        part = SOURCE[SOURCE.index("user = pwd.getpwnam('wlanpi')"):SOURCE.index('# Patched Broadcom')]
        done = []

        class Folder(str):
            def __truediv__(self, name): return Folder(self + '/' + name)
            def chmod(self, mode): done.append((str(self), oct(mode)))
        exec(part, dict(Path=Folder, pwd=types.SimpleNamespace(getpwnam=lambda _: types.SimpleNamespace(pw_uid=1000, pw_gid=1000)),
                        os=types.SimpleNamespace(chown=lambda p, u, g: done.append((str(p), u, g))),
                        owners=lambda path, user: done.append(('owners', str(path)))))
        home, captures = '/data/home/wlanpi', '/data/captures'
        self.assertEqual(done, [(home, 1000, 1000), (home, '0o750'), (captures, 1000, 1000), (captures, '0o750'),
                                ('owners', home + '/.local'), ('owners', home + '/.local/share')])

    def test_made_or_taken_back_from_root_and_never_through_a_link(self):
        with tempfile.TemporaryDirectory() as directory:
            folder, link = Path(directory) / '.local', Path(directory) / 'link'
            self.assertEqual(self.folder(folder, 0), [(folder, 1000, 1000, False)])
            self.assertTrue(folder.is_dir())
            self.assertEqual(self.folder(folder, 1000), [])           # the owner's own stays as it is
            link.symlink_to('/etc')
            self.assertEqual(self.folder(link, 0), [])


if __name__ == '__main__':
    unittest.main()
