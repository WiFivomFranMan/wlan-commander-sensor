#!/usr/bin/env python3
"""Storage health: USB, eMMC, SD and NVMe trees, throttling and honest gaps."""
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'packaging/unified/runtime'))
import wc_storage as storage
storage.wc_parts.WRITE_SPEED = True   # the write speed tests; one below has it off


class Tree:
    """A minimal fake /sys and /proc for one drive."""

    def __init__(self, base, disk, devpath, device_files, partitions, mounts, ext4=None):
        self.sys, self.proc = base / 'sys', base / 'proc'
        node = self.sys / 'devices' / devpath / 'block' / disk
        (node / 'device').parent.mkdir(parents=True, exist_ok=True)
        device = self.sys / 'devices' / devpath / 'device-node'
        device.mkdir(parents=True)
        for name, value in device_files.items():
            (device / name).write_text(value + '\n')
        (node / 'device').symlink_to(device)
        (node / 'size').write_text(str(122880000) + '\n')
        (self.sys / 'block').mkdir(parents=True, exist_ok=True)
        (self.sys / 'block' / disk).symlink_to(node)
        for minor, part in partitions:
            (node / part).mkdir()
            (node / part / 'partition').write_text('1\n')
            for where in ('dev/block', 'class/block'):
                (self.sys / where).mkdir(parents=True, exist_ok=True)
            (self.sys / 'dev/block' / minor).symlink_to(node / part)
            (self.sys / 'class/block' / part).symlink_to(node / part)
        for part, values in (ext4 or {}).items():
            (self.sys / 'fs/ext4' / part).mkdir(parents=True)
            for name, value in values.items():
                (self.sys / 'fs/ext4' / part / name).write_text(str(value) + '\n')
        (self.proc / 'self').mkdir(parents=True)
        (self.proc / 'self/mountinfo').write_text('\n'.join(mounts) + '\n')

    def set(self, part, name, value):
        (self.sys / 'fs/ext4' / part / name).write_text(str(value) + '\n')


def mountinfo(number, devnum, point, mount_opts='rw,relatime', super_opts='rw', fstype='ext4', source='/dev/x'):
    return f'{number} 1 {devnum} / {point} {mount_opts} shared:1 - {fstype} {source} {super_opts}'


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.base = Path(self.tmp.name)
        self.bin = self.base / 'bin'; self.bin.mkdir()
        self.patches = [patch.object(storage, 'RUNTIME', self.base / 'run'),
                        patch.dict(os.environ, {'PATH': str(self.bin)})]
        for p in self.patches: p.start()

    def tearDown(self):
        for p in self.patches: p.stop()
        self.tmp.cleanup()

    def use(self, tree):
        for p in (patch.object(storage, 'SYS', tree.sys), patch.object(storage, 'PROC', tree.proc)):
            p.start(); self.addCleanup(p.stop)
        return tree

    def tool(self, name, output):
        path = self.bin / name
        path.write_text('#!/bin/sh\necho "$0 $*" >> ' + str(self.base / 'calls') + '\n/bin/cat <<\'EOF\'\n' + output + '\nEOF\n')
        path.chmod(path.stat().st_mode | stat.S_IEXEC)

    def calls(self):
        try:
            return (self.base / 'calls').read_text().splitlines()
        except OSError:
            return []

    def slate(self, data_super='rw'):
        return self.use(Tree(self.base, 'sda', 'platform/soc/11200000.usb/usb2/2-1/2-1.1/host0/target0:0:0/0:0:0:0',
                             {'vendor': 'MS', 'model': 'YSULJU-64G3S'}, [('8:5', 'sda5'), ('8:7', 'sda7')],
                             [mountinfo(1, '8:5', '/'), mountinfo(2, '8:7', '/data', 'rw,nosuid,nodev', data_super),
                              mountinfo(3, '0:22', '/run', fstype='tmpfs')],
                             {'sda5': {'lifetime_write_kbytes': 4439341, 'errors_count': 0},
                              'sda7': {'lifetime_write_kbytes': 13999517, 'errors_count': 0}}))


