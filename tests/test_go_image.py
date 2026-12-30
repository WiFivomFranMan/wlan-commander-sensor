#!/usr/bin/env python3
"""The tool that makes a smaller image for the WLAN Pi Go still fits this version, and stays inside the image."""
import importlib.util
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.dont_write_bytecode = True
spec = importlib.util.spec_from_file_location('make_image', ROOT / 'boards/wlanpi-go/make-image.py')
spec.loader.exec_module(tool := importlib.util.module_from_spec(spec))
CODE = ROOT / 'packaging/unified'


class GoImage(unittest.TestCase):
    def test_the_sizes_still_stand_in_the_layout_and_fit_into_8_gb(self):
        kept = {name: sys.modules.get(name) for name in ('layout', 'contract')}
        try:
            layout, contract = tool.ours('layout', *tool.SIZES), tool.ours('contract')
            self.assertLessEqual(layout.partitions()[-1].end, 7168 * tool.MIB)
            self.assertEqual(contract.LAYOUT, 'unified-ab-v2')
        finally:
            for name, module in kept.items():
                sys.modules.pop(name) if module is None else sys.modules.update({name: module})

    def test_the_browser_can_still_be_left_out(self):
        text = tool.changed('x', (CODE / 'runtime/wc_package_storage.py').read_text(), tool.NO_BROWSER)
        self.assertIn('ASSETS = {}', text)

    def test_it_stops_when_a_newer_version_is_different(self):
        with self.assertRaisesRegex(SystemExit, 'not what this program knows'):
            tool.changed('layout.py', 'ROOT_BYTES = 1', tool.SIZES)

    def test_a_link_in_the_image_leads_nowhere(self):
        with tempfile.TemporaryDirectory() as folder:
            image, mine = Path(folder) / 'image', Path(folder) / 'mine'
            (image / 'etc').mkdir(parents=True), mine.mkdir()
            (mine / 'file').write_text('mine')
            (image / 'etc/systemd').symlink_to(mine)
            (image / 'etc/link').symlink_to(mine / 'file')
            for step in (lambda: tool.inside(image, 'etc/systemd/file'), lambda: tool.inside(image, '../mine/file'),
                         lambda: tool.change(image, 'etc/link', ('mine', 'yours'))):
                with self.assertRaisesRegex(SystemExit, 'stop'):
                    step()
            self.assertEqual((mine / 'file').read_text(), 'mine')
            self.assertEqual(tool.inside(image, 'etc/new'), image / 'etc/new')


if __name__ == '__main__':
    unittest.main()
