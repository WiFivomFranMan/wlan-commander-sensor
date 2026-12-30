#!/usr/bin/env python3
"""The hand-back: an update staged by 2.1.34's updater, which carries nothing.

The trial reads the intact previous slot. Nothing to carry commits directly;
something to carry copies this image's updater into the previous slot (new
files only, backed up, verified, restored on failure) and restarts once
uncommitted, so the previous slot stages the same update again with the owner's
changes. Real packages and APT need a real
system; here the decisions and every write are checked.
"""
import contextlib
import gzip
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT/'packaging/unified/runtime'
sys.path.insert(0, str(ROOT/'packaging/unified'))
sys.path.insert(0, str(RUNTIME))
import wc_base_manifest as base
import wc_userlayer as layer
import wc_handback as handback
import wc_ab

GENERATION = 'e' * 64
ARTIFACT_SHA = 'a' * 64
# 2.1.34's wc_ab.py, byte for byte as published.
OLD_WC_AB = Path(__file__).resolve().parent/'fixtures/wc_ab-2.1.34.py'
OLD_WC_AB_SHA = '3be5348a56bc3383d75113cf2826c334be72c432ac0021dce08cfb4edaa6af53'


def write(path, text, mode=0o644):
    path = Path(path); path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text); path.chmod(mode)
    return path


def stanza(name, version='1.0', arch='arm64'):
    return f'Package: {name}\nStatus: install ok installed\nVersion: {version}\nArchitecture: {arch}\n'


def tree(root):
    """Every path with kind, mode and content: 'byte-identical' made checkable."""
    found = {}
    for relative, path in base.walk(root):
        info = os.lstat(path)
        if os.path.islink(path):
            found[relative] = ('l', os.readlink(path))
        elif os.path.isdir(path):
            found[relative] = ('d', info.st_mode)
        else:
            found[relative] = ('f', info.st_mode, hashlib.sha256(Path(path).read_bytes()).hexdigest())
    return found


