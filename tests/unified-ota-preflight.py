#!/usr/bin/env python3
"""The update preflight report the phones show (wc-ota-preflight schema 2).

The goldens in tests/fixtures/ota-preflight/ are the output of the real
wc_userlayer.preflight over three owner layers: one that carries, one held by
every kind of blocker, one held by account IDs. Only APT's solver and the .deb
record are replaced by recorded results, because they need dpkg. Regenerate after an intended change:

    python3 tests/unified-ota-preflight.py --write
"""
import contextlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'packaging/unified'))
sys.path.insert(0, str(ROOT/'packaging/unified/runtime'))
import wc_base_manifest as base
import wc_userlayer as layer

FIXTURES = Path(__file__).resolve().parent/'fixtures/ota-preflight'
ARTIFACT = '3ecff91e2eb3a171ba6cc5fb4d80ba0d1c8430e043771dae9cb565b5ce1a75ea'
TIME = 1792500000.0


def write(path, text, mode=0o644):
    path = Path(path); path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text); path.chmod(mode)
    return path


def stanza(name, version, arch='arm64'):
    return f'Package: {name}\nStatus: install ok installed\nVersion: {version}\nArchitecture: {arch}\n'


PASSWD = 'root:x:0:0:root:/root:/bin/bash\nwlanpi:x:1000:1000::/home/wlanpi:/bin/bash\n'
GROUP = 'root:x:0:\nwlanpi:x:1000:\n'


