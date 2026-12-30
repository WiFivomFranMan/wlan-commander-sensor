#!/usr/bin/env python3
"""`wc-userlayer choose`: the phones' "update anyway", over the blocked golden.

The CLI runs the console POST's own wc_userlayer.choose and prints the report
in `wc-userlayer report`'s shape; the login may run exactly report and choose.
"""
import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'packaging/unified'))
sys.path.insert(0, str(ROOT/'packaging/unified/runtime'))
import phone_sudoers
import wc_userlayer as layer

BLOCKED = json.loads((Path(__file__).resolve().parent/'fixtures/ota-preflight/blocked.json').read_text())
ARTIFACT = BLOCKED['artifact_sha256']


class Choose(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(); self.addCleanup(temp.cleanup)
        state = Path(temp.name)
        self.report = state/'preflight.json'
        self.report.write_text(json.dumps(BLOCKED))
        for name, value in (('STATE', state), ('REPORT', self.report), ('CHOICES', state/'choices.json')):
            p = patch.object(layer, name, value); p.start(); self.addCleanup(p.stop)
        # The golden's own recorded choice: "update anyway" for the colliding file.
        (state/'choices.json').write_text(json.dumps(dict(artifact_sha256=ARTIFACT, drop=BLOCKED['dropped'])))

    def cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with patch.object(sys, 'argv', ['wc-userlayer', *args]), contextlib.redirect_stdout(out), \
             contextlib.redirect_stderr(err):
            try:
                layer.main()
                code = 0
            except SystemExit as exit:
                code = exit.code if isinstance(exit.code, int) else 1
                if not isinstance(exit.code, int):
                    err.write(str(exit.code))
        return code, out.getvalue(), err.getvalue()

    def refused(self, message, *args):
        code, out, err = self.cli('choose', *args)
        self.assertNotEqual(code, 0)
        self.assertEqual(out, '')
        self.assertEqual(len(err.strip().splitlines()), 1, err)
        self.assertIn(message, err)
        self.assertEqual(json.loads(layer.CHOICES.read_text())['drop'], BLOCKED['dropped'])   # nothing recorded

    def test_drop_then_keep_round_trip(self):
        code, out, err = self.cli('choose', '--artifact', ARTIFACT, '--drop', 'package:redis-server', '--drop', 'cache:mosquitto')
        self.assertEqual((code, err), (0, ''))
        shown = json.loads(out)
        self.assertEqual(shown['dropped'], ['cache:mosquitto', 'file:usr/local/bin/backup.sh', 'package:redis-server'])
        self.assertEqual(shown['unresolved'], ['addon:dashboards', 'space:root'])
        self.assertEqual(shown['state'], 'blocked')            # as preflight decided; staging re-checks
        derived = ('dropped', 'unresolved')
        self.assertEqual({k: v for k, v in shown.items() if k not in derived}, {k: v for k, v in BLOCKED.items() if k not in derived})
        self.assertEqual(json.loads(layer.CHOICES.read_text()),
                         dict(artifact_sha256=ARTIFACT, drop=['cache:mosquitto', 'file:usr/local/bin/backup.sh', 'package:redis-server']))
        code, out, _ = self.cli('choose', '--artifact', ARTIFACT, '--keep', 'package:redis-server', '--keep', 'file:usr/local/bin/backup.sh')
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)['dropped'], ['cache:mosquitto'])
        self.assertEqual(json.loads(out)['unresolved'], ['addon:dashboards', 'file:usr/local/bin/backup.sh',
                                                         'package:redis-server', 'space:root'])
        # `report` shows the same thing afterwards.
        code, out, _ = self.cli('report')
        self.assertEqual((code, json.loads(out)['dropped']), (0, ['cache:mosquitto']))

    def test_everything_dropped_leaves_nothing_unresolved_but_state_unchecked(self):
        ids = ['--drop=' + c['id'] for c in BLOCKED['conflicts']]
        code, out, _ = self.cli('choose', '--artifact', ARTIFACT, *[a for i in ids for a in i.split('=', 1)])
        shown = json.loads(out)
        self.assertEqual((code, shown['unresolved'], shown['state']), (0, [], 'blocked'))

    def test_the_console_post_runs_the_same_function(self):
        source = (ROOT/'packaging/unified/runtime/wc_portal.py').read_text()
        self.assertIn('_invoke(wc_userlayer.choose, body.artifact_sha256, body.drop)', source)
        with self.assertRaisesRegex(ValueError, 'is not something holding update'):
            layer.choose(ARTIFACT, ['package:nonexistent'])        # the POST refuses it too

    def test_another_update_is_refused(self):
        self.refused('the last update check was not for update ' + 'b' * 12,
                     '--artifact', 'b' * 64, '--drop', 'package:redis-server')

    def test_no_report_is_refused(self):
        self.report.unlink()
        self.refused('the last update check was not for update', '--artifact', ARTIFACT, '--drop', 'package:redis-server')

    def test_an_id_that_is_not_a_conflict_is_refused(self):
        self.refused('package:htop is not something holding update', '--artifact', ARTIFACT, '--drop', 'package:htop')
        self.refused('package:htop is not something holding update', '--artifact', ARTIFACT, '--keep', 'package:htop')

    def test_a_conflict_without_a_drop_choice_is_refused(self):
        report = json.loads(self.report.read_text())
        for conflict in report['conflicts']:
            if conflict['id'] == 'addon:dashboards':
                conflict['choices'] = ['upload']
        self.report.write_text(json.dumps(report))
        self.refused('addon:dashboards cannot be dropped: the dashboards were removed',
                     '--artifact', ARTIFACT, '--drop', 'addon:dashboards')

    def test_malformed_invocations_are_refused(self):
        self.refused('usage: choose', '--artifact', ARTIFACT)
        self.refused('usage: choose', '--artifact', 'xyz', '--drop', 'package:redis-server')
        self.refused('usage: choose', '--drop', 'package:redis-server')