class Sensor:
    """A 2.1.34-shaped previous slot (no manifests, no records), its description
    as this image ships it, the running new slot's updater files and DATA."""

    def __init__(self, version='2.1.34'):
        self.temp = tempfile.TemporaryDirectory()
        t = self.t = Path(self.temp.name)
        self.old = t/'old'
        r = self.old
        write(r/'etc/wlan-commander-release', f'WC_VERSION={version}\nWC_LAYOUT=unified-ab-v2\n')
        write(r/'etc/nanorc', 'set tabsize 8\n')
        write(r/'etc/passwd', 'root:x:0:0:root:/root:/bin/bash\nwlanpi:x:1000:1000::/home/wlanpi:/bin/bash\n')
        write(r/'etc/group', 'root:x:0:\nwlanpi:x:1000:\n')
        write(r/'etc/shadow', 'root:*:1::::::\n', 0o640)
        write(r/'etc/gshadow', 'root:*::\n', 0o640)
        write(r/'usr/bin/tool', 'base tool\n', 0o755)
        write(r/'usr/local/lib/wc-unified/wc_ab.py', OLD_WC_AB.read_text())
        write(r/'var/lib/dpkg/status', stanza('base-files', '13') + '\n' + stanza('basepkg'))
        write(r/'var/lib/dpkg/info/basepkg.list', '/.\n/usr/bin/tool\n')
        write(r/'var/lib/apt/extended_states', '')
        (r/'etc/systemd/system/multi-user.target.wants').mkdir(parents=True)
        # The description this image ships for that release (base-images/<version>).
        self.bases = t/'bases'
        described = t/'describe'
        shutil.copytree(r, described, symlinks=True)
        base.write(described)
        (self.bases/'2.1.34').mkdir(parents=True)
        for name in base.OWN:
            shutil.copyfile(described/name, self.bases/'2.1.34'/Path(name).name)
        # The running new slot: its updater, as the hand-back copies it.
        self.lib = t/'new/usr/local/lib/wc-unified'
        for name in ('wc_ab.py', 'wc_userlayer.py', 'wc_handback.py', 'wc_base_manifest.py'):
            write(self.lib/name, (RUNTIME/name).read_text())
        for name in ('contract.py', 'layout.py', 'board_profile.py'):
            write(self.lib/name, (ROOT/'packaging/unified'/name).read_text())
        self.updater = write(t/'new/usr/local/sbin/wc-update',
                             (ROOT/'vendor/wlanpiplus/source-codes/kali-arm/bsp/scripts/wc-update').read_text(), 0o755)
        index = dict(schema=1, version='2.1.36', root_free_bytes=2048 * layer.MIB, dpkg_status=stanza('base-files', '13'),
                     accounts=dict(passwd=(r/'etc/passwd').read_text(), group=(r/'etc/group').read_text()))
        self.index = write(t/'boot/wc-base-index.json.gz', '')
        self.index.write_bytes(gzip.compress(json.dumps(index).encode()))
        self.manifest = write(t/'boot/wc-base-manifest.json.gz', '')
        self.manifest.write_bytes(gzip.compress(json.dumps(dict(schema=1, metadata_schema=1, entries={})).encode()))
        self.artifact = write(t/'data/updates/u.img.xz', 'signed update')
        write(t/'data/updates/u.img.xz.sig', 'signature')
        self.state = t/'data/user-layer'
        self.reboots, self.mounts = [], []
        self.installed = {}                       # what the fake APT solver installs

    def own_changes(self):
        """A package with a service, an /etc edit, /usr/local and /var/lib data."""
        r = self.old
        status = (r/'var/lib/dpkg/status').read_text()
        (r/'var/lib/dpkg/status').write_text(status + '\n' + stanza('redis-server', '5:8.0.2-3'))
        write(r/'var/lib/dpkg/info/redis-server.list', '/.\n/usr/bin/redis-server\n/lib/systemd/system/redis-server.service\n')
        write(r/'usr/bin/redis-server', 'redis', 0o755)
        write(r/'lib/systemd/system/redis-server.service', '[Service]\nExecStart=/usr/bin/redis-server\n')
        os.symlink('/lib/systemd/system/redis-server.service', r/'etc/systemd/system/multi-user.target.wants/redis-server.service')
        (r/'etc/nanorc').write_text('set tabsize 4\n')
        write(r/'usr/local/bin/hello.sh', '#!/bin/sh\necho hello\n', 0o755)
        write(r/'var/lib/myapp/data.txt', 'owner data\n')
        self.installed = {'redis-server': '5:8.0.2-3'}

    @contextlib.contextmanager
    def active(self):
        def mounted(device, filesystem, writable=False):
            @contextlib.contextmanager
            def context():
                self.mounts.append((device, writable))
                yield self.old
            return context()

        def fake_record(root=None):
            self.state.mkdir(parents=True, exist_ok=True)
            (self.state/'record.json').write_text(json.dumps(dict(cache=dict(complete=True, missing=[]))))

        solved = lambda status, sets: dict(install=dict(self.installed), purge=[], notes=[], conflicts=[], installed_kib=10)
        state = self.state
        with contextlib.ExitStack() as stack:
            for target, name, value in (
                    (layer, 'STATE', state), (layer, 'RECORD', state/'record.json'), (layer, 'DEBS', state/'debs'),
                    (layer, 'REPORT', state/'preflight.json'), (layer, 'CHOICES', state/'choices.json'),
                    (layer, 'ROLLBACKS', state/'rollbacks'), (layer, 'RECEIPTS', state/'receipts'),
                    (layer, 'OLDER_BASES', self.bases), (handback, 'BASES', self.bases),
                    (handback, 'STATUS', self.t/'data/wlan-commander/update/keeping-apps.json'),
                    (handback, 'REQUEST', state/'restage.json'), (handback, 'LIB', self.lib),
                    (handback, 'UPDATER', self.updater), (handback, 'INDEX', self.index),
                    (handback, 'MANIFEST', self.manifest), (handback, 'ROOT_MARGIN', 0),
                    (handback, 'BOOT_RECEIPT', self.t/'boot/wc-user-layer.json'),
                    (handback, 'LIVE_STATUS', write(self.t/'new/var/lib/dpkg/status', stanza('base-files', '13')))):
                stack.enter_context(patch.object(target, name, value))
            stack.enter_context(patch.object(layer, 'current_generation', return_value=GENERATION))
            stack.enter_context(patch.object(layer, 'version_gt', return_value=False))
            stack.enter_context(patch.object(layer, 'record', side_effect=fake_record))
            stack.enter_context(patch.object(layer, 'resolve', side_effect=solved))
            stack.enter_context(patch.object(layer, 'dashboards_needed', return_value=None))
            stack.enter_context(patch.object(handback, 'collect', return_value={'redis-server': 'dpkg-repack'}))
            stack.enter_context(patch.object(wc_ab, 'device_state', return_value=dict(inactive_root='/dev/mmcblk0p5')))
            stack.enter_context(patch.object(wc_ab, 'mounted', side_effect=mounted))
            stack.enter_context(patch.object(handback.os, 'sync'))
            stack.enter_context(patch.object(handback, 'fsync_dir'))
            yield

    def prepare(self):
        return handback.prepare(self.artifact, ARTIFACT_SHA, '2.1.36', reboot=lambda: self.reboots.append('hand-back'))

    def close(self):
        self.temp.cleanup()


