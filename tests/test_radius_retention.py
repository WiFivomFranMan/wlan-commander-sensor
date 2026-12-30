#!/usr/bin/env python3
"""A RADIUS password or key that its owner replaced or deleted does not stay on the sensor for good."""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault('WC_RUNTIME_ROOT', tempfile.mkdtemp(prefix='wc-run-'))
ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'packaging/unified'), str(ROOT / 'packaging/unified/runtime')]
import wc_radius  # noqa: E402
import wc_radius_config as config  # noqa: E402
import wc_radius_pki as pki  # noqa: E402
import wc_time  # noqa: E402


class Retention(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.data = Path(temporary.name).resolve() / 'radius'
        self.data.mkdir()
        self.enterContext(patch.object(wc_radius, 'DATA', self.data))
        self.enterContext(patch.object(wc_time, 'RUNTIME', self.data / 'clock'))
        self.enterContext(patch.object(wc_time, 'snapshot', return_value={'certificate_ready': True}))
        self.enterContext(patch('grp.getgrnam', side_effect=KeyError))      # as on a computer without FreeRADIUS
        self.enterContext(patch.object(pki.os, 'geteuid', return_value=1000))

    def test_five_earlier_configurations_are_kept(self):
        path = self.data / 'cfreeradius/users'
        path.parent.mkdir()
        for number in range(12):
            config.commit('cfreeradius', {path: f'password-{number}\n'})
        kept = sorted(p.read_text().strip() for p in (self.data / 'backups').rglob('*.conf'))
        self.assertEqual(kept, ['password-10', 'password-6', 'password-7', 'password-8', 'password-9'])
        self.assertEqual(path.read_text(), 'password-11\n')

    def test_the_active_and_the_previous_keys_are_kept(self):
        pki.generate('ca', 'Sample CA', days=3650)
        for _ in range(4):
            before = pki.directory()
            pki.generate('server', 'radius.test', dns_names=['radius.test'], replace=True)
            self.assertEqual({p.name for p in (self.data / 'pki/versions').iterdir()}, {before.name, pki.directory().name})
        self.assertEqual(pki.inspect('server')['status'], 'valid')


if __name__ == '__main__':
    unittest.main()