class Identity(Base):
    def test_usb_stick_reports_identity_and_counters_and_no_invented_wear(self):
        self.slate()
        self.tool('smartctl', '{}')
        storage.sample(now=0, wall=1000)
        report = storage.report(now=0)
        drive = report['drives'][0]
        self.assertEqual((drive['kind'], drive['vendor'], drive['model'], drive['size_bytes']), ('USB', 'MS', 'YSULJU-64G3S', 62914560000))
        self.assertIsNone(drive['emmc']); self.assertIsNone(drive['smart']); self.assertFalse(drive['smart_checked'])
        self.assertEqual(self.calls(), [], 'no SMART passthrough is sent to a USB bridge')
        parts = {p['mount']: p for p in drive['partitions']}
        self.assertEqual(set(parts), {'/', '/data'})
        self.assertEqual(parts['/data']['lifetime_written_bytes'], 13999517 * 1024)
        self.assertIsNone(parts['/data']['daily_written_bytes'], 'one sample cannot give a rate')
        self.assertEqual((parts['/data']['errors_count'], parts['/data']['read_only'], parts['/data']['remounted_read_only']), (0, False, False))

    def test_error_remount_read_only_is_detected_from_superblock_state(self):
        self.slate(data_super='ro,errors=remount-ro')
        storage.sample(now=0)
        parts = {p['mount']: p for p in storage.report(now=0)['drives'][0]['partitions']}
        self.assertTrue(parts['/data']['read_only'] and parts['/data']['remounted_read_only'])
        self.assertFalse(parts['/']['remounted_read_only'])

    def test_emmc_life_estimates_come_from_sysfs_without_spawning_mmc(self):
        self.use(Tree(self.base, 'mmcblk0', 'platform/fe310000.mmc/mmc_host/mmc0/mmc0:0001',
                      {'type': 'MMC', 'name': 'AJTD4R', 'life_time': '0x02 0x01', 'pre_eol_info': '0x01'},
                      [('179:2', 'mmcblk0p2')], [mountinfo(1, '179:2', '/')], {'mmcblk0p2': {'lifetime_write_kbytes': 10, 'errors_count': 0}}))
        self.tool('mmc', '')
        storage.sample(now=0)
        drive = storage.report(now=0)['drives'][0]
        self.assertEqual(drive['kind'], 'eMMC')
        self.assertEqual((drive['emmc']['life_time_a'], drive['emmc']['life_time_a_text'], drive['emmc']['pre_eol_text']),
                         (2, '10–20% used', 'Normal'))
        self.assertEqual(self.calls(), [])

    def test_emmc_without_sysfs_life_uses_mmc_extcsd_hourly(self):
        self.use(Tree(self.base, 'mmcblk1', 'platform/mmc/mmc_host/mmc1/mmc1:0001', {'type': 'MMC', 'name': 'NCard'},
                      [('179:34', 'mmcblk1p2')], [mountinfo(1, '179:34', '/')], {'mmcblk1p2': {'lifetime_write_kbytes': 10}}))
        self.tool('mmc', 'eMMC Life Time Estimation A [EXT_CSD_DEVICE_LIFE_TIME_EST_TYP_A]: 0x03\n'
                         'eMMC Life Time Estimation B [EXT_CSD_DEVICE_LIFE_TIME_EST_TYP_B]: 0x01\n'
                         'eMMC Pre EOL information [EXT_CSD_PRE_EOL_INFO]: 0x02')
        for now in (0, 61, 122, 3599):
            storage.sample(now=now)
        self.assertEqual(len(self.calls()), 1)
        storage.sample(now=3660)  # next sysfs read after the hour
        self.assertEqual(len(self.calls()), 2)
        emmc = storage.report(now=3660)['drives'][0]['emmc']
        self.assertEqual((emmc['life_time_a_text'], emmc['life_time_b'], emmc['pre_eol_text'], emmc['source']),
                         ('20–30% used', 1, 'Warning: 80% of reserved blocks used', 'mmc extcsd'))

    def test_sd_card_reports_no_wear_rather_than_a_guess(self):
        self.use(Tree(self.base, 'mmcblk0', 'platform/fe320000.mmc/mmc_host/mmc0/mmc0:aaaa', {'type': 'SD', 'name': 'SD64G'},
                      [('179:2', 'mmcblk0p2')], [mountinfo(1, '179:2', '/')], {'mmcblk0p2': {'lifetime_write_kbytes': 10}}))
        storage.sample(now=0)
        drive = storage.report(now=0)['drives'][0]
        self.assertEqual(drive['kind'], 'SD card'); self.assertIsNone(drive['emmc']); self.assertIsNone(drive['smart'])

    def writes(self, *minutes, previous=None):
        """Minutes of (read MB, written MB, busy s, pieces) on an SD card -> its entry in the report."""
        disk = self.base / 'sys/block/mmcblk0/stat'
        if not (self.base / 'sys').exists():
            self.use(Tree(self.base, 'mmcblk0', 'platform/fe320000.mmc/mmc_host/mmc0/mmc0:aaaa', {
                'type': 'SD', 'name': 'MSSD0', 'ssr': '000000000500000004ff900100fd391e0008000000023c00' + '0' * 80},
                [('179:7', 'mmcblk0p7')], [mountinfo(1, '179:7', '/data')], {'mmcblk0p7': {'lifetime_write_kbytes': 1}}))
        total = [0, 0, 0, 0]
        (storage.RUNTIME / 'state.json').unlink(missing_ok=True)
        for number, minute in enumerate([(0, 0, 0, 0), *minutes]):
            total = [a + b for a, b in zip(total, minute)]
            disk.write_text(f'9 9 {total[0] * 2048} 9 {total[3]} 9 {total[1] * 2048} 9 0 {int(total[2] * 1000)} 9\n')
            storage.sample(now=1000.0 + 60 * number, wall=0)
        return storage.report(previous)['drives'][0]

    def test_the_write_speed_comes_from_what_the_sensor_wrote_anyway(self):
        """Measured beside a stopwatch: 45.1 for 44.2 MB/s on a Pi 5, 21.7 for 21.3 on a NanoPi."""
        drive = self.writes((0, 256, 11.8, 600), (1, 100, 4.6, 300))
        self.assertEqual(drive['write_speed'], {'mb_per_second': 21.7, 'measured_mb': 356, 'slow': False})
        self.assertEqual(storage.write_speeds(), {'mmcblk0': [356, 16.4]})
        self.assertEqual(self.writes((0, 150, 30, 300), (0, 150, 30, 300))['write_speed'],
                         {'mb_per_second': 5.0, 'measured_mb': 300, 'slow': True})

    def test_without_the_write_speed_nothing_is_counted_or_said(self):
        with patch.object(storage.wc_parts, 'WRITE_SPEED', False):
            drive = self.writes((0, 256, 11.8, 600), (1, 100, 4.6, 300))
            self.assertNotIn('write_speed', drive)
            self.assertNotIn('label', drive)
            self.assertEqual(storage.write_speeds(), {})
            self.assertNotIn('writes', json.loads((storage.RUNTIME / 'state.json').read_text()))

    def test_what_says_nothing_about_the_card_does_not_count(self):
        for minute in ((0, 20, 9, 40), (90, 300, 60, 600), (0, 300, 60, 60000), (0, 300, .4, 600)):
            with self.subTest(minute):                              # too little, mostly read, tiny pieces, too fast to time
                self.assertIsNone(self.writes(minute, minute)['write_speed'])
        self.assertIsNone(self.writes((0, 150, 30, 300))['write_speed'])      # one slow minute is no verdict

    def test_an_update_is_measured_in_the_start_before(self):
        before = {'write_speed': {'mmcblk0': [2400.0, 400.0]}}
        self.assertEqual(self.writes(previous=before)['write_speed'], {'mb_per_second': 6.0, 'measured_mb': 2400, 'slow': True})
        self.assertFalse(self.writes((0, 250, 10, 500), previous=before)['write_speed']['slow'])    # this start has its own

    def test_the_card_says_what_is_printed_on_it(self):
        self.assertEqual(self.writes()['label'], {'marks': ['Class 10', 'U3', 'V30', 'A2'], 'promised_mb_s': 30})
        ssr = self.base / 'sys/block/mmcblk0/device/ssr'
        for text, label in (('00' * 64, None), ('zz', None), ('00' * 8 + '02' + '00' * 55, {'marks': ['Class 4'], 'promised_mb_s': 4})):
            ssr.write_text(text + '\n')
            self.assertEqual(storage.sd_label('mmcblk0'), label)

    def test_nvme_percentage_used_comes_from_smartctl(self):
        self.use(Tree(self.base, 'nvme0n1', 'pci0000:00/0000:00:1c.0/nvme/nvme0', {'model': 'WD SN740'},
                      [('259:2', 'nvme0n1p2')], [mountinfo(1, '259:2', '/')], {'nvme0n1p2': {'lifetime_write_kbytes': 10}}))
        self.tool('smartctl', json.dumps({'smart_status': {'passed': True}, 'nvme_smart_health_information_log': {'percentage_used': 3}}))
        storage.sample(now=0)
        drive = storage.report(now=0)['drives'][0]
        self.assertEqual((drive['kind'], drive['smart']['percentage_used'], drive['smart']['passed'], drive['smart_checked']), ('NVMe', 3, True, True))


