#!/usr/bin/env python3
"""Slot B preparation after a fresh-image/v4 first boot (wc_slot_prepare), no devices.

The copy runs over a shifted, overlapping range of one card. These tests drive
it on a regular file, cut it at checkpoints, resume it, and prove the order is
what makes it safe: the same copy in ascending order corrupts the result.
"""
import hashlib
import json
import os
from pathlib import Path
import random
import sys
import tempfile
import unittest
from unittest.mock import patch

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE / 'packaging/unified'))
sys.path.insert(0, str(BASE / 'packaging/unified/runtime'))
import wc_slot_prepare as prep  # noqa: E402
import wc_first_boot  # noqa: E402

MIB = 1024**2
DUMPE2FS = """Filesystem volume name:   WCROOT
Group 0: (Blocks 0-32767) csum 0xbbd4 [ITABLE_ZEROED]
  Primary superblock at 0, Group descriptors at 1-1
  Free blocks: 
Group 1: (Blocks 32768-65535) csum 0xe0fb [ITABLE_ZEROED]
  Free blocks: 40000-40009, 50000, 60000-65535
Group 2: (Blocks 65536-98303) csum 0x0c01 [INODE_UNINIT, BLOCK_UNINIT, ITABLE_ZEROED]
  Free blocks: 65536-98303
Group 3: (Blocks 98304-131071) [ITABLE_ZEROED]
  Free blocks: 98304-99999
"""


class Cut(Exception):
    pass


class SlotPrepareTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def test_used_extents_are_every_block_not_listed_free(self):
        extents = prep.used_extents(DUMPE2FS, 4096)
        self.assertEqual(extents, [(0, (40000) * 4096), (40010 * 4096, (50000 - 40010) * 4096),
                                   (50001 * 4096, (60000 - 50001) * 4096), (100000 * 4096, (131072 - 100000) * 4096)])
        with self.assertRaises(ValueError):
            prep.used_extents(DUMPE2FS.replace('40000-40009', '20000-40009'), 4096)

    def layout(self, size, shift, seed=1):
        """A card file: source at 8 MiB, target `shift` later, overlapping."""
        rng = random.Random(seed)
        source = rng.randbytes(size)
        card = self.dir / 'card.img'
        with card.open('wb') as stream:
            stream.truncate(8 * MIB + shift + size + MIB)
            stream.seek(8 * MIB)
            stream.write(source)
        extents = [(0, size // 4), (size // 2, size // 4), (size - size // 8, size // 8)]
        return card, source, extents

    def copy(self, card, extents, shift, size, *, cursor=None, cut_at=None, order=prep.copy_descending):
        saved = self.saved = []

        def checkpoint(value):
            if cut_at is not None and len(saved) == cut_at:
                raise Cut()
            saved.append(value)
        with card.open('r+b') as stream:
            source = os.open(card, os.O_RDONLY)
            target = os.open(card, os.O_RDWR)
            try:
                os.lseek(target, 0, 0)
                # The target "partition" starts shift bytes after the source.
                order(source, 8 * MIB, Offset(target, 8 * MIB + shift), extents,
                      size if cursor is None else cursor, checkpoint, chunk=MIB)
            finally:
                os.close(source)
                os.close(target)
        return saved

    def expect(self, card, source, extents, shift):
        data = card.read_bytes()
        for start, count in extents:
            self.assertEqual(data[8 * MIB + shift + start:8 * MIB + shift + start + count], source[start:start + count])

    def test_descending_copy_survives_the_overlap(self):
        size, shift = 32 * MIB, 3 * MIB
        card, source, extents = self.layout(size, shift)
        with patch.object(prep, 'CHECKPOINT', MIB):
            self.copy(card, extents, shift, size)
        self.expect(card, source, extents, shift)

    def test_ascending_copy_of_the_same_overlap_corrupts_it(self):
        """Calibration: the order, not luck, is what keeps the source intact."""
        size, shift = 32 * MIB, 3 * MIB
        card, source, extents = self.layout(size, shift)

        def ascending(src, offset, dst, extents, cursor, checkpoint, chunk):
            for start, count in extents:
                for low in range(start, start + count, chunk):
                    data = os.pread(src, min(chunk, start + count - low), offset + low)
                    os.pwrite(dst, data, low)
        self.copy(card, extents, shift, size, order=ascending)
        with self.assertRaises(AssertionError):
            self.expect(card, source, extents, shift)

    def test_cut_at_every_checkpoint_resumes_from_the_saved_cursor(self):
        size, shift = 32 * MIB, 3 * MIB
        for cut in range(0, 21, 2):
            with self.subTest(cut=cut), patch.object(prep, 'CHECKPOINT', MIB):
                card, source, extents = self.layout(size, shift, seed=cut)
                with self.assertRaises(Cut):
                    self.copy(card, extents, shift, size, cut_at=cut)
                # Resume from the last durable cursor, as wc-prepare-slot does.
                cursor = self.saved[-1] if self.saved else size
                self.copy(card, extents, shift, size, cursor=cursor)
                self.expect(card, source, extents, shift)

    def test_restarting_from_the_top_after_a_cut_would_corrupt(self):
        """Calibration for the durable cursor: the resume point is load-bearing."""
        size, shift = 32 * MIB, 3 * MIB
        with patch.object(prep, 'CHECKPOINT', MIB):
            card, source, extents = self.layout(size, shift, seed=9)
            with self.assertRaises(Cut):
                self.copy(card, extents, shift, size, cut_at=20)
            self.copy(card, extents, shift, size)  # ignores the saved cursor
            with self.assertRaises(AssertionError):
                self.expect(card, source, extents, shift)

    def record(self, **change):
        factory = prep.layout.partitions()[5]
        value = dict(schema=1, protocol='fresh-image/v4', status='FRESH_IMAGE_PROVISIONED', disk='/dev/mmcblk0',
                     board='nanopi-zero2', root_bytes=8 * 1024**3, slot_b_sha256='b' * 64,
                     slot_b_source=[factory.start, factory.size], first_boot_seconds=41.0)
        value.update(change)
        path = self.dir / 'transaction.json'
        path.write_text(json.dumps(value))
        return path

    def test_pending_holds_root_growth_until_b_is_copied(self):
        record, states = self.record(), self.dir / 'state'
        self.assertFalse(prep.pending(self.dir / 'absent.json', states))  # not a v4 unit
        self.assertTrue(prep.pending(record, states))  # v4, nothing copied yet
        for phase, waiting in (('copying', True), ('copied', True), ('verified', True), ('prepared', False), ('done', False),
                               ('failed', False), ('superseded', False)):
            prep.save(dict(phase=phase), states)
            self.assertEqual(prep.pending(record, states), waiting, phase)
        self.assertTrue((states / 'done').exists())
        bad = self.record(slot_b_source=[0, 1])
        self.assertTrue(prep.pending(bad, self.dir / 'other'))  # unreadable record: never grow A

    def test_an_update_supersedes_a_pending_copy(self):
        record, states = self.record(), self.dir / 'state'
        prep.save(dict(phase='copying', cursor=123), states)
        prep.supersede(record, states)
        self.assertEqual(prep.state(states)['phase'], 'superseded')
        prep.save(dict(phase='done'), states)
        prep.supersede(record, states)
        self.assertEqual(prep.state(states)['phase'], 'done')

    def test_a_power_cut_while_b_is_grown_resumes_after_the_digest_check(self):
        import types
        layout, states = prep.layout, self.dir / 'state'
        record = json.loads(self.record().read_text())
        disk = self.dir / 'disk'
        with open(disk, 'wb') as card:                              # root A as the factory made it, on a sparse card
            sb = bytearray(1024)
            sb[4:8] = (layout.ROOT_BYTES // 4096).to_bytes(4, 'little')
            sb[24:28] = (2).to_bytes(4, 'little')
            sb[0x38:0x3a] = b'\x53\xef'
            card.seek(layout.partitions(record['root_bytes'])[4].start + 1024)
            card.write(sb)
        prep._atomic(states / 'extents.json', '[]\n')
        prep.save(dict(phase='copied', cursor=0, extents_sha256=hashlib.sha256(b'[]\n').hexdigest()), states)
        b, done = dict(grown=False), []

        def grow_root(device):
            b['grown'] = True                                       # from here on B is not what was signed
            done.append('grow')
            if len(done) == 1:
                raise Cut()
        ab = types.SimpleNamespace(grow_root=grow_root, name_root=lambda device, slot: done.append('name'))
        run = lambda: prep.prepare(record, dict(disk=str(disk), active_set='A'), directory=states, ab=ab,
                                   run=lambda *a, **k: None, log=lambda text: None)
        with patch.object(prep, 'filesystem_sha256', side_effect=lambda *_: 'grown' if b['grown'] else 'b' * 64), \
                patch.object(prep, 'grow_active', side_effect=lambda *_: done.append('grow A')):
            with self.assertRaises(Cut):
                run()
            self.assertEqual(run()['phase'], 'done')
        self.assertEqual(done, ['grow', 'grow', 'name', 'grow A'])
        prep.save(dict(phase='verified'), states)
        shown = wc_first_boot.status(self.dir / 'none', self.dir / 'transaction.json', states / 'state.json', self.dir / 'none')
        self.assertEqual(shown['slot_b']['phase'], 'copied')        # the apps know no other word for it

    def test_the_copy_waits_until_the_owner_can_reach_the_sensor(self):
        # A Pi's first start in a virtual machine had no web page after nine minutes with the copy beside it.
        unit = (BASE / 'packaging/unified/runtime/wc-prepare-slot.service').read_text()
        after = {name for line in unit.splitlines() if line.startswith('After=') for name in line[6:].split()}
        self.assertLessEqual({'wc-portal.service', 'nginx.service', 'ssh.service', 'wc-package-storage.service'}, after)

    def test_first_boot_status_for_the_app(self):
        status = self.dir / 'status.json'
        status.write_text(json.dumps(dict(schema=1, operation='fresh-sizing', state='ready', phase='ready', elapsed_seconds=38.2,
                                          board='nanopi-zero2', steps=[dict(step=1, title='Checking the card', at_seconds=0.4)],
                                          result=dict(status='FRESH_IMAGE_PROVISIONED'))))
        record, states = self.record(), self.dir / 'state'
        value = wc_first_boot.status(status, record, states / 'state.json', self.dir / 'none')
        self.assertEqual(value['storage']['state'], 'ready')
        self.assertEqual(value['storage']['first_boot_seconds'], 38.2)
        self.assertEqual(value['slot_b']['phase'], 'waiting')
        prep.save(dict(phase='copying', cursor=2304 * MIB, used_bytes=2 * 1024**3), states)
        value = wc_first_boot.status(status, record, states / 'state.json', self.dir / 'none')
        self.assertEqual((value['slot_b']['phase'], value['slot_b']['percent']), ('copying', 50))
        self.assertEqual(wc_first_boot.status(self.dir / 'none', self.dir / 'none', self.dir / 'none')['slot_b']['phase'],
                         'not-needed')

    def test_first_boot_status_reports_a_blocked_preparation(self):
        # On a board it does not know, wc-prepare-slot exits
        # before writing any state, and status kept saying 'waiting' forever.
        record, states, blocked = self.record(), self.dir / 'state', self.dir / 'blocked'
        none = self.dir / 'none'
        blocked.write_text('unsupported or unverified sensor hardware\n')
        slot = wc_first_boot.status(none, record, states / 'state.json', blocked)['slot_b']
        self.assertEqual((slot['phase'], slot['reason']), ('blocked', 'unsupported or unverified sensor hardware'))
        prep.save(dict(phase='done'), states)
        self.assertEqual(wc_first_boot.status(none, record, states / 'state.json', blocked)['slot_b']['phase'], 'done')
        prep.save(dict(phase='copying', cursor=1), states)
        blocked.unlink()
        self.assertEqual(wc_first_boot.status(none, record, states / 'state.json', blocked)['slot_b']['phase'], 'copying')


class Offset:
    """A file descriptor whose writes land `base` bytes in: the B partition node."""
    def __init__(self, fd, base):
        self.fd, self.base = fd, base

    def __index__(self):
        return self.fd


_real_pwrite = os.pwrite


def _pwrite(fd, data, offset):
    if isinstance(fd, Offset):
        return _real_pwrite(fd.fd, data, fd.base + offset)
    return _real_pwrite(fd, data, offset)


_real_fsync = os.fsync


def _fsync(fd):
    return _real_fsync(fd.fd if isinstance(fd, Offset) else fd)


os.pwrite = _pwrite
os.fsync = _fsync

if __name__ == '__main__':
    unittest.main()
