#!/usr/bin/env python3
"""The sensor began from Intuitibits' image: their MIT notice stays in LICENSE, and LICENSE goes into every image."""
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]


class LicenceNotice(unittest.TestCase):
    def test_both_owners_are_named(self):
        text = (ROOT / 'LICENSE').read_text()
        self.assertIn('\nCopyright (c) 2026 Intuitibits\n', text)
        self.assertIn('\nCopyright (c) 2026 Kevin Franzen (WLAN Commander sensor image)\n', text)
        self.assertIn('The above copyright notice and this permission notice shall be included in all', text)

    def test_the_image_carries_it(self):
        install = (ROOT / 'packaging/unified/install-runtime.py').read_text()
        self.assertIn("\n    put(REPO / 'LICENSE', '/usr/share/doc/wlan-commander-sensor/LICENSE', 0o644)\n", install)


if __name__ == '__main__':
    unittest.main()