def load_old_wc_ab():
    spec = importlib.util.spec_from_file_location('wc_ab_2_1_34', OLD_WC_AB)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Base(unittest.TestCase):
    def setUp(self):
        self.sensor = Sensor()
        self.addCleanup(self.sensor.close)


class StagedByTheOldUpdater(Base):
    def test_the_fixture_is_the_published_2_1_34_updater(self):
        self.assertEqual(hashlib.sha256(OLD_WC_AB.read_bytes()).hexdigest(), OLD_WC_AB_SHA)

    def stage_with_2_1_34(self):
        """2.1.34's own stage(), with only the block devices replaced."""
        old = load_old_wc_ab()
        t = self.sensor.t
        slot, boot = t/'slot', t/'slot-boot'
        written = []

        @contextlib.contextmanager
        def mounted(device, filesystem, writable=False):
            boot.mkdir(exist_ok=True)
            if not (boot/'cmdline.txt').exists():
                write(boot/'cmdline.txt', 'console=tty1 root=PARTUUID=77637632-05 wc.slot=A rootwait\n')
            yield boot

        state = dict(ab=True, active_set='A', default_set='A', is_tryboot=False, inactive_root='/dev/mmcblk0p6',
                     inactive_boot='/dev/mmcblk0p3', inactive_set='B', board='nanopi-zero2')
        with patch.object(old, 'STATE', t), patch.object(old, 'STAGED', t/'ab-staged.json'), \
             patch.object(old.wc_eeprom_guard, 'require_clear'), patch.object(old, 'boot_state', return_value=state), \
             patch.object(old, 'run'), patch.object(old, 'output', return_value='/dev/loop9'), \
             patch.object(old, 'inspect_ota', return_value=GENERATION), patch.object(old, 'mounted', side_effect=mounted), \
             patch.object(old.contract, 'load_manifest', return_value=dict(version='2.1.36', root_sha256=GENERATION,
                                                                           boot_tree_sha256='b')), \
             patch.object(old.contract, 'tree_hash', return_value='b'), \
             patch.object(old.subprocess, 'run', return_value=type('R', (), {'returncode': 1})()), \
             patch.object(old, 'write_ota_root', side_effect=lambda *a: (slot.mkdir(exist_ok=True), written.append('root'))), \
             patch.object(old, 'partition_digest', return_value=GENERATION), \
             patch.object(old, 'copy_partition', side_effect=lambda *a: written.append('boot')), \
             patch.object(old, 'persist_login'):
            old.stage(self.sensor.artifact)
        return json.loads((t/'ab-staged.json').read_text()), boot, written

    def test_an_update_staged_by_2_1_34_cannot_be_committed_without_the_owners_changes(self):
        self.sensor.own_changes()
        record, boot, written = self.stage_with_2_1_34()
        # What 2.1.34 leaves behind: the base written, nothing carried, no receipt.
        self.assertEqual(written, ['root', 'boot'])
        self.assertNotIn('user_layer', record)
        self.assertFalse((boot/'wc-user-layer.json').exists())
        with self.sensor.active():
            self.assertFalse((layer.RECEIPTS/f'{GENERATION}.json').exists())
            # The trial's commit decision: before the hand-back it found nothing
            # to check and committed, dropping redis-server and everything else.
            checks = layer.verify(GENERATION, wait=0)
            self.assertTrue(checks and not all(ok for _, ok, _ in checks), checks)
            # With it, the trial hands the update back instead.
            self.assertEqual(self.sensor.prepare()['state'], 'handing_back')


