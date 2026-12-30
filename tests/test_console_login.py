#!/usr/bin/env python3
"""No console signs in by itself, in a new image or after an update (packaging/unified/console_login.py)."""
import importlib.util
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
UNIFIED = ROOT / 'packaging/unified'
sys.path.insert(0, str(UNIFIED))
sys.path.insert(0, str(UNIFIED / 'runtime'))
import console_login as cl  # noqa: E402
import wc_base_manifest as base  # noqa: E402
import wc_userlayer as layer  # noqa: E402

# Byte for byte what Armbian's base image carries.
ARMBIAN = '[Service]\nExecStart=\nExecStart=-/sbin/agetty --noissue --autologin root %I $TERM\nType=idle\n'
ARMBIAN_SHA256 = 'b430df585c7a05e0c77989bba8b3fab789695f1a1e09817b253f997ed9839aa2'
# Debian Trixie's own ExecStart lines.
SCREEN = "[Service]\nExecStart=-/sbin/agetty -o '-- \\\\u' --noreset --noclear - ${TERM}\nImportCredential=agetty.*\nImportCredential=login.*\n"
SERIAL = "[Service]\nExecStart=-/sbin/agetty -o '-- \\\\u' --noreset --noclear --keep-baud 115200,57600,38400,9600 - ${TERM}\n"
SHIPPED = ('etc/systemd/system/getty@.service.d/override.conf', 'etc/systemd/system/serial-getty@.service.d/override.conf')


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def setUpModule():
    if not hasattr(os, 'listxattr'):                  # as in unified-userlayer.py: a Mac's Python has none
        shim = patch.object(os, 'listxattr', return_value=[], create=True)
        shim.start()
        unittest.addModuleCleanup(shim.stop)


class Case(unittest.TestCase):
    def setUp(self):
        self.root = self.make_root('root')

    def make_root(self, name):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name) / name
        self.write(root, 'usr/lib/systemd/system/getty@.service', SCREEN)
        self.write(root, 'usr/lib/systemd/system/serial-getty@.service', SERIAL)
        self.write(root, 'usr/lib/systemd/system/getty@tty1.service.d/10-noclear.conf', '[Service]\nTTYVTDisallocate=no\n')
        self.write(root, 'usr/lib/systemd/system/debug-shell.service', '[Service]\nExecStart=/bin/bash\nTTYPath=/dev/tty9\n')
        self.write(root, 'usr/lib/systemd/system-generators/systemd-getty-generator', '').chmod(0o755)
        self.write(root, 'etc/shadow', 'root:!:1::::::\ndaemon:*:1::::::\nwlanpi:$y$hash:1::::::\n')
        wants = root / 'etc/systemd/system/getty.target.wants'
        wants.mkdir(parents=True)
        (wants / 'getty@tty1.service').symlink_to('/usr/lib/systemd/system/getty@.service')
        (root / 'etc/issue.d').mkdir()
        (root / cl.ISSUE).symlink_to(cl.SETUP_ISSUE)
        return root

    @staticmethod
    def write(root, name, text):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def armbian(self, root):
        for name in SHIPPED:
            self.write(root, name, ARMBIAN)