@contextlib.contextmanager
def sensor(scenario):
    """A 2.1.36 sensor with the owner's layer, and the preflight's surroundings."""
    with tempfile.TemporaryDirectory() as temp:
        t = Path(temp)
        r = t/'root'
        write(r/'etc/wlan-commander-release', 'WC_VERSION=2.1.36\n')
        write(r/'etc/nanorc', 'set tabsize 8\n')
        write(r/'etc/passwd', PASSWD)
        write(r/'etc/group', GROUP)
        write(r/'etc/shadow', 'root:*:1::::::\n', 0o640)
        write(r/'etc/gshadow', 'root:*::\n', 0o640)
        write(r/'usr/bin/tool', 'base tool\n', 0o755)
        write(r/'var/lib/dpkg/status', stanza('base-files', '13') + '\n' + stanza('htop', '3.4.1-5'))
        write(r/'var/lib/dpkg/info/htop.list', '/.\n/usr/bin/htop\n')
        write(r/'var/lib/apt/extended_states', '')
        for directory in ('etc/systemd/system/multi-user.target.wants', 'usr/lib/systemd/system', 'usr/local/bin',
                          'usr/sbin', 'var/lib'):
            (r/directory).mkdir(parents=True, exist_ok=True)
        base.write(r)
        # The owner's layer.
        status = (r/'var/lib/dpkg/status').read_text()
        (r/'var/lib/dpkg/status').write_text(status + '\n' + stanza('redis-server', '5:8.0.2-3') + '\n' +
                                            stanza('mosquitto', '2.0.21-1'))
        write(r/'var/lib/dpkg/info/redis-server.list', '/.\n/usr/bin/redis-server\n/usr/lib/systemd/system/redis-server.service\n')
        write(r/'var/lib/dpkg/info/mosquitto.list', '/.\n/usr/sbin/mosquitto\n/usr/lib/systemd/system/mosquitto.service\n')
        write(r/'usr/bin/redis-server', 'redis', 0o755)
        write(r/'usr/lib/systemd/system/redis-server.service', '[Service]\n')
        os.symlink('/usr/lib/systemd/system/redis-server.service', r/'etc/systemd/system/multi-user.target.wants/redis-server.service')
        write(r/'etc/systemd/system/hello.service', '[Service]\nExecStart=/usr/local/bin/backup.sh\n')
        os.symlink('/etc/systemd/system/hello.service', r/'etc/systemd/system/multi-user.target.wants/hello.service')
        (r/'etc/nanorc').write_text('set tabsize 4\n')
        write(r/'etc/myapp.conf', 'port=8080\n')
        write(r/'usr/local/bin/backup.sh', '#!/bin/sh\n', 0o755)
        write(r/'var/lib/myapp/data.db', 'rows')
        users = 'redis:x:110:115::/var/lib/redis:/usr/sbin/nologin\nalice:x:1001:1001::/home/alice:/bin/bash\n'
        if scenario == 'uid-collision':
            # The two collisions still reachable now that the ranges are disjoint
            # (image_accounts): mosquitto from the owner's `apt install`, which a
            # later image ships itself; backupd from `useradd -r` on a release
            # before the owner-side caps, when it still counted down from 999.
            users += 'mosquitto:x:111:116::/var/lib/mosquitto:/usr/sbin/nologin\n' \
                     'backupd:x:987:986::/var/lib/backupd:/usr/sbin/nologin\n'
        (r/'etc/passwd').write_text(PASSWD + users)
        (r/'etc/group').write_text(GROUP + 'redis:x:115:\nalice:x:1001:\n' + ('mosquitto:x:116:\nbackupd:x:986:\n' if scenario == 'uid-collision' else ''))
        # The new image's description, from its signed boot tree.
        new_passwd, new_group = PASSWD, GROUP
        entries = {}
        root_free = 1958 * layer.MIB
        if scenario == 'uid-collision':
            # A later image that ships mosquitto itself (its account from 900) and
            # adds a systemd-sysusers account, allocated downward from 999.
            new_passwd += 'mosquitto:x:900:900::/var/lib/mosquitto:/usr/sbin/nologin\n' \
                          'systemd-oom:x:987:986::/nonexistent:/usr/sbin/nologin\n'
            new_group += 'mosquitto:x:900:\nsystemd-oom:x:986:\n'
        if scenario == 'blocked':
            entries['usr/local/bin/backup.sh'] = ['f', 0o755, 0, 0, 3, 0, 'x', {}]
            root_free = 512 * layer.MIB + 1 * layer.MIB
        index = dict(schema=1, version='2.1.37', root_free_bytes=root_free, dpkg_status=stanza('base-files', '13'),
                     accounts=dict(passwd=new_passwd, group=new_group))
        state = t/'data/user-layer'
        missing = [dict(package='mosquitto', code='deb_unavailable')] if scenario == 'blocked' else []

        def record(root=None):
            state.mkdir(parents=True, exist_ok=True)
            (state/'record.json').write_text(json.dumps(dict(cache=dict(complete=not missing, missing=missing))))

        install = {'redis-server': '5:8.0.2-3'} if scenario == 'blocked' else {'mosquitto': '2.0.21-1', 'redis-server': '5:8.0.2-3'}
        conflicts = [layer.blocker('package:redis-server', 'package', 'package_unresolvable', 'redis-server',
                                   detail='redis-server : Depends: libjemalloc2 (>= 5.3) but it is not installable')] \
            if scenario == 'blocked' else []
        notes = [dict(item='htop', result='now ships in the image (3.4.1-5); not reinstalled')]
        if scenario == 'uid-collision':
            install = {'redis-server': '5:8.0.2-3'}
            notes.append(dict(item='mosquitto', result='now ships in the image (2.0.21-1); not reinstalled'))
        solved = dict(install={} if conflicts else install, purge=[], notes=notes,
                      conflicts=conflicts, installed_kib=2048)
        import wc_console, wc_monitoring
        dashboards = dict(enabled=scenario == 'blocked', installed=False)
        with contextlib.ExitStack() as stack:
            for name, value in (('STATE', state), ('RECORD', state/'record.json'), ('DEBS', state/'debs'),
                                ('REPORT', state/'preflight.json'), ('CHOICES', state/'choices.json')):
                stack.enter_context(patch.object(layer, name, value))
            stack.enter_context(patch.object(layer, 'record', side_effect=record))
            stack.enter_context(patch.object(layer, 'resolve', return_value=solved))
            stack.enter_context(patch.object(layer, 'version_gt', return_value=False))
            stack.enter_context(patch.object(layer.time, 'time', return_value=TIME))
            stack.enter_context(patch.object(wc_console, 'dashboards', return_value=dashboards))
            stack.enter_context(patch.object(wc_monitoring, 'download', side_effect=OSError('offline')))
            # The candidate's own description, in the schema wc_base_manifest requires since
            # af320b3: every entry carries its owner extended attributes (none here).
            yield r, index, dict(schema=1, metadata_schema=1, entries=entries)


def generate(scenario):
    with sensor(scenario) as (root, index, manifest):
        report = layer.preflight(index, manifest, ARTIFACT, live=root)['report']
        if scenario == 'blocked':
            # The owner chose "update anyway" for one item; the next check applies it.
            layer.choose(ARTIFACT, ['file:usr/local/bin/backup.sh'])
            report = layer.preflight(index, manifest, ARTIFACT, live=root)['report']
        return json.loads(json.dumps(report, sort_keys=True))


SCENARIOS = {'ready': 'ready.json', 'blocked': 'blocked.json', 'uid-collision': 'uid-collision.json'}


