#!/usr/bin/env python3
import sys
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'packaging/unified/runtime'))
import wc_settings as settings

class SettingsTests(unittest.TestCase):
    def test_timezone_rejects_paths_outside_zoneinfo_before_running_a_command(self):
        with patch.object(settings.subprocess, 'run') as run:
            for name in ('', '/etc/passwd', '../../etc/passwd'):
                with self.assertRaises(ValueError): settings.timezone(name)
            run.assert_not_called()

    def test_restore_only_accepts_a_country_option_not_arbitrary_configuration(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            with patch.object(settings, 'SETTINGS', root), patch.object(settings.subprocess, 'run') as run:
                (root/'regdomain.conf').write_text('options cfg80211 ieee80211_regdom=US\n')
                settings.apply(intel=lambda:False)
                run.assert_called_once_with(['iw','reg','set','US'],check=True,timeout=10)
                run.reset_mock()
                (root/'regdomain.conf').write_text('options cfg80211 ieee80211_regdom=US;reboot\n')
                settings.apply(intel=lambda:False)
                run.assert_not_called()

    def test_country_is_never_set_with_iw_beside_a_self_managed_intel_card(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);pci=root/'pci'
            for name,vendor,klass in (('0000:01:00.0','0x8086','0x028000'),('0000:00:00.0','0x1d87','0x060400')):
                (pci/name).mkdir(parents=True);(pci/name/'vendor').write_text(vendor+'\n');(pci/name/'class').write_text(klass+'\n')
            self.assertTrue(settings.self_managed_intel(pci))
            (pci/'0000:01:00.0'/'vendor').write_text('0x14c3\n')  # MediaTek: follows the global domain
            self.assertFalse(settings.self_managed_intel(pci))
            self.assertFalse(settings.self_managed_intel(root/'absent'))
            with patch.object(settings, 'SETTINGS', root), patch.object(settings.subprocess, 'run') as run:
                (root/'regdomain.conf').write_text('options cfg80211 ieee80211_regdom=GB\n')
                settings.apply(intel=lambda:True)
                run.assert_not_called()
                settings.apply(intel=lambda:False)
                run.assert_called_once_with(['iw','reg','set','GB'],check=True,timeout=10)

    def test_failed_timezone_change_does_not_replace_saved_selection(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);(root/'timezone').write_text('UTC\n')
            with patch.object(settings,'SETTINGS',root), patch.object(sys,'argv',['settings','timezone','set','Europe/London']), patch.object(settings,'timezone',side_effect=OSError('DBus failed')):
                with self.assertRaises(OSError): settings.main()
            self.assertEqual((root/'timezone').read_text(),'UTC\n')

if __name__ == '__main__': unittest.main()