class Image(Case):
    def test_the_drop_ins_2_1_60_shipped_are_refused(self):
        self.armbian(self.root)
        with self.assertRaises(ValueError) as raised:
            cl.validate(self.root)
        for name in SHIPPED:
            self.assertIn(name, str(raised.exception))

    def test_install_removes_them_and_can_run_twice(self):
        self.armbian(self.root)
        self.write(self.root, 'etc/systemd/system/getty@tty1.service.d/override.conf', ARMBIAN)
        self.write(self.root, 'etc/systemd/system/serial-getty@ttyGS0.service.d/override.conf', ARMBIAN)
        other = self.write(self.root, 'etc/systemd/system/serial-getty@.service.d/10-speed.conf', '[Service]\nRestartSec=1\n')
        for _ in range(2):
            cl.install(self.root)
            self.assertEqual(sorted(p.name for p in (self.root / 'etc/systemd/system').iterdir()),
                             ['getty.target.wants', 'serial-getty@.service.d'])
            self.assertTrue(other.is_file())

    def test_the_login_prompts_show_the_setup_code(self):
        import wc_identity
        self.assertEqual(Path(cl.SETUP_ISSUE), wc_identity.ISSUE)       # written there, read from here
        (self.root / cl.ISSUE).unlink()
        with self.assertRaisesRegex(ValueError, 'setup code'):
            cl.validate(self.root)
        for _ in range(2):
            cl.install(self.root)
        self.assertEqual(os.readlink(self.root / cl.ISSUE), cl.SETUP_ISSUE)
        self.assertEqual((self.root / 'etc/issue').read_text(), 'WLAN Commander sensor \\n \\l\n\n')

    def test_debians_own_consoles_are_accepted(self):
        cl.validate(self.root)

    def test_every_other_way_to_skip_the_password_is_refused(self):
        drop_in = 'etc/systemd/system/getty@tty2.service.d/x.conf'
        for command in ('-/sbin/agetty -a root %I $TERM', '-/sbin/agetty -aroot - $TERM', '-/sbin/agetty -Ja root - $TERM',
                        '-/sbin/agetty --autologin=wlanpi - $TERM', '-/sbin/agetty --noclear \\\n  --autologin root - $TERM',
                        '-/sbin/agetty --skip-login --login-program /bin/bash - $TERM', "-/sbin/agetty -o '-f root' - $TERM",
                        '/bin/login -f root', "/bin/sh -c 'exec agetty --autologin root tty3'"):
            for name in (drop_in, 'usr/lib/systemd/system/my-console.service', 'usr/local/lib/systemd/system/c.service'):
                with self.subTest(command=command, name=name):
                    path = self.write(self.root, name, '[Service]\nExecStart=\nExecStart=' + command + '\n')
                    with self.assertRaisesRegex(ValueError, 'without a password: ' + name):
                        cl.validate(self.root)
                    path.unlink()
        cl.validate(self.root)

    def test_systemd_credentials_and_the_debug_shell_are_refused(self):
        for name, text in (('etc/credstore/getty@tty1.service.agetty.autologin', 'root'), ('usr/lib/credstore/login.noauth', 'yes'),
                           ('etc/systemd/system/getty@.service.d/c.conf', '[Service]\nSetCredential=agetty.autologin:root\n'),
                           ('etc/systemd/system/sysinit.target.wants/debug-shell.service', '')):
            with self.subTest(name=name):
                path = self.write(self.root, name, text)
                with self.assertRaisesRegex(ValueError, 'without a password: ' + name):
                    cl.validate(self.root)
                path.unlink()

    def test_a_comment_or_another_programs_option_is_not_a_login(self):
        self.write(self.root, 'etc/systemd/system/a.service', '[Service]\n# agetty --autologin root\nExecStart=/usr/bin/tool -a root\n')
        self.write(self.root, 'etc/systemd/system/b.service', '[Service]\nExecStart=/usr/local/sbin/wc-persist-login -n\n')
        cl.validate(self.root)

    def test_an_empty_or_shared_root_password_is_refused(self):
        shadow = self.root / 'etc/shadow'
        text = shadow.read_text()
        for old, new, message in (('root:!:', 'root::', 'root has an empty password'), ('root:!:', 'root:$y$x:', 'root has a password'),
                                  ('wlanpi:$y$hash:', 'wlanpi::', 'wlanpi has an empty password')):
            shadow.write_text(text.replace(old, new))
            with self.assertRaisesRegex(ValueError, message):
                cl.validate(self.root)

    def test_an_image_nobody_could_log_in_to_is_refused(self):
        system = self.root / 'etc/systemd/system'
        for unit in ('getty@.service', 'serial-getty@.service'):
            (system / unit).symlink_to('/dev/null')
            with self.assertRaisesRegex(ValueError, unit + ' is masked'):
                cl.validate(self.root)
            (system / unit).unlink()
        generator = self.root / 'usr/lib/systemd/system-generators/systemd-getty-generator'
        generator.chmod(0o644)
        with self.assertRaisesRegex(ValueError, 'serial console'):
            cl.validate(self.root)
        generator.chmod(0o755)
        (system / 'getty.target.wants/getty@tty1.service').unlink()
        with self.assertRaisesRegex(ValueError, 'on the screen'):
            cl.validate(self.root)

class Update(Case):
    """An update replaces the root slot; wc_userlayer then copies the owner's changes into it."""

    def setUp(self):
        super().setUp()
        self.old = self.make_root('old')
        self.armbian(self.old)
        (self.old / 'var/lib/dpkg/info').mkdir(parents=True)
        self.write(self.old, 'var/lib/dpkg/status', 'Package: base-files\nStatus: install ok installed\nVersion: 1\nArchitecture: arm64\n')
        self.write(self.old, 'var/lib/apt/extended_states', '')
        base.write(self.old)
        self.new = self.make_root('new')

    def update(self):
        old_etc = (self.old / base.ETC).read_bytes()
        changes = layer.delta(self.old, base.load(self.old / base.MANIFEST), set(), old_etc)
        for change in changes['etc']:
            layer.merge_etc(change, old_etc, self.old, self.new, [])
        return [change['path'] for change in changes['etc']]

    def test_an_update_from_an_image_that_had_it_does_not_bring_it_back(self):
        self.assertEqual(self.update(), [])
        cl.validate(self.new)

    def test_an_owner_who_removed_it_already_updates_cleanly(self):
        for name in SHIPPED:
            (self.old / name).unlink()
        self.assertEqual(self.update(), sorted(SHIPPED))
        cl.validate(self.new)

    def test_an_owners_own_console_setting_is_still_theirs(self):
        mine = '[Service]\nExecStart=\nExecStart=-/sbin/agetty --autologin wlanpi - $TERM\n'
        self.write(self.old, 'etc/systemd/system/getty@tty1.service.d/mine.conf', mine)
        self.assertIn('etc/systemd/system/getty@tty1.service.d/mine.conf', self.update())
        self.assertEqual((self.new / 'etc/systemd/system/getty@tty1.service.d/mine.conf').read_text(), mine)

if __name__ == '__main__':
    unittest.main()
