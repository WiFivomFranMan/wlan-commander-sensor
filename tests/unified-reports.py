#!/usr/bin/env python3
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'packaging/unified/runtime'))
import wc_reports


class Reports(unittest.TestCase):
    def test_persistent_speed_report_and_bounded_delete(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(wc_reports, 'ROOT', Path(directory)):
            item = wc_reports.save_speed(142.27, 83.74)
            self.assertEqual(wc_reports.list_reports(), [item])
            self.assertEqual((Path(directory) / 'speed' / (item['id'] + '.json')).stat().st_mode & 0o077, 0)
            with self.assertRaises(ValueError):
                wc_reports.delete_report('../other')
            self.assertEqual(wc_reports.delete_report(item['id']), {'deleted': item['id']})
            self.assertEqual(wc_reports.list_reports(), [])


if __name__ == '__main__':
    unittest.main()