class HandBack(Base):
    def test_something_to_carry_hands_back_once_and_restages_with_this_updater(self):
        self.sensor.own_changes()
        before = tree(self.sensor.old)
        with self.sensor.active():
            result = self.sensor.prepare()
            self.assertEqual(result, dict(state='handing_back', message='Restarting to keep your apps (restart 1 of 2)'))
            self.assertEqual(self.sensor.reboots, ['hand-back'])
            # The previous slot was read first and written only once it was decided.
            self.assertEqual([w for _, w in self.sensor.mounts], [False, True])
            home = f'{layer.HANDBACK_TREE}/{GENERATION[:16]}'
            after = tree(self.sensor.old)
            added = sorted(set(after) - set(before))
            self.assertTrue(all(p.startswith((layer.HANDBACK_TREE, handback.UNIT, 'etc/systemd/system/wc-update-confirm'))
                                for p in added), added)
            self.assertEqual({p: before[p] for p in before}, {p: after[p] for p in before})   # nothing replaced
            for name in ('wc_ab.py', 'wc_userlayer.py', 'wc_handback.py', 'contract.py'):
                self.assertEqual((self.sensor.old/home/'lib'/name).read_bytes(), (self.sensor.lib/name).read_bytes())
            self.assertEqual(os.readlink(self.sensor.old/home/'bin/update-alternate-partition'), '../lib/wc_ab.py')
            self.assertTrue((self.sensor.old/home/'base-images/2.1.34/base-manifest.json.gz').is_file())
            unit = (self.sensor.old/handback.UNIT).read_text()
            self.assertIn(f'ExecStart=/usr/bin/python3 -B /{home}/lib/wc_handback.py restage', unit)
            self.assertIn('After=wc-update-confirm.service', unit)
            self.assertEqual(os.readlink(self.sensor.old/handback.WANTS), '/' + handback.UNIT)
            request = json.loads(handback.REQUEST.read_text())
            self.assertEqual((request['generation'], request['sha256'], request['home']), (GENERATION, ARTIFACT_SHA, '/' + home))
            status = json.loads(handback.STATUS.read_text())
            self.assertEqual((status['state'], status['step'], status['steps'], status['rollback']), ('restarting', 1, 2, False))
            self.assertEqual(status['carried']['packages'], 1)
            # The hand-back is not the owner's: it is never carried, from either side.
            changes = layer.delta(self.sensor.old, base.load(self.sensor.bases/'2.1.34/base-manifest.json.gz'), {'redis-server'})
            carried = [c['path'] for c in changes['etc'] + changes['files'] + changes['var']]
            self.assertFalse([p for p in carried if 'handback' in p or 'restage' in p or 'wc-update-confirm' in p], carried)
            self.assertIn('etc/nanorc', carried); self.assertIn('usr/local/bin/hello.sh', carried)
            self.assertIn('var/lib/myapp/data.txt', carried)
            self.assertIn('etc/systemd/system/multi-user.target.wants/redis-server.service', carried)

            # Restart 1: the firmware returns to the previous slot, whose unit runs
            # the copied updater against the same artifact.
            calls = []

            def updater(argv, capture_output, text, env):
                calls.append((argv[4:], env))
                if argv[4] == 'stage':
                    # What the copied wc_ab.stage does there: the full carry-over,
                    # ending in the generation's receipt on DATA.
                    plan = layer.preflight(json.loads(gzip.decompress(self.sensor.index.read_bytes())),
                                           json.loads(gzip.decompress(self.sensor.manifest.read_bytes())),
                                           ARTIFACT_SHA, live=self.sensor.old)
                    self.assertEqual(plan['install'], {'redis-server': '5:8.0.2-3'})
                    layer.RECEIPTS.mkdir(parents=True, exist_ok=True)
                    (layer.RECEIPTS/f'{GENERATION}.json').write_text(json.dumps(dict(schema=1, metadata_protocol=layer.METADATA_PROTOCOL, generation=GENERATION, artifact_sha256=ARTIFACT_SHA, packages=plan['install'], units={})))
                    out = dict(state='ready')
                else:
                    out = dict(state='installing')
                return type('R', (), dict(stdout=json.dumps(out) + '\n', stderr='', returncode=0))()

            not_trial = lambda: dict(is_tryboot=False, active_set='A', default_set='A')
            with patch.object(handback, 'sha', return_value=ARTIFACT_SHA), patch.object(handback, 'wait_until_idle'):
                handback.restage(boot_state=not_trial, run=updater)
            self.assertEqual([c[0][:2] for c in calls], [['stage', str(self.sensor.artifact)], ['install']])
            self.assertEqual(calls[0][0][2:], ['--sha256', ARTIFACT_SHA, '--version', '2.1.36',
                                               '--signature', str(self.sensor.artifact) + '.sig'])
            env = calls[0][1]
            self.assertEqual(env['WC_UPDATE_FLASH'], f'/{home}/bin/update-alternate-partition')
            self.assertEqual(env['WC_UPDATE_TRYBOOT'], f'/{home}/bin/tryboot-alternate')
            self.assertEqual(env['WC_USERLAYER_BASES'], f'/{home}/base-images')
            self.assertEqual(env['WC_UPDATE_RESUMED_INSTALL'], '1')
            self.assertEqual(json.loads(handback.STATUS.read_text())['state'], 'installing')

            # Restart 2: the new slot's trial now has its receipt and proceeds.
            self.assertEqual(self.sensor.prepare()['state'], 'ready')
            self.assertEqual(json.loads(handback.STATUS.read_text())['state'], 'confirming')
            self.assertFalse(handback.REQUEST.exists())
            handback.finish(GENERATION)
            self.assertEqual(json.loads(handback.STATUS.read_text())['state'], 'done')
            self.assertEqual(self.sensor.reboots, ['hand-back'])        # one hand-back restart, ever

    def test_nothing_to_carry_commits_directly_without_touching_the_previous_slot(self):
        before = tree(self.sensor.old)
        with self.sensor.active():
            self.assertEqual(self.sensor.prepare()['state'], 'ready')
            self.assertEqual(self.sensor.reboots, [])
            self.assertEqual([w for _, w in self.sensor.mounts], [False])
            self.assertEqual(tree(self.sensor.old), before)
            self.assertFalse(handback.REQUEST.exists())
            self.assertEqual(json.loads(handback.STATUS.read_text())['state'], 'not_needed')
            with patch.object(layer, 'dpkg_records', return_value={}), \
                 patch.object(layer, 'run', return_value=type('R', (), {'returncode': 0, 'stdout': '', 'stderr': ''})()):
                checks = layer.verify(GENERATION, wait=0)
            self.assertTrue(checks and all(ok for _, ok, _ in checks), checks)

    def test_empty_directories_alone_are_not_worth_a_restart(self):
        # root/.ssh, var/lib/udisks2 and wc_orb's
        # home/orb.before-commander, all empty, would make the update hand back while
        # the report (files only) showed nothing carried.
        for directory in ('root/.ssh', 'var/lib/udisks2', 'home/orb.before-commander'):
            (self.sensor.old/directory).mkdir(parents=True)
        before = tree(self.sensor.old)
        with self.sensor.active():
            result = self.sensor.prepare()
            self.assertEqual(result['state'], 'ready', result)
            self.assertEqual(json.loads(handback.STATUS.read_text())['state'], 'not_needed')
        self.assertEqual((self.sensor.reboots, tree(self.sensor.old)), ([], before))

    def test_a_file_inside_a_new_directory_still_hands_back(self):
        write(self.sensor.old/'var/lib/udisks2/owner.conf', 'mine\n')
        with self.sensor.active():
            self.assertEqual(self.sensor.prepare()['state'], 'handing_back')

    def test_a_failure_mid_write_restores_the_previous_slot_byte_for_byte(self):
        self.sensor.own_changes()
        # Something already at one of the paths, so the restore has a backup to put back.
        write(self.sensor.old/handback.UNIT, '[Unit]\nDescription=already here\n')
        before = tree(self.sensor.old)
        real, count = handback.write_one, []

        def failing(*args):
            count.append(1)
            if len(count) == 6:
                raise OSError(28, 'No space left on device')
            return real(*args)

        with self.sensor.active(), patch.object(handback, 'write_one', side_effect=failing):
            result = self.sensor.prepare()
            self.assertEqual(result['state'], 'failed')
            self.assertIn('could not prepare the previous system to keep your apps', result['message'])
            self.assertEqual(tree(self.sensor.old), before)
            self.assertEqual(self.sensor.reboots, [])
            self.assertFalse(handback.REQUEST.exists())
            status = json.loads(handback.STATUS.read_text())
            self.assertEqual((status['state'], status['rollback']), ('failed', True))
            # The confirm's checks then fail and take exactly one reboot, ever.
            checks = layer.verify(GENERATION, wait=0)
            self.assertEqual([ok for _, ok, _ in checks], [False])
            self.assertIn('could not prepare the previous system', checks[0][2])
            reboots = []
            first = layer.rollback(GENERATION, [checks[0][0]], reboot=lambda: reboots.append(1))
            layer.rollback(GENERATION, [checks[0][0]], reboot=lambda: reboots.append(1))
            self.assertEqual(reboots, [1])
            self.assertTrue(first['message'].startswith('Update rolled back: could not prepare the previous system'))

    def test_copied_files_that_do_not_verify_are_removed_again(self):
        self.sensor.own_changes()
        before = tree(self.sensor.old)
        with self.sensor.active(), patch.object(handback, 'matches', side_effect=lambda r, rel, k, s: 'wc_ab.py' not in rel):
            result = self.sensor.prepare()
            self.assertEqual(result['state'], 'failed')
            self.assertIn('do not match this image', result['message'])
            self.assertEqual(tree(self.sensor.old), before)

    def test_an_undescribed_release_rolls_back_and_names_the_supported_one(self):
        self.sensor.own_changes()
        (self.sensor.old/'etc/wlan-commander-release').write_text('WC_VERSION=2.1.20\n')
        before = tree(self.sensor.old)
        with self.sensor.active():
            result = self.sensor.prepare()
            self.assertEqual(result['message'], "Update rolled back: can't identify your changes on 2.1.20; "
                                                'update from 2.1.34 first')
            self.assertEqual(tree(self.sensor.old), before)
            self.assertEqual(self.sensor.reboots, [])

    def test_a_held_update_is_not_handed_back(self):
        self.sensor.own_changes()
        before = tree(self.sensor.old)
        conflict = dict(id='package:redis-server', kind='package', item='redis-server', reason='redis-server : Depends: libjemalloc3')
        with self.sensor.active(), patch.object(layer, 'resolve', return_value=dict(
                install={}, purge=[], notes=[], conflicts=[conflict], installed_kib=0)):
            result = self.sensor.prepare()
        self.assertEqual(result['message'], 'Update rolled back: update held: redis-server : Depends: libjemalloc3')
        self.assertEqual(tree(self.sensor.old), before)
        self.assertEqual(self.sensor.reboots, [])

    def test_a_layer_carried_at_staging_is_never_handed_back(self):
        self.sensor.own_changes()
        receipt = dict(schema=1, metadata_protocol=layer.METADATA_PROTOCOL, generation=GENERATION, artifact_sha256=ARTIFACT_SHA, packages={'redis-server': '5:8.0.2-3'}, units={})
        write(self.sensor.t/'boot/wc-user-layer.json', json.dumps(receipt))      # staged by this updater
        before = tree(self.sensor.old)
        with self.sensor.active():
            self.assertEqual(self.sensor.prepare()['state'], 'ready')
            self.assertEqual(json.loads((layer.RECEIPTS/f'{GENERATION}.json').read_text()), receipt)
        self.assertEqual((self.sensor.mounts, self.sensor.reboots), ([], []))
        self.assertEqual(tree(self.sensor.old), before)

    def test_old_carry_receipt_requires_fixed_updater_handback(self):
        self.sensor.own_changes()
        old = dict(schema=1, generation=GENERATION, artifact_sha256=ARTIFACT_SHA,
                   packages={'redis-server': '5:8.0.2-3'}, units={})
        with self.sensor.active():
            write(layer.RECEIPTS/f'{GENERATION}.json', json.dumps(old))
            write(handback.BOOT_RECEIPT, json.dumps(old))
            result = self.sensor.prepare()
            self.assertEqual(result['state'], 'handing_back', result)
            self.assertEqual(self.sensor.reboots, ['hand-back'])
            self.assertEqual(json.loads(handback.REQUEST.read_text())['sha256'], ARTIFACT_SHA)
            self.assertEqual(json.loads((layer.RECEIPTS/f'{GENERATION}.json').read_text()), old)

    def test_mismatched_artifact_receipt_cannot_skip_handback(self):
        self.sensor.own_changes()
        receipt = dict(schema=1, metadata_protocol=layer.METADATA_PROTOCOL,
                       generation=GENERATION, artifact_sha256='b'*64, packages={}, units={})
        with self.sensor.active():
            write(layer.RECEIPTS/f'{GENERATION}.json', json.dumps(receipt))
            self.assertEqual(self.sensor.prepare()['state'], 'handing_back')
            self.assertEqual(self.sensor.reboots, ['hand-back'])

    def test_one_hand_back_per_generation_never_a_loop(self):
        self.sensor.own_changes()
        with self.sensor.active():
            self.assertEqual(self.sensor.prepare()['state'], 'handing_back')
            # The previous slot restaged without a receipt somehow, and the trial is
            # back: every automatic step is in progress, so this is a loop.
            for state in handback.IN_PROGRESS:
                handback.set_status(state, GENERATION)
                result = self.sensor.prepare()
                self.assertEqual(result['state'], 'failed')
                self.assertIn('handed back once', result['message'])
            self.assertEqual(self.sensor.reboots, ['hand-back'])
            # A finished failure followed by the owner starting the install again is not.
            handback.set_status('failed', GENERATION)
            self.assertEqual(self.sensor.prepare()['state'], 'handing_back')


