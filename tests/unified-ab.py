#!/usr/bin/env python3
"""Safety tests: rejection must happen before any inactive-partition write."""
import copy
import importlib.util
import hashlib
import json
import lzma
import os
from pathlib import Path
import subprocess
import struct
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

BASE = Path(__file__).resolve().parents[1] / 'packaging/unified'
sys.path.insert(0, str(BASE))
import contract
import layout

spec = importlib.util.spec_from_file_location('wc_ab', BASE / 'runtime/wc_ab.py')
ab = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ab)


class InactiveSlotReadiness(unittest.TestCase):
    def test_inactive_root_is_unreadable_while_slot_b_is_prepared_or_blank(self):
        with tempfile.TemporaryDirectory() as tmp:
            blank, root = Path(tmp) / 'blank', Path(tmp) / 'root'
            blank.write_bytes(bytes(4096))
            sb = bytearray(4096); struct.pack_into('<H', sb, 1024 + 0x38, 0xEF53); root.write_bytes(bytes(sb))
            state = dict(inactive_set='B', inactive_root=str(root))
            with patch.object(ab, 'slot_preparation_pending', return_value=True):
                self.assertFalse(ab.inactive_root_ready(state))
                self.assertTrue(ab.inactive_root_ready(dict(state, inactive_set='A')))
            with patch.object(ab, 'slot_preparation_pending', return_value=False):
                self.assertTrue(ab.inactive_root_ready(state))
                self.assertFalse(ab.inactive_root_ready(dict(state, inactive_root=str(blank))))
                self.assertFalse(ab.inactive_root_ready(dict(state, inactive_root=str(Path(tmp) / 'absent'))))


class UpdateOwnership(unittest.TestCase):
    def test_busy_capture_prevents_staging_before_any_write(self):
        with tempfile.NamedTemporaryFile() as lockfile:
            real_open = open
            def redirected(path, *args, **kwargs):
                return real_open(lockfile.name if path == '/run/lock/wc-ab.lock' else path, *args, **kwargs)
            with patch.object(ab.os, 'geteuid', return_value=0), \
                    patch.object(ab.sys, 'argv', ['update-alternate-partition', 'candidate.img.xz']), \
                    patch('builtins.open', side_effect=redirected), \
                    patch.object(ab.wc_resources, 'call', side_effect=ab.wc_resources.BusyError('Busy: capture')), \
                    patch.object(ab, 'stage') as stage:
                with self.assertRaisesRegex(ab.wc_resources.BusyError, 'capture'):
                    ab.main()
                stage.assert_not_called()