class Golden(unittest.TestCase):
    def test_the_fixtures_are_what_the_preflight_produces(self):
        for scenario, name in SCENARIOS.items():
            with self.subTest(scenario):
                self.assertEqual(generate(scenario), json.loads((FIXTURES/name).read_text()),
                                 f'{name} drifted from wc_userlayer.preflight; regenerate with --write if intended')

    def test_each_fixture_shows_what_it_is_named_for(self):
        ready, blocked, uid = (json.loads((FIXTURES/n).read_text()) for n in SCENARIOS.values())
        self.assertEqual((ready['schema'], ready['state'], ready['conflicts']), (2, 'ready', []))
        self.assertEqual([p['name'] for p in ready['carried']['packages']], ['mosquitto', 'redis-server'])
        self.assertEqual(ready['carried']['units'], ['hello.service', 'mosquitto.service', 'redis-server.service'])
        self.assertEqual(ready['carried']['accounts'], ['alice', 'redis'])
        self.assertEqual(blocked['state'], 'blocked')
        self.assertEqual(sorted(c['code'] for c in blocked['conflicts']),
                         ['dashboards_addon', 'deb_unavailable', 'file_collision', 'package_unresolvable', 'root_space'])
        self.assertEqual(blocked['dropped'], ['file:usr/local/bin/backup.sh'])
        self.assertEqual([c['code'] for c in uid['conflicts']],
                         ['account_id_changed', 'account_id_taken', 'account_id_changed', 'account_id_taken'])
        self.assertEqual(uid['conflicts'][0]['reason'], 'the new image defines mosquitto with a different ID (900, yours is 111)')
        self.assertEqual(uid['conflicts'][1]['reason'], 'ID 987 of backupd belongs to systemd-oom in the new image; '
                                                        'files owned by that ID would change owner')

    def test_every_blocker_copy_is_documented_verbatim(self):
        doc = (ROOT/'Architecture-Documentation/unified/ota-user-layer-carry-over.md').read_text()
        for code, text in layer.COPY.items():
            with self.subTest(code):
                self.assertIn(f'| `{code}` | {text} |', doc)

    def test_every_blocker_has_a_code_copy_and_choices(self):
        for name in SCENARIOS.values():
            for conflict in json.loads((FIXTURES/name).read_text())['conflicts']:
                self.assertEqual(set(conflict), {'id', 'kind', 'code', 'item', 'reason', 'choices'})
                self.assertIn(conflict['code'], layer.COPY)
                self.assertTrue(set(conflict['choices']) <= {'drop', 'upload'} and conflict['choices'])

    def test_boot_firmware_conflict_and_kernel_abi_warning_in_preflight(self):
        import gzip
        with sensor('ready') as (root, index, manifest):
            boot_dir = root/'boot/firmware'
            (boot_dir/'overlays').mkdir(parents=True)
            old_cfg = '[all]\narm_64bit=1\nkernel=Image\n'
            live_cfg = '[all]\narm_64bit=1\nkernel=Image-user\n'
            new_cfg = '[all]\narm_64bit=1\nkernel=Image-new\n'
            (boot_dir/'config.txt').write_text(live_cfg)
            (boot_dir/'overlays/user-custom.dtbo').write_bytes(b'dtbo')
            (boot_dir/'wc-base-index.json.gz').write_bytes(gzip.compress(json.dumps({
                'boot': {'kernel': '7.3.7-wc+', 'config_txt': old_cfg, 'dtbs': [], 'dtbos': []}
            }).encode()))
            index['boot'] = {'kernel': '7.4.0-wc+', 'config_txt': new_cfg, 'dtbs': [], 'dtbos': []}
            report = layer.preflight(index, manifest, ARTIFACT, live=root, live_boot=boot_dir)['report']
            self.assertEqual(report['state'], 'blocked')
            self.assertEqual([c['code'] for c in report['conflicts']], ['boot_config_conflict'])
            self.assertIn('/boot/firmware/overlays/user-custom.dtbo', report['carried']['boot'])
            self.assertTrue(any('7.3.7-wc+ -> 7.4.0-wc+' in n['result'] for n in report['notes']))


if __name__ == '__main__':
    if sys.argv[1:] == ['--write']:
        FIXTURES.mkdir(parents=True, exist_ok=True)
        for scenario, name in SCENARIOS.items():
            (FIXTURES/name).write_text(json.dumps(generate(scenario), indent=1, sort_keys=True) + '\n')
            print('wrote', FIXTURES/name)
    else:
        unittest.main()