class Sudoers(unittest.TestCase):
    def test_the_login_may_run_exactly_report_and_choose(self):
        text = phone_sudoers.FILES['etc/sudoers.d/wc-userlayer']
        self.assertEqual(text, 'Cmnd_Alias WC_USERLAYER = /usr/local/sbin/wc-userlayer report, '
                               '/usr/local/sbin/wc-userlayer choose *\nwlanpi ALL=(root) NOPASSWD: WC_USERLAYER\n')

    def test_the_gate_accepts_the_shipped_files_and_visudo_parses_them(self):
        if not shutil.which('visudo') or 'visudo-rs' in subprocess.run(['visudo', '--version'], capture_output=True, text=True).stdout:
            self.skipTest('needs the visudo of the sensor, not sudo-rs')
        with tempfile.TemporaryDirectory() as temp:
            def write(target, value, mode):
                path = Path(temp)/target.lstrip('/'); path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(value); path.chmod(mode)
            phone_sudoers.install(write)
            phone_sudoers.validate(temp, visudo=shutil.which('visudo'))
            path = Path(temp)/'etc/sudoers.d/wc-userlayer'
            path.chmod(0o640)
            path.write_text(path.read_text().replace('choose *', 'choose *, /usr/local/sbin/wc-userlayer rollback *'))
            with self.assertRaisesRegex(ValueError, 'differs from what the phones are allowed'):
                phone_sudoers.validate(temp, visudo=shutil.which('visudo'))
            path.chmod(0o644); path.write_text(phone_sudoers.FILES['etc/sudoers.d/wc-userlayer'])
            with self.assertRaisesRegex(ValueError, 'mode 0440'):
                phone_sudoers.validate(temp, visudo=shutil.which('visudo'))

    def test_a_file_visudo_refuses_fails_the_gate(self):
        if not shutil.which('visudo'):
            self.skipTest('visudo not installed')
        with tempfile.TemporaryDirectory() as temp, patch.dict(phone_sudoers.FILES, {'etc/sudoers.d/bad': 'wlanpi ALL=(root) NOPASSWD: report\n'}, clear=True):
            path = Path(temp)/'etc/sudoers.d/bad'; path.parent.mkdir(parents=True)
            path.write_text('wlanpi ALL=(root) NOPASSWD: report\n'); path.chmod(0o440)
            with self.assertRaisesRegex(ValueError, 'visudo refuses'):
                phone_sudoers.validate(temp, visudo=shutil.which('visudo'))


if __name__ == '__main__':
    unittest.main()
