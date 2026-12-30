#!/usr/bin/env python3
"""The same root image must mount the boot slot selected by either bootloader."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

GENERATOR = Path(__file__).resolve().parents[1] / 'packaging/unified/runtime/wc-boot-generator'


class MountGenerator(unittest.TestCase):
    def generate(self, source, compatible=b'friendlyarm,nanopi-zero2\0rockchip,rk3528\0'):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            (base / 'compatible').write_bytes(compatible)
            binary = base / 'findmnt'
            binary.write_text('#!/bin/sh\nprintf "%s\\n" "$WC_TEST_ROOT"\n')
            binary.chmod(0o755)
            output = base / 'units'
            output.mkdir()
            env = dict(os.environ, WC_TEST_ROOT=source, PATH=str(base) + ':' + os.environ['PATH'],
                       WC_DT_COMPATIBLE=str(base / 'compatible'))
            result = subprocess.run([sys.executable, GENERATOR, output], env=env, capture_output=True)
            files = {p.name: p.read_text() for p in output.glob('*.mount')}
            links = sorted(p.name for p in (output / 'local-fs.target.requires').glob('*'))
            return result, files, links

    def test_both_slots_and_mmc_indices(self):
        for disk in ('/dev/mmcblk0', '/dev/mmcblk1'):
            for root, boot in ((5, 2), (6, 3)):
                result, files, links = self.generate(disk + 'p' + str(root))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn('What=' + disk + 'p' + str(boot) + '\n', files['boot-firmware.mount'])
                self.assertIn('What=' + disk + 'p7\n', files['data.mount'])
                self.assertEqual(links, ['boot-firmware.mount', 'data.mount'])

    def test_cubie_a7z_ufs_partitions_have_no_p(self):
        a7z = b'radxa,cubie-a7z\0allwinner,sun60i-a733\0'
        for root, boot in ((5, 2), (6, 3)):
            result, files, links = self.generate(f'/dev/sda{root}', a7z)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(f'What=/dev/sda{boot}\n', files['boot-firmware.mount'])
            self.assertIn('What=/dev/sda7\n', files['data.mount'])
            self.assertEqual(links, ['boot-firmware.mount', 'data.mount'])

    def test_the_dragon_mounts_its_boot_partition_read_only(self):
        dragon = b'radxa,dragon-q8b\0qcom,sc8280xp\0'
        for root in (5, 6):
            result, files, _ = self.generate('/dev/mmcblk0p' + str(root), dragon)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('Options=ro\n', files['boot-firmware.mount'])
            self.assertIn('Options=defaults\n', files['data.mount'])
        for compatible in (b'raspberrypi,5-model-b\0brcm,bcm2712\0', b'friendlyarm,nanopi-zero2\0'):
            _, files, _ = self.generate('/dev/mmcblk0p5', compatible)
            self.assertIn('Options=defaults\n', files['boot-firmware.mount'])

    def test_scsi_root_is_refused_on_every_other_board(self):
        for compatible in (b'friendlyarm,nanopi-zero2\0', b'raspberrypi,5-model-b\0', b''):
            result, files, links = self.generate('/dev/sda5', compatible)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual((files, links), ({}, []))

    def test_unknown_root_does_not_guess_mount_devices(self):
        for root in ('/dev/sda2', '/dev/mmcblk0p2', 'overlay'):
            result, files, links = self.generate(root)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual((files, links), ({}, []))


if __name__ == '__main__':
    unittest.main()