class RecoveryUpdateExclusion(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.anchor = Path(self.tmp.name).resolve() / 'transactions'
        self.anchor.mkdir(mode=0o700)
        self.job = self.anchor / ('a' * 32)
        self.job.mkdir(mode=0o700)
        self.state = self.job / 'state.json'
        self.restored = dict(schema=1, mode='read-only-backup', phase='restored',
                             prefix_bytes=48 * 1024**2,
                             prefix_sha256='b' * 64, backup_sha256='c' * 64)

    def write(self, value):
        self.state.write_text(json.dumps(value))
        self.state.chmod(0o600)

    def test_missing_empty_and_staging_only_do_not_block(self):
        ab.require_recovery_idle(self.anchor / 'missing')
        self.job.rmdir()
        ab.require_recovery_idle(self.anchor)
        (self.anchor.parent / 'staging').mkdir()
        (self.anchor.parent / 'staging' / ('a' * 32)).mkdir()
        ab.require_recovery_idle(self.anchor)

    def test_both_completed_backup_profiles_release_updates(self):
        for mode in ('read-only-backup', 'pi-read-only-backup'):
            with self.subTest(mode=mode):
                self.write(dict(self.restored, mode=mode))
                ab.require_recovery_idle(self.anchor)

    def test_every_unfinished_phase_blocks(self):
        for phase in ('backup_intent', 'replace_intent', 'prepared', 'boot_intent',
                      'armed', 'restore_intent', 'unknown'):
            with self.subTest(phase=phase):
                self.write(dict(self.restored, phase=phase))
                with self.assertRaisesRegex(ValueError, 'pending storage recovery'):
                    ab.require_recovery_idle(self.anchor)

    def test_incomplete_or_wrong_typed_completion_cannot_release_updates(self):
        for key in self.restored:
            for value in (None, True, [], 'invalid'):
                with self.subTest(key=key, value=value):
                    self.write(dict(self.restored, **{key: value}))
                    with self.assertRaises(ValueError):
                        ab.require_recovery_idle(self.anchor)
            incomplete = dict(self.restored)
            del incomplete[key]
            self.write(incomplete)
            with self.assertRaises(ValueError):
                ab.require_recovery_idle(self.anchor)

    def test_missing_linked_or_unprotected_state_blocks(self):
        with self.assertRaises(FileNotFoundError):
            ab.require_recovery_idle(self.anchor)
        self.write(self.restored)
        self.state.chmod(0o644)
        with self.assertRaises(ValueError):
            ab.require_recovery_idle(self.anchor)
        self.state.chmod(0o600)
        linked = self.job / 'linked'
        os.link(self.state, linked)
        with self.assertRaises(ValueError):
            ab.require_recovery_idle(self.anchor)
        self.state.unlink()
        self.state.symlink_to(linked)
        with self.assertRaises(OSError):
            ab.require_recovery_idle(self.anchor)

    def test_duplicate_and_oversized_records_block(self):
        self.write(self.restored)
        self.state.write_text(self.state.read_text()[:-1] + ', "phase": "restored"}')
        with self.assertRaisesRegex(ValueError, 'Duplicate'):
            ab.require_recovery_idle(self.anchor)
        self.state.write_bytes(b' ' * (1024**2 + 1))
        with self.assertRaisesRegex(ValueError, 'record size'):
            ab.require_recovery_idle(self.anchor)

    def test_unexpected_entries_and_unsafe_directories_block(self):
        self.write(self.restored)
        self.job.chmod(0o755)
        with self.assertRaises(ValueError):
            ab.require_recovery_idle(self.anchor)
        self.job.chmod(0o700)
        (self.anchor / 'unexpected').touch()
        with self.assertRaisesRegex(ValueError, 'unexpected recovery entry'):
            ab.require_recovery_idle(self.anchor)

    def test_guard_precedes_boot_inspection_and_mutation_for_all_update_actions(self):
        for action, args in ((ab.stage, ('candidate.img.xz',)), (ab.trial, ()), (ab.commit, ())):
            with self.subTest(action=action.__name__), \
                    patch.object(ab, 'require_recovery_idle', side_effect=ValueError('pending recovery')), \
                    patch.object(ab, 'boot_state') as boot, \
                    patch.object(ab, 'run') as run, \
                    patch.object(ab, 'atomic') as atomic, \
                    patch.object(ab, 'copy_partition') as copy_partition:
                with self.assertRaisesRegex(ValueError, 'pending recovery'):
                    action(*args)
                for call in (boot, run, atomic, copy_partition):
                    call.assert_not_called()


class PiRebootMode(unittest.TestCase):
    def test_missing_or_wrong_firmware_mode_refuses_trial(self):
        with tempfile.TemporaryDirectory() as tmp:
            tree = Path(tmp)
            with self.assertRaises(ValueError):
                ab.pi_reboot_mode(tree)
            (tree / '__symbols__').mkdir()
            (tree / '__symbols__/firmware').write_bytes(b'/firmware\0')
            (tree / 'firmware').mkdir()
            (tree / 'firmware/compatible').write_bytes(b'raspberrypi,bcm2835-firmware\0')
            mode = tree / 'firmware/mode-tryboot'
            mode.write_bytes(bytes(4))
            with self.assertRaises(ValueError):
                ab.pi_reboot_mode(tree)
            mode.write_bytes(bytes([0, 0, 0, 1]))
            firmware = tree / 'chosen/bootloader'
            firmware.mkdir(parents=True)
            stamp = firmware / 'build-timestamp'
            stamp.write_bytes((1672531200).to_bytes(4, 'big'))
            self.assertEqual(ab.pi_reboot_mode(tree), 'tryboot')
            (firmware / 'version').write_bytes(ab.wc_eeprom_probe.PROMOTED_AB_VERSION.encode() + b'\0')
            (firmware / 'capabilities').write_bytes((127).to_bytes(4, 'big'))
            stamp.write_bytes(ab.wc_eeprom_probe.PROMOTED_AB_TIMESTAMP.to_bytes(4, 'big'))
            self.assertEqual(ab.pi_reboot_mode(tree), 'tryboot')
            (firmware / 'version').write_bytes(b'other-revision\0')
            with self.assertRaisesRegex(ValueError, 'EEPROM'):
                ab.pi_reboot_mode(tree)
            (firmware / 'version').write_bytes(ab.wc_eeprom_probe.PROMOTED_AB_VERSION.encode() + b'\0')
            stamp.write_bytes((1613481816).to_bytes(4, 'big'))
            with self.assertRaisesRegex(ValueError, 'EEPROM'):
                ab.pi_reboot_mode(tree)
            stamp.write_bytes((1672531200).to_bytes(4, 'big'))
            (tree / 'firmware/compatible').write_bytes(b'other-board\0')
            with self.assertRaises(ValueError):
                ab.pi_reboot_mode(tree)


class LayoutContract(unittest.TestCase):
    def setUp(self):
        self.disk = '/dev/mmcblk0'
        self.table = dict(partitiontable=dict(label='dos', sectorsize=512, id='0x' + contract.DISK_ID,
            partitions=[dict(node=f'{self.disk}p{p.number}', start=p.start // 512,
                             size=p.size // 512, type=p.type) for p in layout.partitions()]))

    def test_factory_and_grown_media(self):
        self.assertTrue(contract.validate_partition_table(self.table, self.disk))
        for i in (3, 6):
            self.table['partitiontable']['partitions'][i]['size'] += 2048
        self.assertTrue(contract.validate_partition_table(self.table, self.disk))

    def test_wrong_root_geometry_and_device_fail(self):
        for key, value in [('node', '/dev/sda5'), ('start', 1), ('size', 1), ('type', 'c')]:
            table = copy.deepcopy(self.table)
            table['partitiontable']['partitions'][4][key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                contract.validate_partition_table(table, self.disk)

    def test_data_cannot_extend_outside_container(self):
        self.table['partitiontable']['partitions'][-1]['size'] += 2048
        with self.assertRaises(ValueError):
            contract.validate_partition_table(self.table, self.disk)


class UfsLayoutContract(unittest.TestCase):
    """The Cubie A7Z UFS: the same byte geometry in 4 KiB units, /dev/sdaN names."""
    def table(self, disk='/dev/sda', sector=4096):
        return dict(partitiontable=dict(label='dos', sectorsize=sector, id='0x' + contract.DISK_ID,
            partitions=[dict(node=layout.partition_node(disk, p.number), start=p.start // sector,
                             size=p.size // sector, type=p.type) for p in layout.partitions()]))

    def test_4k_table_requires_the_boards_sector_size(self):
        self.assertTrue(contract.validate_partition_table(self.table(), '/dev/sda', sector=4096))
        with self.assertRaises(ValueError):  # a 512-byte board never accepts it
            contract.validate_partition_table(self.table(), '/dev/sda')
        with self.assertRaises(ValueError):
            contract.validate_partition_table(self.table(sector=512), '/dev/sda', sector=4096)
        with self.assertRaises(ValueError):
            contract.validate_partition_table(self.table(), '/dev/sda', sector=2048)

    def test_partition_names(self):
        self.assertEqual(layout.partition_node('/dev/sda', 5), '/dev/sda5')
        self.assertEqual(layout.partition_node('/dev/mmcblk0', 5), '/dev/mmcblk0p5')
        wrong = self.table()
        wrong['partitiontable']['partitions'][4]['node'] = '/dev/sdap5'
        with self.assertRaises(ValueError):
            contract.validate_partition_table(wrong, '/dev/sda', sector=4096)

    def test_sfdisk_input_in_4k_units(self):
        text = layout.sfdisk(contract.DISK_ID, sector=4096)
        self.assertIn('sector-size: 4096\n', text)
        self.assertIn('start=8192, size=4096, type=0e', text)        # CONFIGFS at 32 MiB
        self.assertIn('start=12288, size=131072, type=0c, bootable', text)
        with self.assertRaises(ValueError):
            layout.sfdisk(contract.DISK_ID, sector=1024)

    def test_device_state_on_the_a7z(self):
        mounts = {'/': '/dev/sda5', '/boot/firmware': '/dev/sda2', '/data': '/dev/sda7'}
        def fake(*args):
            if args[0] == 'findmnt':
                return mounts[args[-1]]
            if args[:2] == ('sfdisk', '--json'):
                import json
                return json.dumps(self.table())
            raise AssertionError(args)
        with tempfile.TemporaryDirectory() as tmp:
            abi = Path(tmp) / 'abi'
            abi.write_text(contract.BOOT_ABI + '\n')
            real = Path
            with patch.object(ab, 'board', return_value='radxa-cubie-a7z'), \
                    patch.object(ab, 'output', side_effect=fake), \
                    patch.object(ab.os.path, 'realpath', side_effect=lambda x: x), \
                    patch.object(ab, 'Path', side_effect=lambda x: real(abi) if x == '/etc/wc-bootloader-abi' else real(x)):
                state = ab.device_state()
                self.assertEqual((state['disk'], state['sector'], state['inactive_root'], state['inactive_boot']),
                                 ('/dev/sda', 4096, '/dev/sda6', '/dev/sda3'))
                # The same UFS root on any other board is refused before any table read.
                with patch.object(ab, 'board', return_value='nanopi-zero2'), self.assertRaises(ValueError):
                    ab.device_state()
                # ProtectSystem=full (wc-update.service) lists /boot/firmware twice, the
                # second a read-only rebind of the same device: still one boot slot.
                mounts['/boot/firmware'] = '/dev/sda2\n/dev/sda2'
                self.assertEqual(ab.device_state()['active_set'], 'A')
                # Two different devices there are still mixed slots.
                mounts['/boot/firmware'] = '/dev/sda2\n/dev/sda3'
                with self.assertRaisesRegex(ValueError, 'mixed root and boot slots'):
                    ab.device_state()
                mounts['/boot/firmware'] = ''
                with self.assertRaisesRegex(ValueError, 'mixed root and boot slots'):
                    ab.device_state()


class UfsBootInstall(unittest.TestCase):
    def install(self, populate, sector=4096):
        from contextlib import contextmanager
        calls = []
        with tempfile.TemporaryDirectory() as tmp:
            source, target = Path(tmp) / 'ota-fat', Path(tmp) / 'slot'
            source.mkdir(); target.mkdir()
            populate(source)
            @contextmanager
            def fake_mount(device, filesystem, writable=False):
                calls.append(('mount', device, writable))
                yield source if device == '/dev/loop7' else target
            with patch.object(ab, 'mounted', side_effect=fake_mount), \
                    patch.object(ab, 'run', side_effect=lambda *a, **k: calls.append(a)), \
                    patch.object(ab, 'output', side_effect=lambda *a: str(layout.BOOT_BYTES) if a[0] == 'blockdev' else '/dev/loop7'), \
                    patch.object(ab, 'copy_partition') as raw:
                ab.install_boot(Path(tmp) / 'boot.fat', '/dev/sda3', sector, 'BOOT2FS')
            return calls, raw, {p.relative_to(target).as_posix(): p.read_bytes() for p in target.rglob('*') if p.is_file()}

    def test_4k_disk_gets_a_4k_fat_with_the_same_files(self):
        def populate(root):
            (root / 'Image').write_bytes(b'kernel')
            (root / 'overlays').mkdir()
            (root / 'overlays/x.dtbo').write_bytes(b'overlay')
        calls, raw, files = self.install(populate)
        raw.assert_not_called()
        self.assertIn(('mkfs.vfat', '-F', '32', '-S', '4096', '-s', '1', '-n', 'BOOT2FS', '/dev/sda3'), calls)
        self.assertEqual(files, {'Image': b'kernel', 'overlays/x.dtbo': b'overlay'})
        self.assertIn(('mount', '/dev/sda3', True), calls)
        self.assertIn(('losetup', '-d', '/dev/loop7'), calls)

    def test_512_byte_disk_keeps_the_byte_copy(self):
        calls, raw, files = self.install(lambda root: None, sector=512)
        raw.assert_called_once()
        self.assertFalse(any(c[0] == 'mkfs.vfat' for c in calls))

    def test_special_files_are_refused(self):
        def populate(root):
            (root / 'link').symlink_to('/etc/passwd')
        with self.assertRaisesRegex(ValueError, 'special file'):
            self.install(populate)


class StageSafety(unittest.TestCase):
    def test_old_eeprom_rejected_before_artifact_access(self):
        with patch.object(ab, 'boot_state', return_value=dict(ab=False, ab_reason='Pi EEPROM too old')), patch.object(ab, 'copy_partition') as write:
            with self.assertRaisesRegex(ValueError, 'EEPROM'):
                ab.stage('/missing/not-accessed.img.xz')
            write.assert_not_called()

    def test_signature_failure_never_opens_partitions_for_writing(self):
        with tempfile.TemporaryDirectory() as tmp:
            artifact = Path(tmp) / 'upload.img.xz'
            artifact.write_bytes(b'not a signed image')
            Path(str(artifact) + '.sig').write_bytes(b'bad signature')
            state = dict(active_set='A', default_set='A', is_tryboot=False,
                         inactive_root='/dev/mmcblk0p6', inactive_boot='/dev/mmcblk0p3')
            with patch.object(ab, 'STATE', Path(tmp)), patch.object(ab, 'boot_state', return_value=state), \
                 patch.object(ab.shutil, 'disk_usage', return_value=SimpleNamespace(free=20 * 1024**3)), \
                 patch.object(ab.subprocess, 'run', return_value=SimpleNamespace(returncode=1, stdout='')), \
                 patch.object(ab, 'run', side_effect=subprocess.CalledProcessError(5, 'verifier')), \
                 patch.object(ab, 'copy_partition') as write, patch.object(ab, 'write_ota_root') as root_write:
                with self.assertRaises(subprocess.CalledProcessError):
                    ab.stage(artifact)
                write.assert_not_called()
                root_write.assert_not_called()

    def test_active_trial_rejected_before_artifact_access(self):
        state = dict(active_set='B', default_set='A', is_tryboot=True)
        with patch.object(ab, 'boot_state', return_value=state), patch.object(ab, 'copy_partition') as write:
            with self.assertRaisesRegex(ValueError, 'current trial'):
                ab.stage('/does-not-exist')
            write.assert_not_called()

    def test_an_uncommitted_trial_still_refuses_the_next_trial(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(ab, 'STAGED', Path(tmp)/'staged.json'), \
             patch.object(ab.wc_eeprom_guard, 'require_clear'), \
             patch.object(ab, 'boot_state', return_value=dict(ab=True, active_set='B', default_set='A', is_tryboot=True,
                                                             inactive_set='A', board='pi5')):
            (Path(tmp)/'staged.json').write_text('{}')
            with self.assertRaisesRegex(ValueError, 'a trial is already active'):
                ab.trial(check=True)

    def test_a_trial_committed_this_boot_does_not_block_the_next_update(self):
        # An update was committed during its trial boot, and the sensor was not restarted. On a Pi the tryboot flag describes this boot only, so
        # it stays set after the commit; active == default is what says committed.
        committed = dict(ab=True, active_set='A', default_set='A', is_tryboot=True, inactive_set='B', board='pi5',
                         inactive_root='/dev/mmcblk0p6', inactive_boot='/dev/mmcblk0p3')
        with patch.object(ab.wc_eeprom_guard, 'require_clear'), patch.object(ab, 'boot_state', return_value=committed), \
             patch.object(ab, 'copy_partition') as write:
            with self.assertRaises(FileNotFoundError):        # past the trial gate, at the artifact
                ab.stage('/does-not-exist')
            write.assert_not_called()
        with tempfile.TemporaryDirectory() as tmp, patch.object(ab, 'STAGED', Path(tmp)/'staged.json'), \
             patch.object(ab.wc_eeprom_guard, 'require_clear'), patch.object(ab, 'boot_state', return_value=committed):
            (Path(tmp)/'staged.json').write_text('{"target": "A", "board": "pi5"}')
            with self.assertRaisesRegex(ValueError, 'staged update does not match'):   # past the trial gate
                ab.trial(check=True)

    def test_private_snapshot_is_unchanged_when_upload_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            source, target = Path(tmp) / 'upload', Path(tmp) / 'snapshot'
            source.write_bytes(b'original')
            ab.private_copy(source, target, 100)
            source.write_bytes(b'changed')
            self.assertEqual(target.read_bytes(), b'original')
            with self.assertRaises(ValueError):
                ab.private_copy(source, Path(tmp) / 'too-small', 2)


class WhatAKilledStageLeaves(unittest.TestCase):
    """Each stage that was killed or lost power left its copies on /data: 1.5 GB, for ever."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name)
        self.left = self.state / '.ota-abc'
        self.left.mkdir()
        (self.left / 'boot.fat').write_bytes(b'x')
        (self.left / 'candidate.img.xz').write_bytes(b'x')
        (self.state / 'ab-staged.json').write_text('{}')
        self.commands = []

    def clear(self, mounts):
        def listing(command, **_options):
            command = [str(word) for word in command]
            if command[0] == 'findmnt':
                return SimpleNamespace(returncode=0, stdout=mounts.get(command[3], ''))
            return SimpleNamespace(returncode=0, stdout='/dev/loop7\n' if command[-1].endswith('boot.fat') else '')
        real = os.rmdir

        def rmdir(path, **options):
            return self.commands.append(['rmdir', path]) if str(path).startswith('/run/') else real(path, **options)
        with patch.object(ab, 'STATE', self.state), patch.object(ab.subprocess, 'run', side_effect=listing), \
                patch.object(ab, 'run', side_effect=lambda *words: self.commands.append([str(w) for w in words])), \
                patch.object(ab.os, 'rmdir', side_effect=rmdir):
            ab.clear_leftovers(('/dev/mmcblk0p6', '/dev/mmcblk0p3'))

    def test_the_next_stage_removes_them(self):
        self.clear({'/dev/mmcblk0p6': '/run/wc-ab-1x\n'})
        self.assertEqual(self.commands, [['umount', '-R', '/run/wc-ab-1x'], ['rmdir', '/run/wc-ab-1x'],
                                         ['losetup', '-d', '/dev/loop7']])
        self.assertEqual([p.name for p in self.state.iterdir()], ['ab-staged.json'])

    def test_a_slot_that_someone_else_mounted_is_refused_and_left(self):
        for point in ('/mnt\n', '/run/wc-ab-1x/data\n'):
            with self.assertRaisesRegex(ValueError, 'already mounted'):
                self.clear({'/dev/mmcblk0p3': point})
        self.assertEqual(self.commands, [])

    def test_the_service_can_ask_for_it_but_not_beside_a_running_stage(self):
        real = open
        with patch.object(ab, 'clear_leftovers') as clear, patch.object(ab.os, 'geteuid', return_value=0), \
                patch.object(ab.signal, 'signal'), patch.object(ab.sys, 'argv', ['update-alternate-partition', '--clean']), \
                patch('builtins.open', side_effect=lambda path, *a, **k: real(
                    self.state / 'lock' if str(path).startswith('/run/lock') else path, *a, **k)):
            ab.main()
            clear.assert_called_once_with(())
            with real(self.state / 'lock', 'a') as held:
                ab.fcntl.flock(held, ab.fcntl.LOCK_EX)
                with patch.object(ab, 'slot_preparation_pending', return_value=False), \
                        self.assertRaisesRegex(ValueError, 'still working on this sensor'):
                    ab.main()
            clear.assert_called_once()

    def test_a_failed_tool_is_one_readable_line(self):
        command = ['chroot', Path('/run/wc-ab-1'), '/usr/bin/env', 'apt-get', 'install']
        for said in ('Reading package lists...\nE: You do not have enough free space.\n', None):
            error = subprocess.CalledProcessError(100, command, stderr=said)
            self.assertEqual(ab.reason(error), 'chroot failed (exit 100)' +
                             (': E: You do not have enough free space.' if said else ''))
        self.assertEqual(ab.reason(ValueError('no space')), 'no space')

    def test_an_update_waits_for_the_first_start_to_prepare_the_other_slot(self):
        with open(self.state / 'lock', 'a') as held, open(self.state / 'lock', 'a') as lock:
            ab.fcntl.flock(held, ab.fcntl.LOCK_EX)
            pauses = []

            def pause():
                pauses.append(1)
                if len(pauses) == 3:
                    ab.fcntl.flock(held, ab.fcntl.LOCK_UN)
            with patch.object(ab, 'slot_preparation_pending', return_value=True):
                ab.lock_slots(lock, wait=60, pause=pause)
            self.assertEqual(len(pauses), 3)
            ab.fcntl.flock(lock, ab.fcntl.LOCK_UN)
            ab.fcntl.flock(held, ab.fcntl.LOCK_EX)
            # Another update is not waited for, and neither is anything without a limit.
            for pending, wait in ((False, 60), (True, 0)):
                with patch.object(ab, 'slot_preparation_pending', return_value=pending), \
                        self.assertRaisesRegex(ValueError, 'try again'):
                    ab.lock_slots(lock, wait=wait, pause=pause)

    def test_a_stopped_stage_cleans_up_on_its_way_out(self):
        # systemctl stop and wc-update's time limit both send SIGTERM; Python then stops without a `finally`.
        program = '''
import sys, tempfile, time, contextlib
from unittest.mock import patch
sys.path[:0] = %r
sys.argv = ['/x/update-alternate-partition', 'artifact']
import wc_ab
def stage(_artifact):
    with tempfile.TemporaryDirectory(prefix='.ota-', dir=%r):
        print('staging', flush=True)
        for _ in range(600):      # short ones: a signal that comes just before a sleep is seen only after it
            time.sleep(.05)
real = open
with patch.object(wc_ab, 'stage', stage), patch.object(wc_ab, 'reserve_maintenance'), \\
        patch.object(wc_ab.os, 'geteuid', return_value=0), \\
        patch('builtins.open', lambda path, *a, **k: real(%r if str(path).startswith('/run/lock') else path, *a, **k)):
    wc_ab.main()
''' % ([str(BASE), str(BASE / 'runtime')], str(self.state), str(self.state / 'lock'))
        process = subprocess.Popen([sys.executable, '-c', program], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.addCleanup(process.stdout.close)
        self.assertEqual(process.stdout.readline(), b'staging\n')
        self.assertEqual(len(list(self.state.glob('.ota-*'))), 2)
        process.terminate()
        self.assertNotEqual(process.wait(20), 0)
        self.assertEqual([p.name for p in self.state.glob('.ota-*')], ['.ota-abc'])


class PartitionReadback(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.directory = Path(self.tmp.name)
        self.target = self.directory / 'inactive'
        self.payload = b'new signed contents'.ljust(4096, b'\0')
        self.target.write_bytes(b'old'.ljust(len(self.payload), b'\0'))
        self.events = []
        self.real_fsync = ab.os.fsync

    def fsync(self, fd):
        self.events.append('fsync')
        return self.real_fsync(fd)

    def flush(self, *args, **kwargs):
        self.assertEqual(args, ('blockdev', '--flushbufs', self.target))
        self.assertEqual(self.events, ['fsync'])
        self.events.append('flush')

    def root_write(self, flush):
        artifact = self.directory / 'ota.xz'
        artifact.write_bytes(lzma.compress(b'h' * 1024 + self.payload))
        with patch.object(layout, 'RESERVED', 512), patch.object(layout, 'BOOT_BYTES', 512), \
             patch.object(layout, 'ROOT_BYTES', len(self.payload)), \
             patch.object(layout, 'validate_root_size'), \
             patch.object(ab, 'output', return_value=str(len(self.payload))), \
             patch.object(ab.os, 'fsync', side_effect=self.fsync), \
             patch.object(ab, 'run', side_effect=flush):
            ab.write_ota_root(artifact, self.target, hashlib.sha256(self.payload).hexdigest())

    def boot_write(self, flush):
        image = self.directory / 'boot.fat'
        image.write_bytes(b'prefix' + self.payload)
        with patch.object(ab, 'output', return_value=str(len(self.payload))), \
             patch.object(ab.os, 'fsync', side_effect=self.fsync), \
             patch.object(ab, 'run', side_effect=flush):
            ab.copy_partition(image, 6, len(self.payload), self.target)

    def test_root_readback_exposes_corruption_after_cache_flush(self):
        # Model a device error hidden by cached writes: it becomes visible
        # when the block cache is invalidated, before the caller hashes it.
        def reveal_corruption(*args, **kwargs):
            self.flush(*args, **kwargs)
            self.target.write_bytes(b'!' + self.payload[1:])
        self.root_write(reveal_corruption)
        self.assertNotEqual(ab.partition_digest(self.target, len(self.payload)),
                            hashlib.sha256(self.payload).hexdigest())
        self.assertEqual(self.events, ['fsync', 'flush'])

    def test_boot_write_flushes_before_filesystem_verification(self):
        self.boot_write(self.flush)
        self.assertEqual(self.target.read_bytes(), self.payload)
        self.assertEqual(self.events, ['fsync', 'flush'])

    def test_failed_root_flush_is_not_treated_as_verified(self):
        def fail(*args, **kwargs):
            self.flush(*args, **kwargs)
            raise subprocess.CalledProcessError(1, 'blockdev')
        with self.assertRaises(subprocess.CalledProcessError):
            self.root_write(fail)

    def test_failed_boot_flush_is_not_treated_as_verified(self):
        def fail(*args, **kwargs):
            self.flush(*args, **kwargs)
            raise subprocess.CalledProcessError(1, 'blockdev')
        with self.assertRaises(subprocess.CalledProcessError):
            self.boot_write(fail)


class StreamingValidation(unittest.TestCase):
    def setUp(self):
        self.header = bytearray(512)
        self.header[440:444] = int(contract.DISK_ID, 16).to_bytes(4, 'little')
        self.header[510:] = b'\x55\xaa'
        for index, kind, start, count in [(0, 0x0c, 1, 1), (1, 0x83, 2, 8)]:
            pos = 446 + index * 16
            self.header[pos + 4] = kind
            self.header[pos + 8:pos + 16] = struct.pack('<II', start, count)
        self.boot = b'b' * 512
        self.root = b'r' * 4096

    def inspect(self, payload):
        with tempfile.TemporaryDirectory() as tmp, \
             patch.object(layout, 'RESERVED', 512), patch.object(layout, 'BOOT_BYTES', 512), \
             patch.object(layout, 'ROOT_BYTES', 4096):
            artifact, boot = Path(tmp) / 'ota.xz', Path(tmp) / 'boot.fat'
            artifact.write_bytes(lzma.compress(payload))
            digest = ab.inspect_ota(artifact, boot)
            return digest, boot.read_bytes(), sorted(p.name for p in Path(tmp).iterdir())

    def test_full_stream_validated_without_unpacking_root_to_storage(self):
        digest, boot, files = self.inspect(self.header + self.boot + self.root)
        self.assertEqual(digest, hashlib.sha256(self.root).hexdigest())
        self.assertEqual(boot, self.boot)
        self.assertEqual(files, ['boot.fat', 'ota.xz'])

    def test_truncated_and_oversized_streams_rejected(self):
        payload = self.header + self.boot + self.root
        for bad in (payload[:-1], payload + b'extra'):
            with self.assertRaises(ValueError):
                self.inspect(bad)

    def test_misleading_mbr_rejected(self):
        for offset in (440, 450, 454, 466, 478, 510):
            bad = self.header.copy()
            bad[offset] ^= 0xff
            with self.subTest(offset=offset), self.assertRaises(ValueError):
                self.inspect(bad + self.boot + self.root)


class SlotNaming(unittest.TestCase):
    @unittest.skipUnless(all(__import__('shutil').which(t) for t in ('mke2fs', 'tune2fs', 'e2fsck')), 'needs e2fsprogs')
    def test_staged_root_takes_its_slot_uuid_only_once(self):
        with tempfile.TemporaryDirectory() as folder:
            image = Path(folder) / 'root.img'
            subprocess.run(['mke2fs', '-q', '-F', '-t', 'ext4', '-b', '4096', '-O', 'metadata_csum', '-L', 'WCROOT',
                            '-U', ab.ROOT_UUIDS['A'], str(image), '65536k'], check=True, capture_output=True)
            uuid = lambda: ab._superblock_uuid(ab._root_superblock(image))
            self.assertEqual(uuid(), ab.ROOT_UUIDS['A'])
            ab.name_root(str(image), 'A')  # already right: nothing is written
            self.assertEqual(uuid(), ab.ROOT_UUIDS['A'])
            ab.name_root(str(image), 'B')
            self.assertEqual(uuid(), ab.ROOT_UUIDS['B'])
            sb = ab._root_superblock(image)
            self.assertTrue(int.from_bytes(sb[96:100], 'little') & 0x2000, 'metadata_csum_seed not set')
            before = image.read_bytes()
            with patch.object(ab, 'run', side_effect=AssertionError('rewrote a named root')):
                ab.name_root(str(image), 'B')
            self.assertEqual(before, image.read_bytes())
            with self.assertRaises(KeyError):
                ab.name_root(str(image), 'C')


if __name__ == '__main__':
    unittest.main()