class Restage(Base):
    def run_restage(self, status, **request):
        value = dict(schema=1, generation=GENERATION, artifact=str(self.sensor.artifact), sha256=ARTIFACT_SHA,
                     version='2.1.36', signature='s', home='/usr/local/lib/wc-handback/x', attempts=0)
        value.update(request)
        layer.atomic(handback.REQUEST, json.dumps(value))
        if status:
            handback.set_status(status, GENERATION)
        calls = []
        run = lambda argv, **kw: calls.append(argv) or type('R', (), dict(stdout='{"state": "ready"}', stderr=''))()
        with patch.object(handback, 'sha', return_value=ARTIFACT_SHA), patch.object(handback, 'wait_until_idle'):
            result = handback.restage(boot_state=lambda: dict(is_tryboot=False, active_set='A', default_set='A'), run=run)
        return result, calls

    def test_back_after_the_second_restart_uncommitted_is_final(self):
        with self.sensor.active():
            layer.ROLLBACKS.mkdir(parents=True)
            (layer.ROLLBACKS/'last.json').write_text(json.dumps(dict(generation=GENERATION,
                                                     message='Update rolled back: user services as before')))
            result, calls = self.run_restage('confirming')
            self.assertEqual(calls, [])
            self.assertEqual(result['message'], 'Update rolled back: user services as before')
            self.assertFalse(handback.REQUEST.exists())

    def test_an_interrupted_restage_is_retried_once_then_stops(self):
        with self.sensor.active():
            _, calls = self.run_restage('restaging', attempts=1)
            self.assertEqual(len(calls), 2)                      # stage, then install
            result, calls = self.run_restage('restaging', attempts=2)
            self.assertEqual(calls, [])
            self.assertIn('interrupted too many times', result['message'])

    def test_nothing_happens_during_a_trial_or_without_a_request(self):
        with self.sensor.active():
            self.assertIsNone(handback.restage(boot_state=lambda: dict(is_tryboot=False, active_set='A', default_set='A')))
            layer.atomic(handback.REQUEST, json.dumps(dict(generation=GENERATION)))
            self.assertIsNone(handback.restage(boot_state=lambda: dict(is_tryboot=True, active_set='B', default_set='A')))
            self.assertTrue(handback.REQUEST.exists())

    def test_a_held_restage_reports_why_and_stops(self):
        with self.sensor.active():
            layer.atomic(handback.REQUEST, json.dumps(dict(generation=GENERATION, artifact=str(self.sensor.artifact),
                                                           sha256=ARTIFACT_SHA, version='2.1.36', signature='s',
                                                           home='/h', attempts=0)))
            run = lambda argv, **kw: type('R', (), dict(stdout='{"state": "failed", "reason": "update held: x"}', stderr=''))()
            with patch.object(handback, 'sha', return_value=ARTIFACT_SHA), patch.object(handback, 'wait_until_idle'):
                result = handback.restage(boot_state=lambda: dict(is_tryboot=False, active_set='A', default_set='A'), run=run)
            self.assertEqual(result['message'], 'Update rolled back: update held: x')
            self.assertFalse(handback.REQUEST.exists())

    def test_the_restage_waits_for_a_running_capture(self):
        import wc_resources
        calls = []

        def broker(request):
            calls.append(request['op'])
            if request['op'] == 'acquire' and calls.count('acquire') < 3:
                raise wc_resources.BusyError('capture running')
            return {'token': 't'}
        with patch.object(wc_resources, 'call', side_effect=broker):
            handback.wait_until_idle(poll=0)
        self.assertEqual(calls, ['acquire', 'acquire', 'acquire', 'release'])