class Cost(Base):
    def test_sysfs_is_read_at_most_once_a_minute(self):
        self.slate()
        self.assertTrue(storage.sample(now=0))
        with patch.object(storage, 'mounts', side_effect=AssertionError('sysfs read inside the minute')):
            for now in range(15, 60, 15):
                self.assertFalse(storage.sample(now=now))
        self.assertTrue(storage.sample(now=61))

    def test_state_lives_only_under_run(self):
        self.slate()
        storage.sample(now=0)
        written = [p for p in self.base.rglob('*') if p.is_file() and not p.is_relative_to(self.base / 'sys')
                   and not p.is_relative_to(self.base / 'proc') and not p.is_relative_to(self.bin)]
        self.assertEqual(written, [self.base / 'run/state.json'])


class Rates(Base):
    def test_daily_rate_from_the_ring_and_across_reboot_only_with_a_trusted_clock(self):
        tree = self.slate()
        start = storage.BOOT_SETTLE_SECONDS
        storage.sample(now=start, wall=1_000_000)
        tree.set('sda7', 'lifetime_write_kbytes', 13999517 + 600)
        storage.sample(now=start + 600, wall=1_000_600)
        parts = {p['mount']: p for p in storage.report(now=start + 600)['drives'][0]['partitions']}
        self.assertEqual(parts['/data']['daily_written_bytes'], 600 * 1024 * 86400 // 600)
        self.assertEqual(parts['/data']['daily_window_seconds'], 600)
        self.assertEqual(parts['/']['daily_written_bytes'], 0)
        previous = {'time': 1_000_600 - 86400, 'clock': {'certificate_ready': True}, 'storage_kbytes': {'sda7': 13999517 + 600 - 2048}}
        trusted = {p['mount']: p for p in storage.report(previous, True, now=start + 600)['drives'][0]['partitions']}
        self.assertEqual(trusted['/data']['daily_since_last_boot_bytes'], 2048 * 1024)
        untrusted = {p['mount']: p for p in storage.report(previous, False, now=start + 600)['drives'][0]['partitions']}
        self.assertIsNone(untrusted['/data']['daily_since_last_boot_bytes'])

    def test_boot_writes_do_not_inflate_the_daily_rate(self):
        # 22 minutes after a start, DATA had taken about
        # 34 MB, nearly all of it in the first minutes, and the card showed
        # 2.2 GB/day while the steady rate was about 0.1 GB/day.
        tree = self.slate()
        kbytes = 13999517
        for minute in range(0, 41):
            now = 30 + minute * 61
            kbytes += 30000 if now < 300 else 1  # a boot burst, then ~1 KiB a minute
            tree.set('sda7', 'lifetime_write_kbytes', kbytes)
            storage.sample(now=now, wall=1_000_000 + now)
        parts = {p['mount']: p for p in storage.report(now=now)['drives'][0]['partitions']}
        self.assertLess(parts['/data']['daily_written_bytes'], 2 * 1024 * 1440)
        self.assertLessEqual(parts['/data']['daily_window_seconds'], now - storage.BOOT_SETTLE_SECONDS)

    def test_counters_feed_the_breadcrumb(self):
        self.slate()
        self.assertEqual(storage.counters(), {'sda5': 4439341, 'sda7': 13999517})


class Console(unittest.TestCase):
    def test_compiled_console_has_the_card_and_says_not_reported_instead_of_guessing(self):
        bundle = next((ROOT / 'packaging/unified/portal/console/assets').glob('index-*.js')).read_text()
        self.assertIn('Storage health', bundle)
        self.assertIn('Not reported by this drive', bundle)
        source = (ROOT / 'packaging/unified/console/src/main.tsx').read_text()
        self.assertIn('<StorageHealth storage={health?.storage}/>', source)


if __name__ == '__main__':
    unittest.main()