class Collect(unittest.TestCase):
    def test_offline_first_cache_then_old_archives_then_dpkg_repack(self):
        with tempfile.TemporaryDirectory() as temp:
            t = Path(temp)
            old, debs = t/'old', t/'data/user-layer/debs'
            write(debs/layer.deb_name('cached', '1', 'arm64'), 'c')
            write(old/'var/cache/apt/archives'/layer.deb_name('archived', '2', 'arm64'), 'a')
            built = []

            def repack(package, architecture, root):
                work = t/'data/user-layer'/('.repack-' + package)
                built.append((package, root))
                return write(work/f'{package}.deb', 'r'), work
            sets = dict(user={'cached': ('1', 'arm64'), 'archived': ('2', 'arm64')}, deps={'repacked': ('3', 'all')},
                        upgraded={})
            with patch.object(layer, 'STATE', t/'data/user-layer'), patch.object(layer, 'DEBS', debs), \
                 patch.object(layer, 'DATA_FLOOR', 0), patch.object(layer, 'matches_installed', return_value=True), \
                 patch.object(handback, 'repack', side_effect=repack):
                sources = handback.collect(sets, old)
            self.assertEqual(sources, {'cached': 'cache', 'archived': 'old archives', 'repacked': 'dpkg-repack'})
            self.assertEqual(built, [('repacked', old)])
            self.assertTrue((debs/layer.deb_name('repacked', '3', 'all')).is_file())


if __name__ == '__main__':
    unittest.main()
