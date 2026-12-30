#!/usr/bin/env python3
"""OTA user-layer carry-over: record, delta, /etc merge, accounts, preflight, staging, rollback."""
import gzip
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT/'packaging/unified/runtime'
sys.path.insert(0, str(ROOT/'packaging/unified'))
sys.path.insert(0, str(RUNTIME))
import wc_base_manifest as base
import wc_userlayer as layer


def setUpModule():
    # The runtime is Linux-only. Keep the existing non-xattr smoke tests usable
    # on build Macs whose Python omits this API; real xattr tests run on Linux.
    if not hasattr(os, 'listxattr'):
        shim = patch.object(os, 'listxattr', return_value=[], create=True)
        shim.start();unittest.addModuleCleanup(shim.stop)


def stanza(name, version='1.0', arch='arm64'):
    return f'Package: {name}\nStatus: install ok installed\nVersion: {version}\nArchitecture: {arch}\n'


def write(path, text, mode=0o644):
    path = Path(path); path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text); path.chmod(mode)
    return path


class Root:
    """A tiny base root, described exactly as build-image.py describes one."""

    def __init__(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name)/'root'
        r = self.path
        write(r/'etc/wlan-commander-release', 'WC_VERSION=2.1.36\n')
        write(r/'etc/nanorc', 'set tabsize 8\nset autoindent\n')
        write(r/'etc/motd', 'Welcome\n')
        write(r/'etc/untouched.conf', 'a=1\n')
        # Debian's default, which Armbian's armbian-zram-config edits at every boot.
        write(r/'etc/systemd/journald.conf', '[Journal]\n#Storage=auto\n#SystemMaxUse=\n#SystemKeepFree=\n')
        write(r/'etc/hostname', 'wlanpi\n')
        write(r/'etc/passwd', 'root:x:0:0:root:/root:/bin/bash\nwlanpi:x:1000:1000::/home/wlanpi:/bin/bash\n')
        write(r/'etc/group', 'root:x:0:\nwlanpi:x:1000:\n')
        write(r/'etc/shadow', 'root:*:1::::::\nwlanpi:$y$x:1::::::\n', 0o640)
        write(r/'etc/gshadow', 'root:*::\nwlanpi:!::\n', 0o640)
        write(r/'usr/bin/tool', 'base tool\n', 0o755)
        write(r/'usr/local/lib/wc-unified/wc_portal.py', 'base\n')
        (r/'var/lib/basepkg').mkdir(parents=True)
        (r/'var/lib/dpkg/info').mkdir(parents=True)
        write(r/'var/lib/dpkg/status', stanza('base-files', '13') + '\n' + stanza('basepkg'))
        write(r/'var/lib/dpkg/info/basepkg.list', '/.\n/var/lib/basepkg\n/usr/bin/tool\n')
        write(r/'var/lib/apt/extended_states', '')
        os.symlink('/lib/systemd/system/ssh.service', write(r/'etc/systemd/system/multi-user.target.wants/.keep', '').parent/'ssh.service')
        base.write(r)

    def manifest(self):
        return base.load(self.path/base.MANIFEST)

    def close(self):
        self.temp.cleanup()


class Description(unittest.TestCase):
    def setUp(self):
        self.root = Root()
        self.addCleanup(self.root.close)

    def test_a_pristine_root_has_no_user_changes(self):
        changes = layer.delta(self.root.path, self.root.manifest(), set())
        self.assertEqual(changes, dict(etc=[], files=[], var=[], reported=[]))

    def test_the_runtime_names_no_unclassified_etc_path(self):
        # Every /etc path the runtime writes or reads must be classified, or a
        # first boot would report Commander's own files as the owner's edits.
        known = layer.GENERATED | layer.READ_ONLY_ETC | set(layer.ACCOUNTS) | set(layer.BASE_RUNTIME_EDITS)
        found = set()
        for path in list(RUNTIME.glob('*.py')) + [RUNTIME/n for n in ('wc-board-setup', 'initramfs-data', 'wc-persist-login')]:
            for match in re.findall(r"['\"\s](/etc/[A-Za-z0-9_.+@/-]+)", path.read_text()):
                found.add(match.lstrip('/').rstrip('.'))
        unclassified = sorted(p for p in found if p not in known and not p.startswith(layer.GENERATED_PREFIXES)
                              and not any(p == k or k.startswith(p + '/') for k in known))
        self.assertEqual(unclassified, [])



class AptTimers(unittest.TestCase):
    """The base masks unattended upgrades (apt_timers); only the owner undoing that is theirs."""

    def setUp(self):
        sys.path.insert(0, str(ROOT/'packaging/unified'))
        import apt_timers
        self.units = apt_timers.UNITS
        self.root = Root(); self.addCleanup(self.root.close)
        r = self.root.path
        os.symlink('/usr/lib/systemd/system/apt-daily.timer', write(r/'etc/systemd/system/timers.target.wants/.keep', '').parent/'apt-daily.timer')
        apt_timers.install(r)
        base.write(r)
        self.old_etc = (r/base.ETC).read_bytes()

    def changes(self):
        return [(c['path'], c['change']) for c in layer.delta(self.root.path, self.root.manifest(), set(), self.old_etc)['etc']]

    def test_the_base_masks_are_not_the_owners_edit(self):
        self.assertEqual(self.changes(), [])

    def test_an_owner_who_unmasks_and_enables_them_has_that_carried(self):
        r = self.root.path
        (r/'etc/systemd/system/apt-daily-upgrade.timer').unlink()                     # systemctl unmask
        (r/'etc/systemd/system/apt-daily-upgrade.service').unlink()
        os.symlink('/usr/lib/systemd/system/apt-daily-upgrade.timer',
                   r/'etc/systemd/system/timers.target.wants/apt-daily-upgrade.timer')  # systemctl enable
        self.assertEqual(sorted(self.changes()), [
            ('etc/systemd/system/apt-daily-upgrade.service', 'deleted'),
            ('etc/systemd/system/apt-daily-upgrade.timer', 'deleted'),
            ('etc/systemd/system/timers.target.wants/apt-daily-upgrade.timer', 'added')])
        # Staged into a new image that masks them again: the owner's choice wins.
        slot = Path(self.root.temp.name)/'slot'
        shutil.copytree(r/'etc', slot/'etc', symlinks=True)
        for unit in ('apt-daily-upgrade.timer', 'apt-daily-upgrade.service'):
            os.symlink('/dev/null', slot/'etc/systemd/system'/unit)
        (slot/'etc/systemd/system/timers.target.wants/apt-daily-upgrade.timer').unlink()
        report = []
        for path, change in self.changes():
            layer.merge_etc(dict(path=path, change=change), self.old_etc, r, slot, report)
        self.assertFalse((slot/'etc/systemd/system/apt-daily-upgrade.timer').is_symlink())
        self.assertFalse((slot/'etc/systemd/system/apt-daily-upgrade.service').is_symlink())
        self.assertEqual(os.readlink(slot/'etc/systemd/system/timers.target.wants/apt-daily-upgrade.timer'),
                         '/usr/lib/systemd/system/apt-daily-upgrade.timer')
        self.assertEqual(os.readlink(slot/'etc/systemd/system/apt-daily.timer'), '/dev/null')   # untouched mask stays

class Delta(unittest.TestCase):
    def setUp(self):
        self.root = Root()
        self.addCleanup(self.root.close)
        r = self.root.path
        (r/'etc/nanorc').write_text('set tabsize 4\nset autoindent\n')       # edited
        write(r/'etc/myapp.conf', 'mine\n')                                   # added
        (r/'etc/motd').unlink()                                               # deleted
        (r/'etc/hostname').write_text('sensor-17\n')                          # Commander's own file
        write(r/'usr/local/bin/backup.sh', '#!/bin/sh\n', 0o755)              # added script
        write(r/'var/lib/myapp/data.db', 'rows')                              # unowned data
        write(r/'var/lib/basepkg/state', 'regenerated')                       # base package state
        write(r/'var/lib/userpkg/data', 'user package data')                  # user package data
        write(r/'var/lib/dpkg/info/userpkg.list', '/.\n/var/lib/userpkg\n/usr/bin/userpkg\n')
        write(r/'usr/bin/userpkg', 'user', 0o755)
        (r/'usr/bin/tool').write_text('patched tool\n')                       # modified base file
        os.symlink('/etc/systemd/system/myapp.service', r/'etc/systemd/system/multi-user.target.wants/myapp.service')
        self.changes = layer.delta(r, self.root.manifest(), {'userpkg'})

    def test_etc_edits_additions_deletions_and_enablement_are_found(self):
        self.assertEqual(sorted((c['path'], c['change']) for c in self.changes['etc']),
                         [('etc/motd', 'deleted'), ('etc/myapp.conf', 'added'), ('etc/nanorc', 'modified'),
                          ('etc/systemd/system/multi-user.target.wants/myapp.service', 'added')])

    def test_added_files_and_package_data_are_carried_but_base_state_is_not(self):
        self.assertIn('usr/local/bin/backup.sh', [f['path'] for f in self.changes['files']])
        var = [f['path'] for f in self.changes['var']]
        self.assertIn('var/lib/myapp/data.db', var)
        self.assertIn('var/lib/userpkg/data', var)
        self.assertNotIn('var/lib/basepkg/state', var)
        self.assertNotIn('usr/bin/userpkg', [f['path'] for f in self.changes['files']])    # dpkg reinstalls it

    def test_regenerated_bytecode_is_never_carried(self):
        write(self.root.path/'usr/local/lib/wc-unified/__pycache__/wc_portal.cpython-313.pyc', 'stale')
        changes = layer.delta(self.root.path, self.root.manifest(), set())
        self.assertNotIn('usr/local/lib/wc-unified/__pycache__/wc_portal.cpython-313.pyc', [f['path'] for f in changes['files']])

    def test_a_modified_base_file_is_reported_not_carried(self):
        self.assertIn('usr/bin/tool', [r['path'] for r in self.changes['reported']])

    @unittest.skipUnless(hasattr(os, 'setxattr'), 'Extended attributes required')
    def test_attribute_only_edits_are_detected_even_with_unchanged_content_and_time(self):
        root = self.root.path
        before = base.generate(root)
        source = root/'etc/untouched.conf';original_time = source.stat().st_mtime_ns
        os.setxattr(source, 'user.wc-qa', b'owner setting')
        self.assertEqual(source.stat().st_mtime_ns, original_time)
        with self.assertRaisesRegex(ValueError, 'Image extended attributes differ'):
            base.verify_metadata(root, before)
        changes = layer.delta(root, before, set())
        self.assertIn(dict(path='etc/untouched.conf', change='modified'), changes['etc'])
        with_attribute = base.generate(root)
        base.verify_metadata(root, with_attribute)
        os.removexattr(source, 'user.wc-qa')
        changes = layer.delta(root, with_attribute, set())
        self.assertIn(dict(path='etc/untouched.conf', change='modified'), changes['etc'])

    @unittest.skipUnless(hasattr(os, 'setxattr'), 'Extended attributes required')
    def test_legacy_unknown_attributes_are_held_before_recording_or_slot_writes(self):
        root = self.root.path;old = base.generate(root)
        for entry in old['entries'].values():del entry[7:]
        source = root/'etc/untouched.conf';os.setxattr(source, 'user.wc-qa', b'owner setting')
        new = base.generate(root)
        # Matching actual metadata is safe despite a legacy description.
        layer.require_legacy_metadata_baseline(root, old, new)
        new['entries']['etc/untouched.conf'][7] = {}
        with self.assertRaisesRegex(ValueError, 'verified original metadata description'):
            layer.require_legacy_metadata_baseline(root, old, new)
        os.removexattr(source, 'user.wc-qa')
        new['entries']['etc/untouched.conf'][7] = {'user.wc-qa': 'bmV3IGRlZmF1bHQ='}
        with self.assertRaisesRegex(ValueError, 'verified original metadata description'):
            layer.require_legacy_metadata_baseline(root, old, new)
        (root/base.MANIFEST).write_bytes(gzip.compress(json.dumps(old).encode()))
        with patch.object(layer, 'record', side_effect=AssertionError('recording started before metadata admission')):
            with self.assertRaisesRegex(ValueError, 'verified original metadata description'):
                layer.preflight({}, new, 'a'*64, live=root)


class BaseRuntimeWrites(unittest.TestCase):
    """What the base image's own runtime writes on every booted sensor is not the owner's.

    A sensor whose only differences are these two has nothing to carry.
    """

    def setUp(self):
        self.root = Root(); self.addCleanup(self.root.close)
        self.old_etc = (self.root.path/base.ETC).read_bytes()
        self.journald = self.root.path/'etc/systemd/journald.conf'

    def etc_paths(self):
        return [c['path'] for c in layer.delta(self.root.path, self.root.manifest(), set(), self.old_etc)['etc']]

    def test_wc_thermal_history_is_commanders_not_the_owners(self):
        write(self.root.path/'var/lib/wlan-commander/thermal/20261017-11.jsonl', '{"schema":1}\n')
        changes = layer.delta(self.root.path, self.root.manifest(), set(), self.old_etc)
        self.assertEqual([v['path'] for v in changes['var']], [])

    def test_armbian_zram_configs_journald_edit_is_not_the_owners(self):
        # armbian-zram-config: sed -i "s/.*SystemMaxUse=$/SystemMaxUse=20M/" /etc/systemd/journald.conf
        self.journald.write_text('[Journal]\n#Storage=auto\nSystemMaxUse=20M\n#SystemKeepFree=\n')
        self.assertEqual(self.etc_paths(), [])

    @unittest.skipUnless(hasattr(os, 'setxattr'), 'Extended attributes required')
    def test_runtime_content_normalization_does_not_hide_owner_attributes(self):
        self.journald.write_text('[Journal]\n#Storage=auto\nSystemMaxUse=20M\n#SystemKeepFree=\n')
        os.setxattr(self.journald, 'user.wc-qa', b'owner metadata')
        self.assertEqual(self.etc_paths(), ['etc/systemd/journald.conf'])

    def test_a_different_limit_is_the_owners_and_is_carried(self):
        self.journald.write_text('[Journal]\n#Storage=auto\nSystemMaxUse=50M\n#SystemKeepFree=\n')
        self.assertEqual(self.etc_paths(), ['etc/systemd/journald.conf'])

    def test_an_owner_edit_beside_armbians_is_carried(self):
        self.journald.write_text('[Journal]\nStorage=volatile\nSystemMaxUse=20M\n#SystemKeepFree=\n')
        self.assertEqual(self.etc_paths(), ['etc/systemd/journald.conf'])

    def test_without_the_base_etc_nothing_is_assumed(self):
        # A caller that cannot show the base content gets the edit reported, never hidden.
        self.journald.write_text('[Journal]\n#Storage=auto\nSystemMaxUse=20M\n#SystemKeepFree=\n')
        self.assertEqual([c['path'] for c in layer.delta(self.root.path, self.root.manifest(), set())['etc']],
                         ['etc/systemd/journald.conf'])

    def test_commanders_orb_backups_and_device_info_are_not_the_owners(self):
        # wc_orb's migration backups (made on an earlier boot, numbered when one
        # exists) and wc-board-setup's /home/.device-info. Carrying the backup
        # would stop wc-console-boot.
        for directory in ('home/orb.before-commander', 'home/orb.before-commander.1'):
            write(self.root.path/directory/'sensor-key', 'old identity')
        write(self.root.path/'home/.device-info', 'model=nanopi')
        changes = layer.delta(self.root.path, self.root.manifest(), set(), self.old_etc)
        self.assertEqual([f['path'] for f in changes['files'] if f['path'] != 'home'], [])

    def test_an_owners_file_under_home_orb_is_still_carried(self):
        write(self.root.path/'home/orb/notes.txt', 'mine')
        write(self.root.path/'home/orb.before-commanderx/notes.txt', 'mine too')
        changes = layer.delta(self.root.path, self.root.manifest(), set(), self.old_etc)
        paths = [f['path'] for f in changes['files']]
        self.assertIn('home/orb/notes.txt', paths)
        self.assertIn('home/orb.before-commanderx/notes.txt', paths)

    def test_owner_data_beside_commanders_is_still_carried(self):
        write(self.root.path/'var/lib/myapp/state.db', 'rows')
        write(self.root.path/'var/lib/wlan-commander/thermal/x.jsonl', '{}\n')
        changes = layer.delta(self.root.path, self.root.manifest(), set(), self.old_etc)
        self.assertEqual(sorted(v['path'] for v in changes['var']), ['var/lib/myapp', 'var/lib/myapp/state.db'])


class EtcMerge(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.live, self.slot = Path(self.temp.name)/'live', Path(self.temp.name)/'slot'
        for root in (self.live, self.slot):
            write(root/'etc/keep', 'x\n')
        old = Path(self.temp.name)/'old'
        write(old/'etc/nanorc', 'one\ntwo\nthree\nfour\nfive\n')
        write(old/'etc/clash.conf', 'value=1\n')
        write(old/'etc/untouched.conf', 'a=1\n')
        write(old/'etc/motd', 'Welcome\n')
        import io, tarfile
        raw = io.BytesIO()
        with tarfile.open(fileobj=raw, mode='w') as archive:
            for path in sorted(old.rglob('*')):
                archive.add(path, arcname=str(path.relative_to(old)), recursive=False)
        self.old = gzip.compress(raw.getvalue())
        self.report = []

    def merge(self, path, change='modified'):
        layer.merge_etc(dict(path=path, change=change), self.old, self.live, self.slot, self.report)
        return (self.slot/path).read_text() if (self.slot/path).exists() else None

    def test_untouched_files_take_the_new_default(self):
        write(self.slot/'etc/untouched.conf', 'a=2\n')
        self.assertEqual((self.slot/'etc/untouched.conf').read_text(), 'a=2\n')   # not in the delta at all

    def test_an_edit_only_the_owner_made_is_kept(self):
        write(self.live/'etc/clash.conf', 'value=7\n')
        write(self.slot/'etc/clash.conf', 'value=1\n')
        self.assertEqual(self.merge('etc/clash.conf'), 'value=7\n')

    def test_separate_edits_by_owner_and_image_are_merged(self):
        write(self.live/'etc/nanorc', 'ONE\ntwo\nthree\nfour\nfive\n')
        write(self.slot/'etc/nanorc', 'one\ntwo\nthree\nfour\nFIVE\n')
        self.assertEqual(self.merge('etc/nanorc'), 'ONE\ntwo\nthree\nfour\nFIVE\n')

    def test_a_clash_keeps_the_owners_version_and_the_new_default_beside_it(self):
        write(self.live/'etc/clash.conf', 'value=7\n')
        write(self.slot/'etc/clash.conf', 'value=2\n')
        self.assertEqual(self.merge('etc/clash.conf'), 'value=7\n')
        self.assertEqual((self.slot/'etc/clash.conf.wc-new').read_text(), 'value=2\n')
        self.assertIn('clash.conf.wc-new', self.report[-1]['result'])

    def test_a_deleted_base_file_stays_deleted(self):
        write(self.slot/'etc/motd', 'Welcome to the new image\n')
        self.assertIsNone(self.merge('etc/motd', 'deleted'))

    def test_an_added_file_and_an_enabled_unit_are_carried(self):
        write(self.live/'etc/myapp.conf', 'mine\n')
        self.assertEqual(self.merge('etc/myapp.conf', 'added'), 'mine\n')
        link = self.live/'etc/systemd/system/multi-user.target.wants/myapp.service'
        link.parent.mkdir(parents=True); os.symlink('/etc/systemd/system/myapp.service', link)
        self.merge('etc/systemd/system/multi-user.target.wants/myapp.service', 'added')
        self.assertEqual(os.readlink(self.slot/'etc/systemd/system/multi-user.target.wants/myapp.service'),
                         '/etc/systemd/system/myapp.service')

    @unittest.skipUnless(hasattr(os, 'setxattr'), 'Extended attributes required')
    def test_added_owner_config_keeps_extended_attributes_and_metadata(self):
        source = write(self.live/'etc/myapp.conf', 'mine\n', 0o640)
        os.setxattr(source, 'user.wc-qa', b'owner metadata')
        os.utime(source, ns=(1793444400123456789, 1793444400123456789))
        before = source.stat()
        self.assertEqual(self.merge('etc/myapp.conf', 'added'), 'mine\n')
        target = self.slot/'etc/myapp.conf'; after = target.stat()
        self.assertEqual(os.getxattr(target, 'user.wc-qa'), b'owner metadata')
        self.assertEqual((after.st_uid, after.st_gid, after.st_mode, after.st_mtime_ns),
                         (before.st_uid, before.st_gid, before.st_mode, before.st_mtime_ns))

    @unittest.skipUnless(hasattr(os, 'setxattr'), 'Extended attributes required')
    def test_merged_config_replaces_stale_target_extended_attributes(self):
        source = write(self.live/'etc/nanorc', 'ONE\ntwo\nthree\nfour\nfive\n')
        target = write(self.slot/'etc/nanorc', 'one\ntwo\nthree\nfour\nFIVE\n')
        os.setxattr(source, 'user.wc-qa', b'owner metadata')
        os.setxattr(target, 'user.stale', b'old target metadata')
        self.assertEqual(self.merge('etc/nanorc'), 'ONE\ntwo\nthree\nfour\nFIVE\n')
        self.assertEqual(os.getxattr(target, 'user.wc-qa'), b'owner metadata')
        self.assertNotIn('user.stale', os.listxattr(target))

    @unittest.skipUnless(hasattr(os, 'setxattr'), 'Extended attributes required')
    def test_attribute_copy_failure_refuses_carry_instead_of_reporting_success(self):
        source = write(self.live/'etc/myapp.conf', 'mine\n')
        os.setxattr(source, 'user.wc-qa', b'owner metadata')
        with patch.object(layer.os, 'setxattr', side_effect=PermissionError('attribute refused')):
            with self.assertRaises(PermissionError):self.merge('etc/myapp.conf', 'added')
        self.assertEqual(source.read_text(), 'mine\n')
        self.assertEqual(os.getxattr(source, 'user.wc-qa'), b'owner metadata')

    @unittest.skipUnless(os.utime in os.supports_follow_symlinks, 'Link timestamps required')
    def test_carried_symlink_keeps_its_timestamp_without_changing_its_referent(self):
        link = self.live/'etc/custom-link';link.symlink_to('keep')
        os.utime(link, ns=(1793444400123456789, 1793444400123456789), follow_symlinks=False)
        before = link.lstat();referent = (self.slot/'etc/keep').stat()
        self.merge('etc/custom-link', 'added')
        after = (self.slot/'etc/custom-link').lstat()
        self.assertEqual((after.st_uid, after.st_gid, after.st_mtime_ns),
                         (before.st_uid, before.st_gid, before.st_mtime_ns))
        self.assertEqual((self.slot/'etc/keep').stat().st_mtime_ns, referent.st_mtime_ns)


class Accounts(unittest.TestCase):
    def setUp(self):
        self.root = Root(); self.addCleanup(self.root.close)
        self.old = (self.root.path/base.ETC).read_bytes()
        self.slot = Path(self.root.temp.name)/'slot'
        shutil.copytree(self.root.path/'etc', self.slot/'etc', symlinks=True)
        live = self.root.path
        with (live/'etc/passwd').open('a') as f: f.write('postgres:x:105:109::/var/lib/postgresql:/bin/bash\n')
        with (live/'etc/group').open('a') as f: f.write('postgres:x:109:\n')
        with (live/'etc/shadow').open('a') as f: f.write('postgres:*:1::::::\n')
        with (live/'etc/gshadow').open('a') as f: f.write('postgres:!::\n')

    def test_an_added_account_keeps_its_ids(self):
        plan, conflicts = layer.account_plan(self.old, self.root.path, self.slot)
        self.assertEqual(conflicts, [])
        layer.apply_accounts(plan, self.root.path, self.slot)
        self.assertIn('postgres:x:105:109:', (self.slot/'etc/passwd').read_text())
        self.assertIn('postgres:*:1', (self.slot/'etc/shadow').read_text())

    def test_an_id_the_new_image_uses_is_a_conflict_never_a_remap(self):
        with (self.slot/'etc/passwd').open('a') as f: f.write('grafana:x:105:110::/nonexistent:/usr/sbin/nologin\n')
        plan, conflicts = layer.account_plan(self.old, self.root.path, self.slot)
        self.assertEqual([c['id'] for c in conflicts], ['account:passwd:postgres'])
        self.assertIn('belongs to grafana', conflicts[0]['reason'])


    def test_an_owner_id_in_the_image_range_still_blocks_on_a_collision(self):
        # Images allocate their system accounts from 900 (image_accounts). An
        # owner's account that reached that range is not protected by it, and
        # a later image taking the same ID must hold the update, not remap.
        live = self.root.path
        with (live/'etc/passwd').open('a') as f: f.write('mqtt:x:905:905::/var/lib/mqtt:/usr/sbin/nologin\n')
        with (live/'etc/group').open('a') as f: f.write('mqtt:x:905:\n')
        with (self.slot/'etc/passwd').open('a') as f: f.write('_ntpsec:x:905:905::/nonexistent:/usr/sbin/nologin\n')
        with (self.slot/'etc/group').open('a') as f: f.write('_ntpsec:x:905:\n')
        _, conflicts = layer.account_plan(self.old, live, self.slot)
        self.assertEqual([c['id'] for c in conflicts], ['account:passwd:mqtt', 'account:group:mqtt'])
        self.assertEqual(conflicts[0]['reason'], 'ID 905 of mqtt belongs to _ntpsec in the new image; '
                                                 'files owned by that ID would change owner')


class Records(unittest.TestCase):
    def test_only_the_matching_transient_updater_bridge_is_replaced_by_the_image(self):
        root = Root(); self.addCleanup(root.close)
        status = root.path/'var/lib/dpkg/status'
        original = status.read_text()
        for package, role, kernel, excluded in (
                ('wlan-commander-sensor', 'kernel-updater-bridge-v1', layer.contract.KERNEL, True),
                ('wlan-commander-sensor', '', layer.contract.KERNEL, False),
                ('wlan-commander-sensor', 'kernel-updater-bridge-v1', 'different-kernel', False),
                ('owner-tool', 'kernel-updater-bridge-v1', layer.contract.KERNEL, False)):
            with self.subTest(package=package, role=role, kernel=kernel):
                entry = stanza(package, '2.1.38+kernelbridge1')
                entry += f'X-WC-Update-Role: {role}\nX-WC-Target-Kernel-Release: {kernel}\n'
                status.write_text(original+'\n'+entry)
                sets = layer.package_sets(root.path)
                self.assertEqual(package not in sets['user'], excluded)
                self.assertEqual(sets['deps'], {})

    def test_a_bridge_does_not_create_a_hold_for_a_package_absent_from_the_new_image(self):
        root = Root(); self.addCleanup(root.close)
        status = root.path/'var/lib/dpkg/status'
        entry = stanza('wlan-commander-sensor', '2.1.38+kernelbridge1').replace(
            'install ok installed', 'hold ok installed')
        entry += ('X-WC-Update-Role: kernel-updater-bridge-v1\n'
                  f'X-WC-Target-Kernel-Release: {layer.contract.KERNEL}\n')
        status.write_text(status.read_text()+'\n'+entry+'\n'+
                          stanza('owner-tool').replace('install ok installed', 'hold ok installed'))
        sets = layer.package_sets(root.path)
        self.assertEqual(sets['holds'], ['owner-tool'])
        self.assertIn('owner-tool', sets['user'])

    def test_the_owners_packages_are_the_difference_from_the_base(self):
        root = Root(); self.addCleanup(root.close)
        r = root.path
        (r/'var/lib/dpkg/status').write_text('\n'.join([stanza('base-files', '13'), stanza('basepkg', '2.0'),
                                                         stanza('ncdu', '1.20'), stanza('libncursesw-extra', '6')]))
        (r/'var/lib/apt/extended_states').write_text('Package: libncursesw-extra\nArchitecture: arm64\nAuto-Installed: 1\n')
        baseline = dict(installed={'base-files': '13', 'basepkg': '1.0', 'kismet': '2025'}, manual=['base-files'])
        with patch.object(layer, 'version_gt', side_effect=lambda a, b: (a, b) == ('2.0', '1.0')):
            sets = layer.package_sets(r, baseline)
        self.assertEqual(sets['user'], {'ncdu': ('1.20', 'arm64')})
        self.assertEqual(sets['deps'], {'libncursesw-extra': ('6', 'arm64')})
        self.assertEqual(sets['removed'], ['kismet'])
        self.assertEqual(sets['upgraded'], {'basepkg': ('2.0', 'arm64')})

    def test_an_unchanged_record_is_not_rewritten(self):
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp)/'record.json'
            self.assertTrue(layer.write_if_changed(target, {'a': 1}))
            self.assertFalse(layer.write_if_changed(target, {'a': 1}))



class BridgeRuntimeOwnership(unittest.TestCase):
    def setUp(self):
        if not hasattr(os,'listxattr'):
            item=patch.object(os,'listxattr',return_value=[],create=True)
            item.start();self.addCleanup(item.stop)
        self.root = Root(); self.addCleanup(self.root.close)
        root = self.root.path
        status = root/'var/lib/dpkg/status'
        status.write_text(status.read_text()+'\n'+stanza('wlan-commander-sensor','2.1.38+kernelbridge3')+
                          'X-WC-Update-Role: kernel-updater-bridge-v1\n'
                          f'X-WC-Target-Kernel-Release: {layer.contract.KERNEL}\n')
        self.relative = 'usr/local/lib/wc-unified/storage_plan.py'
        self.module = write(root/self.relative, 'factory = True\n')
        write(root/'usr/local/lib/wc-unified/owner.py', 'personal = True\n')
        write(root/'usr/local/lib/wc-handback/kernel-bridge-old/wc_ab.py', 'rollback = True\n')
        directory = root/'data/wlan-commander/kernel-bridge';directory.mkdir(parents=True,mode=0o700)
        child=directory/'receipt';child.mkdir(mode=0o700)
        self.receipt=write(child/'install.json',json.dumps(dict(phase='installed',metadata=dict(
            schema=1,role='kernel-updater-bridge-v1',version='2.1.38+kernelbridge3',
            target_kernel=layer.contract.KERNEL,files={self.relative:dict(mode=0o644,
                uid=os.getuid(),gid=self.module.stat().st_gid,sha256=base.digest(self.module))}))),0o600)
        for item in (patch.object(layer,'BRIDGE_RECEIPTS',directory.resolve()),
                     patch.object(layer,'BRIDGE_OWNER',os.getuid())):
            item.start();self.addCleanup(item.stop)

    def files(self):
        changes=layer.delta(self.root.path,self.root.manifest(),set())
        return [value['path'] for value in changes['files']]

    def test_exact_bridge_additions_and_rollback_code_are_not_owner_files(self):
        self.assertEqual(self.files(),['usr/local/lib/wc-unified/owner.py'])

    def test_an_owner_edit_to_a_bridge_addition_is_preserved(self):
        self.module.write_text('personal = True\n')
        self.assertIn(self.relative,self.files())

    def test_an_owner_permission_change_to_a_bridge_addition_is_preserved(self):
        self.module.chmod(0o600)
        self.assertIn(self.relative,self.files())

    @unittest.skipUnless(hasattr(os,'setxattr'),'Linux extended attributes required')
    def test_an_owner_extended_attribute_is_preserved(self):
        os.setxattr(self.module,'user.wc-qa',b'owner setting')
        self.assertIn(self.relative,self.files())

    def test_untrusted_or_ambiguous_receipts_cannot_hide_owner_files(self):
        self.receipt.chmod(0o666)
        self.assertIn(self.relative,self.files())
        self.receipt.chmod(0o600)
        duplicate=self.receipt.parent.parent/'duplicate';duplicate.mkdir(mode=0o700)
        write(duplicate/'install.json',self.receipt.read_text(),0o600)
        self.assertIn(self.relative,self.files())

    def test_a_receipt_owned_by_someone_else_cannot_hide_owner_files(self):
        with patch.object(layer,'BRIDGE_OWNER',os.getuid()+1):
            self.assertIn(self.relative,self.files())

    @unittest.skipUnless(os.geteuid()==0,'manufacturer CLI is root-owned')
    def test_only_the_exact_recorded_cli_is_manufacturer_code(self):
        relative='usr/local/sbin/wc-update'
        cli=write(self.root.path/relative,'print("signed updater")\n',0o755)
        record=json.loads(self.receipt.read_text())
        record['metadata']['entrypoint']=dict(path=relative,mode=0o755,uid=0,gid=0,
                                              xattrs={},sha256=base.digest(cli))
        self.receipt.write_text(json.dumps(record))
        self.assertNotIn(relative,self.files())
        cli.write_text('print("owner updater")\n')
        self.assertIn(relative,self.files())

    @unittest.skipUnless(os.geteuid()==0,'manufacturer CLI is root-owned')
    def test_owner_cli_permissions_are_preserved(self):
        relative='usr/local/sbin/wc-update'
        cli=write(self.root.path/relative,'print("signed updater")\n',0o755)
        record=json.loads(self.receipt.read_text())
        record['metadata']['entrypoint']=dict(path=relative,mode=0o755,uid=0,gid=0,
                                              xattrs={},sha256=base.digest(cli))
        self.receipt.write_text(json.dumps(record));cli.chmod(0o700)
        self.assertIn(relative,self.files())

    def test_entrypoint_receipt_cannot_hide_an_unrelated_owner_file(self):
        relative='usr/local/sbin/owner-tool'
        cli=write(self.root.path/relative,'print("owner tool")\n',0o755)
        record=json.loads(self.receipt.read_text())
        record['metadata']['entrypoint']=dict(path=relative,mode=0o755,uid=0,gid=0,
                                              xattrs={},sha256=base.digest(cli))
        self.receipt.write_text(json.dumps(record))
        self.assertIn(relative,self.files())


class Components(unittest.TestCase):
    """Tailscale's version policy (Architecture-Documentation/unified/tailscale-component.md), holds, and the vendor source."""

    def setUp(self):
        self.root = Root(); self.addCleanup(self.root.close)
        r = self.root.path
        write(r/'etc/apt/sources.list.d/tailscale.list',
              'deb [signed-by=/usr/share/keyrings/tailscale-archive-keyring.gpg] https://pkgs.tailscale.com/stable/debian trixie main\n')
        (r/'var/lib/dpkg/status').write_text(stanza('base-files', '13') + '\n' + stanza('basepkg') + '\n' + stanza('tailscale', '1.104.1'))
        write(r/'var/lib/dpkg/info/tailscale.list', '/.\n/usr/bin/tailscale\n')
        write(r/'usr/bin/tailscale', 'image build', 0o755)
        base.write(r)
        self.settings = Path(self.root.temp.name)/'settings.json'
        for item in (patch.dict(layer.COMPONENTS, {'tailscale': ('Tailscale', self.settings)}),
                     patch.object(layer, 'version_gt', side_effect=lambda a, b: tuple(map(int, a.split('.'))) > tuple(map(int, b.split('.'))))):
            item.start(); self.addCleanup(item.stop)

    def policy(self, value):
        self.settings.write_text(json.dumps(dict(schema=1, version_policy=value)))

    def owner_upgrades(self, version, held=False):
        status = self.root.path/'var/lib/dpkg/status'
        text = status.read_text().replace('Package: tailscale\nStatus: install ok installed\nVersion: 1.104.1',
                                          f'Package: tailscale\nStatus: {"hold" if held else "install"} ok installed\nVersion: {version}')
        status.write_text(text)
        (self.root.path/'usr/bin/tailscale').write_text('vendor build ' + version)

    def sets(self):
        return layer.package_sets(self.root.path)

    def resolved(self, sets, shipped):
        with tempfile.TemporaryDirectory() as temp, patch.object(layer, 'DEBS', Path(temp)), \
             patch.object(layer, 'run', return_value=type('R', (), {'returncode': 0, 'stdout': '', 'stderr': ''})()):
            return layer.resolve(stanza('base-files', '13') + '\n' + stanza('tailscale', shipped), sets)

    def test_under_the_image_policy_the_owners_tailscale_is_not_carried(self):
        self.owner_upgrades('1.106.0')
        for policy in (None, 'image', 'nonsense'):
            if policy:
                self.policy(policy)
            sets = self.sets()
            self.assertNotIn('tailscale', sets['upgraded'], policy)
            self.assertEqual(sets['removed'], [])
        notes = self.resolved(sets, '1.104.1')['notes']
        self.assertEqual(notes[0]['result'], 'Tailscale 1.104.1 from the image replaces your 1.106.0 '
                                             '(version policy: image version); your settings are kept')

    def test_under_vendor_latest_the_owners_newer_tailscale_is_carried(self):
        self.policy('vendor-latest')
        self.owner_upgrades('1.106.0')
        sets = self.sets()
        self.assertEqual(sets['upgraded'], {'tailscale': ('1.106.0', 'arm64')})
        solved = self.resolved(sets, '1.104.1')
        self.assertEqual(solved['install'], {'tailscale': '1.106.0'})
        self.assertEqual(solved['notes'], [dict(item='tailscale', result='Tailscale 1.106.0 (yours) kept; the image ships 1.104.1',
                                                component=dict(name='Tailscale', policy='vendor-latest', yours='1.106.0',
                                                               image='1.104.1', outcome='kept'))])
        # A newer image wins under "latest", and says so.
        solved = self.resolved(sets, '1.108.0')
        self.assertEqual(solved['install'], {})
        self.assertEqual(solved['notes'][0]['result'], 'Tailscale will update 1.106.0 → 1.108.0 from the image; your settings are kept')
        # Its binaries come from its package, so they are not reported as edited base files.
        changes = layer.delta(self.root.path, self.root.manifest(), set(), None, set(sets['upgraded']))
        self.assertNotIn('usr/bin/tailscale', [r['path'] for r in changes['reported']])

    def test_a_pin_is_carried_even_below_the_new_images_version(self):
        self.policy('pinned:1.104.1')
        sets = self.sets()
        self.assertEqual(sets['upgraded'], {'tailscale': ('1.104.1', 'arm64')})
        solved = self.resolved(sets, '1.108.0')
        self.assertEqual(solved['install'], {'tailscale': '1.104.1'})
        self.assertEqual(solved['notes'][0]['result'], 'Tailscale 1.104.1 (pinned) kept; the image ships 1.108.0')
        self.assertEqual(self.resolved(sets, '1.104.1')['install'], {})

    def test_a_held_package_is_installed_and_its_hold_is_carried(self):
        # dpkg writes "hold ok installed": this read as "not installed", so a held
        # base package was purged from the new image.
        self.policy('vendor-latest')
        self.owner_upgrades('1.106.0', held=True)
        status = self.root.path/'var/lib/dpkg/status'
        status.write_text(status.read_text().replace('Package: basepkg\nStatus: install', 'Package: basepkg\nStatus: hold'))
        sets = self.sets()
        self.assertEqual(sets['removed'], [])
        self.assertIn('tailscale', sets['upgraded'])
        self.assertEqual(sets['holds'], ['basepkg', 'tailscale'])
        self.assertIn(dict(item='tailscale', result='held (apt-mark hold); it is held on the new image too'),
                      self.resolved(sets, '1.104.1')['notes'])

    def test_the_vendor_source_and_an_owner_keyring_are_carried(self):
        r = self.root.path
        (r/'etc/apt/sources.list.d/tailscale.list').write_text(
            'deb [signed-by=/etc/apt/keyrings/tailscale.gpg] https://pkgs.tailscale.com/unstable/debian trixie main\n')
        write(r/'etc/apt/keyrings/tailscale.gpg', 'owner key')
        write(r/'etc/apt/preferences.d/tailscale', 'Package: tailscale\nPin: version 1.104.*\nPin-Priority: 1001\n')
        changes = layer.delta(r, self.root.manifest(), set(), (r/base.ETC).read_bytes())
        self.assertEqual(sorted((c['path'], c['change']) for c in changes['etc'] if not (r/c['path']).is_dir()),
                         [('etc/apt/keyrings/tailscale.gpg', 'added'), ('etc/apt/preferences.d/tailscale', 'added'),
                          ('etc/apt/sources.list.d/tailscale.list', 'modified')])

    def test_staging_installs_a_pin_below_the_image_and_holds_again(self):
        live, slot = self.root.path, Path(self.root.temp.name)/'slot'
        shutil.copytree(live/'etc', slot/'etc', symlinks=True)
        write(slot/'usr/sbin/policy-rc.d', '#!/bin/sh\nexit 101\n', 0o755)
        write(slot/'var/lib/dpkg/status', stanza('base-files', '13') + '\n' + stanza('tailscale', '1.108.0'))
        state = Path(self.root.temp.name)/'state'; (state/'debs').mkdir(parents=True)
        calls = []
        def fake(*args, check=True, **kwargs):
            calls.append([str(a) for a in args])
            return type('R', (), {'returncode': 0, 'stdout': '', 'stderr': ''})()
        plan = dict(install={'tailscale': '1.104.1'}, purge=[], dropped=[], holds=['tailscale', 'gone'],
                    changes=dict(etc=[], files=[], var=[]), accounts={})
        with patch.object(layer, 'STATE', state), patch.object(layer, 'DEBS', state/'debs'), \
             patch.object(layer, 'RECEIPTS', state/'receipts'), patch.object(layer, 'run', side_effect=fake):
            receipt = layer.apply(plan, slot, 'a' * 64, 'g' * 64, live=live)
        install = next(c for c in calls if 'install' in c)
        self.assertIn('--allow-downgrades', install)
        self.assertEqual(install[-1], 'tailscale=1.104.1')
        self.assertIn(['chroot', str(slot), 'apt-mark', 'hold', 'tailscale'], calls)
        self.assertEqual(receipt['holds'], ['tailscale'])

class Preflight(unittest.TestCase):
    """The decision logic, with APT's solver and the record replaced by fixtures."""

    def setUp(self):
        self.root = Root(); self.addCleanup(self.root.close)
        self.state = Path(self.root.temp.name)/'state'
        self.patches = [patch.object(layer, 'STATE', self.state), patch.object(layer, 'RECORD', self.state/'record.json'),
                        patch.object(layer, 'REPORT', self.state/'preflight.json'), patch.object(layer, 'CHOICES', self.state/'choices.json'),
                        patch.object(layer, 'record', side_effect=self.fake_record),
                        patch.object(layer, 'dashboards_needed', side_effect=lambda: self.dashboards)]
        for p in self.patches: p.start(); self.addCleanup(p.stop)
        self.dashboards = None
        self.solved = dict(install={'ncdu': '1.20'}, purge=[], notes=[], conflicts=[], installed_kib=100)
        self.index = dict(version='2.1.37', root_free_bytes=900 * layer.MIB, dpkg_status='',
                          accounts={n: (self.root.path/'etc'/n).read_text() for n in ('passwd', 'group')})

    def fake_record(self, root=None):
        self.state.mkdir(parents=True, exist_ok=True)
        (self.state/'record.json').write_text(json.dumps(dict(cache=dict(complete=True, missing=[]))))

    def run_preflight(self, artifact='a' * 64):
        with patch.object(layer, 'resolve', return_value=self.solved), \
             patch.object(layer, 'package_sets', return_value=dict(user={'ncdu': ('1.20', 'arm64')}, deps={}, removed=[], upgraded={})):
            return layer.preflight(self.index, self.root.manifest(), artifact, live=self.root.path)

    def test_a_clean_layer_is_ready(self):
        report = self.run_preflight()['report']
        self.assertEqual(report['state'], 'ready'); self.assertEqual(report['carried']['packages'], [{'name': 'ncdu', 'version': '1.20'}])

    def test_a_package_conflict_holds_the_update(self):
        self.solved['conflicts'] = [dict(id='package:ncdu', kind='package', item='ncdu', reason='ncdu : Depends: libfoo')]
        report = self.run_preflight()['report']
        self.assertEqual(report['state'], 'blocked')

    def test_too_little_root_space_holds_the_update(self):
        self.index['root_free_bytes'] = 512 * layer.MIB + 10
        report = self.run_preflight()['report']
        self.assertEqual(report['state'], 'blocked')
        self.assertIn('512 MiB floor', report['conflicts'][0]['reason'])

    def test_update_anyway_drops_only_the_named_item(self):
        self.solved['conflicts'] = [dict(id='package:ncdu', kind='package', item='ncdu', reason='x'),
                                    dict(id='package:htop', kind='package', item='htop', reason='y')]
        self.assertEqual(self.run_preflight()['report']['state'], 'blocked')    # the owner sees both
        layer.choose('a' * 64, ['package:ncdu'])
        report = self.run_preflight()['report']
        self.assertEqual(report['state'], 'blocked')                  # htop still undecided
        self.assertEqual(report['dropped'], ['package:ncdu'])
        layer.choose('a' * 64, ['package:ncdu', 'package:htop'])
        self.assertEqual(self.run_preflight()['report']['state'], 'ready')
        # A choice binds one update only.
        self.assertEqual(self.run_preflight('b' * 64)['report']['state'], 'blocked')

    def test_a_colliding_added_file_is_a_conflict(self):
        write(self.root.path/'usr/local/bin/backup.sh', 'mine')
        manifest = self.root.manifest()
        manifest['entries']['usr/local/bin/backup.sh'] = ['f', 0o755, 0, 0, 3, 0, 'x', {}]
        with patch.object(layer, 'resolve', return_value=self.solved), \
             patch.object(layer, 'package_sets', return_value=dict(user={}, deps={}, removed=[], upgraded={})):
            report = layer.preflight(self.index, manifest, 'a' * 64, live=self.root.path)['report']
        self.assertIn('file:usr/local/bin/backup.sh', [c['id'] for c in report['conflicts']])

    def test_dashboards_offline_hold_with_upload_or_drop(self):
        self.dashboards = dict(id='addon:dashboards', kind='addon', item='Advanced dashboards',
                               reason='could not be downloaded', choices=['upload', 'drop'])
        report = self.run_preflight()['report']
        self.assertEqual(report['state'], 'blocked')
        layer.choose('a' * 64, ['addon:dashboards'])
        self.assertEqual(self.run_preflight()['report']['state'], 'ready')


class Dashboards(unittest.TestCase):
    def test_online_fetches_the_add_on_offline_holds(self):
        import wc_console, wc_monitoring
        with patch.object(wc_console, 'dashboards', return_value=dict(enabled=True, installed=False)), \
             patch.object(wc_monitoring, 'download', return_value={'installed': True}) as download:
            self.assertIsNone(layer.dashboards_needed())
            download.assert_called_once()
        with patch.object(wc_console, 'dashboards', return_value=dict(enabled=True, installed=False)), \
             patch.object(wc_monitoring, 'download', side_effect=ValueError('offline')):
            self.assertEqual(layer.dashboards_needed()['choices'], ['upload', 'drop'])
        with patch.object(wc_console, 'dashboards', return_value=dict(enabled=False, installed=False)):
            self.assertIsNone(layer.dashboards_needed())


class Versions(unittest.TestCase):
    def test_equal_versions_start_no_process(self):
        with patch.object(layer, 'run', side_effect=AssertionError('a process for two equal versions')):
            self.assertFalse(layer.version_gt('2.1.3-3', '2.1.3-3'))


class Resolve(unittest.TestCase):
    def test_a_package_now_shipping_in_the_image_is_not_reinstalled(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(layer, 'DEBS', Path(temp)), \
             patch.object(layer, 'run', return_value=type('R', (), {'returncode': 0, 'stdout': '', 'stderr': ''})()), \
             patch.object(layer, 'version_gt', return_value=False):
            solved = layer.resolve(stanza('htop', '3.4'), dict(user={'htop': ('3.3', 'arm64')}, deps={}, removed=[], upgraded={}))
        self.assertEqual(solved['install'], {})
        self.assertIn('now ships in the image', solved['notes'][0]['result'])


class NewerBase(unittest.TestCase):
    """A compiler needs libc6-dev, and that needs exactly the libc6 of the image: 2.1.62 was the first
    image with newer Debian packages than the one before it."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(); self.addCleanup(temporary.cleanup)
        self.state = Path(temporary.name)
        for name, value in (('STATE', self.state), ('DEBS', self.state/'debs')):
            patcher = patch.object(layer, name, value); patcher.start(); self.addCleanup(patcher.stop)
        layer.DEBS.mkdir()
        self.online, self.newest, self.commands = True, '12.11', []
        patcher = patch.object(layer, 'run', side_effect=self.run_command); patcher.start(); self.addCleanup(patcher.stop)

    def run_command(self, *args, **_):
        args = [str(a) for a in args]
        self.commands.append(args)
        code, out = 0, ''
        ours = 'Dir::Etc::sourceparts=/etc/apt/sources.list.d' in args         # the sensor's own archives
        if args[0] == 'apt-get' and ours:
            if args[-1] == 'update':
                code = 0 if self.online else 100
            elif '-s' in args:
                out = f'Inst libc6-dev (2.41-u6 Debian [arm64])\nInst build-essential ({self.newest} Debian [arm64])\n'
            elif '--print-uris' in args:
                out = "'http://deb.debian.org/x/libc6-dev_2.41-u6_arm64.deb' libc6-dev_2.41-u6_arm64.deb 1000 SHA256:x\n"
            elif '--download-only' in args:
                archives = next(a.split('=', 1)[1] for a in args if a.startswith('Dir::Cache::archives='))
                (Path(archives)/'libc6-dev_2.41-u6_arm64.deb').write_text('new')
        elif args[0] == 'apt-get' and 'install' in args and not (layer.DEBS/'libc6-dev_2.41-u6_arm64.deb').exists():
            code, out = 100, 'build-essential : Depends: libc6-dev but it is not installable\n'
        elif args[0] == 'dpkg-deb':
            out = 'Package: libc6-dev'
        return type('Result', (), dict(returncode=code, stdout=out, stderr=''))()

    def solve(self, holds=()):
        return layer.resolve(stanza('libc6', '2.41-u6'), dict(user={'build-essential': ('12.10', 'arm64')}, deps={}, removed=[],
                                                              upgraded={}, holds=list(holds)))

    def test_the_version_that_fits_the_new_image_is_fetched(self):
        solved = self.solve()
        self.assertEqual((solved['conflicts'], solved['install']), ([], {'build-essential': '12.11'}))
        self.assertIn('12.10 does not fit the new image; 12.11 will be installed', [n['result'] for n in solved['notes']])
        self.assertEqual([p.name for p in self.state.iterdir()], ['debs'])           # the indexes are gone

    def test_a_package_of_the_same_version_is_carried_without_a_note(self):
        self.newest = '12.10'
        solved = self.solve()
        self.assertEqual((solved['conflicts'], solved['install'], solved['notes']), ([], {'build-essential': '12.10'}, []))

    def test_without_a_network_the_owner_is_asked_as_before(self):
        self.online = False
        [conflict] = self.solve()['conflicts']
        self.assertEqual((conflict['id'], conflict['choices']), ('package:build-essential', ['drop']))
        self.assertEqual([p.name for p in self.state.iterdir()], ['debs'])

    def test_a_full_data_partition_is_not_filled_further(self):
        with patch.object(layer.shutil, 'disk_usage', return_value=type('Usage', (), dict(free=layer.DATA_FLOOR))()):
            self.assertEqual(len(self.solve()['conflicts']), 1)
        self.assertFalse([c for c in self.commands if '--download-only' in c])

    def test_no_room_for_the_indexes_does_not_even_start(self):
        with patch.object(layer.shutil, 'disk_usage', return_value=type('Usage', (), dict(free=layer.DATA_FLOOR - 1))()):
            self.assertEqual(len(self.solve()['conflicts']), 1)
        self.assertFalse([c for c in self.commands if 'Dir::Etc::sourceparts=/etc/apt/sources.list.d' in c])

    def test_every_way_to_fail_leaves_the_answer_as_it_was(self):
        self.online = False
        usual = self.solve()['conflicts']
        self.online = True
        real, step = self.run_command, None

        def broken(*args, **options):
            words = [str(a) for a in args]
            if 'Dir::Etc::sourceparts=/etc/apt/sources.list.d' in words and step in words:
                self.assertLessEqual(options['timeout'], layer.RENEW_SECONDS)
                raise error
            return real(*args, **options)
        for step in ('update', '-s', '--print-uris', '--download-only'):
            for error in (subprocess.TimeoutExpired('apt-get', 600), OSError(28, 'No space left on device')):
                with patch.object(layer, 'run', side_effect=broken):
                    self.assertEqual(self.solve()['conflicts'], usual, (step, error))
                self.assertEqual([p.name for p in self.state.iterdir()], ['debs'], step)
        with patch.object(layer.tempfile, 'mkdtemp', side_effect=OSError(30, 'Read-only file system')):
            self.assertIsNone(layer.renewed('status', {'a': '1'}, set()))

    def test_a_download_without_an_end_is_ended(self):
        # A real process that never stops, in place of apt.
        with patch.object(layer, 'RENEW_SECONDS', 1), patch.object(layer, 'run', side_effect=lambda *a, check=True, **k:
                subprocess.run([sys.executable, '-c', 'import time; time.sleep(60)'], check=check, **k)):
            begin = time.monotonic()
            self.assertIsNone(layer.renewed('status', {'a': '1'}, set()))
        self.assertLess(time.monotonic() - begin, 20)

    def test_what_a_power_cut_leaves_is_found(self):
        for name in ('.renew-x', '.stage-apt-y', '.repack-z', 'receipts'):
            (self.state/name).mkdir()
        self.assertEqual(sorted(p.name for p in layer.scratch()), ['.renew-x', '.repack-z', '.stage-apt-y'])

    def test_a_held_package_stays_at_its_version(self):
        self.solve(holds=['build-essential'])
        asked = next(c for c in self.commands if '-s' in c and 'Dir::Etc::sourceparts=/etc/apt/sources.list.d' in c)
        self.assertIn('build-essential=12.10', asked)

    def test_an_upgrade_the_new_image_has_as_well_is_no_news(self):
        (layer.DEBS/'libc6-dev_2.41-u6_arm64.deb').write_text('there')
        with patch.object(layer, 'version_gt', return_value=False):
            solved = layer.resolve(stanza('libc6', '2.41-u6'), dict(user={}, deps={}, removed=[], upgraded={'libc6': ('2.41-u6', 'arm64')}))
            older = layer.resolve(stanza('libc6', '2.41-u7'), dict(user={}, deps={}, removed=[], upgraded={'libc6': ('2.41-u6', 'arm64')}))
        self.assertEqual((solved['install'], solved['notes']), ({}, []))
        self.assertEqual([n['result'] for n in older['notes']], ["the new image's 2.41-u7 replaces your 2.41-u6"])

    def test_nothing_is_fetched_when_everything_fits(self):
        (layer.DEBS/'libc6-dev_2.41-u6_arm64.deb').write_text('there')
        self.assertEqual(self.solve()['conflicts'], [])
        self.assertFalse([c for c in self.commands if 'Dir::Etc::sourceparts=/etc/apt/sources.list.d' in c])


class Rollback(unittest.TestCase):
    def test_one_reboot_per_generation_and_never_a_second(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(layer, 'ROLLBACKS', Path(temp)):
            reboots = []
            first = layer.rollback('g' * 64, ['user packages present'], reboot=lambda: reboots.append(1))
            second = layer.rollback('g' * 64, ['user packages present'], reboot=lambda: reboots.append(1))
            self.assertEqual(reboots, [1])
            self.assertTrue(first['reboot_requested']); self.assertFalse(second['reboot_requested'])
            self.assertEqual(json.loads((Path(temp)/'last.json').read_text())['message'],
                             'Update rolled back: user packages present')

    def test_the_reboot_waits_for_a_running_capture(self):
        import wc_resources
        calls, reboots = [], []
        def broker(request):
            calls.append(request['op'])
            if request['op'] == 'acquire' and calls.count('acquire') < 3:
                raise wc_resources.BusyError('capture running')
            return {'token': 't'}
        with patch.object(wc_resources, 'call', side_effect=broker), patch.object(layer, 'run'):
            layer.reboot_when_idle(poll=0, reboot=lambda: reboots.append(1))
        self.assertEqual(calls.count('acquire'), 3); self.assertEqual(reboots, [1])

    def test_a_broker_that_never_answers_does_not_keep_the_sensor_on_a_bad_trial(self):
        import wc_resources
        reboots, waits = [], []
        def pause(_seconds):
            waits.append(1)
            if len(waits) > 50:
                raise AssertionError('it waits for ever')
        with patch.object(wc_resources, 'call', side_effect=ConnectionRefusedError()), patch.object(layer, 'run'), \
                patch.object(layer.time, 'sleep', side_effect=pause):
            layer.reboot_when_idle(reboot=lambda: reboots.append(1))
        self.assertEqual(reboots, [1])

    def test_the_console_shows_what_the_returned_version_found_until_an_update_stays(self):
        import wc_handback
        with tempfile.TemporaryDirectory() as temp:
            temp = Path(temp)
            with patch.object(layer, 'ROLLBACKS', temp), patch.object(layer, 'RECORD', temp/'r'), patch.object(layer, 'REPORT', temp/'p'), \
                    patch.object(layer, 'RETURNED', temp/'last-update.json'), patch.object(wc_handback, 'STATUS', temp/'k'), \
                    patch.object(wc_handback, 'REQUEST', temp/'q'):
                layer.rollback('g', ['x'], reboot=lambda: None)
                self.assertEqual(layer.status()['rollback']['message'], 'Update rolled back: x')
                (temp/'last-update.json').write_text('{"message": "was not kept"}')
                self.assertEqual(layer.status()['rollback']['message'], 'was not kept')
                (temp/'last-update.json').unlink()          # wc-update after_commit
                wc_handback.finish('g')
                self.assertIsNone(layer.status()['rollback'])


class Verify(unittest.TestCase):
    def test_old_candidate_description_refuses_before_recording(self):
        root = Root();self.addCleanup(root.close)
        old = root.manifest();old.pop('metadata_schema')
        for entry in old['entries'].values():del entry[7:]
        with patch.object(layer, 'record', side_effect=AssertionError('unqualified candidate accepted')):
            with self.assertRaisesRegex(ValueError, 'candidate image lacks'):
                layer.preflight({}, old, 'a'*64, live=root.path)

    def test_old_or_ambiguous_metadata_receipt_refuses_commit(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(layer, 'RECEIPTS', Path(temp)):
            for protocol in (None, True, 0, 2):
                receipt = dict(schema=1, generation='g', packages={}, units={})
                if protocol is not None:receipt['metadata_protocol'] = protocol
                (Path(temp)/'g.json').write_text(json.dumps(receipt))
                with patch.object(layer, 'dpkg_records', side_effect=AssertionError('old receipt accepted')):
                    results = layer.verify('g', wait=0)
                self.assertEqual([ok for _, ok, _ in results], [False])

    def test_missing_packages_or_stopped_services_fail_the_trial(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(layer, 'RECEIPTS', Path(temp)):
            (Path(temp)/'g.json').write_text(json.dumps(dict(schema=1, metadata_protocol=layer.METADATA_PROTOCOL, generation='g', packages={'ncdu': '1.20'},
                                             units={'redis-server.service': dict(enabled='enabled', active='active')})))
            with patch.object(layer, 'dpkg_records', return_value={}), \
                 patch.object(layer, 'run', return_value=type('R', (), {'returncode': 0, 'stdout': '', 'stderr': ''})()), \
                 patch.object(layer, 'unit_states', return_value={'redis-server.service': dict(enabled='enabled', active='failed')}):
                results = layer.verify('g', wait=0)
        self.assertEqual([ok for _, ok, _ in results], [False, True, False])


class Staging(unittest.TestCase):
    """wc_ab.stage: a held preflight writes nothing to the inactive slot."""

    def test_a_held_update_never_writes_the_inactive_slot(self):
        import wc_ab
        writes = []
        with tempfile.TemporaryDirectory() as temp:
            artifact = write(Path(temp)/'u.img.xz', 'x'); write(Path(temp)/'u.img.xz.sig', 's')
            def inspect(art, boot_image):
                Path(boot_image).write_bytes(b'')
                return 'r' * 64
            @__import__('contextlib').contextmanager
            def mounted(device, filesystem, writable=False):
                boot = Path(temp)/'boot'; boot.mkdir(exist_ok=True)
                (boot/'wc-base-index.json.gz').write_bytes(gzip.compress(b'{"root_free_bytes": 1073741824}'))
                (boot/'wc-base-manifest.json.gz').write_bytes(gzip.compress(b'{"entries": {}}'))
                yield boot
            state = dict(ab=True, active_set='A', default_set='A', is_tryboot=False, inactive_root='/dev/null-root',
                         inactive_boot='/dev/null-boot', inactive_set='B', board='raspberry-pi-5')
            blocked = dict(report=dict(state='blocked', dropped=[], conflicts=[dict(id='package:ncdu', reason='ncdu : Depends: libx')]))
            with patch.object(wc_ab, 'STATE', Path(temp)), patch.object(wc_ab, 'STAGED', Path(temp)/'staged.json'), \
                 patch.object(wc_ab.wc_eeprom_guard, 'require_clear'), patch.object(wc_ab, 'boot_state', return_value=state), \
                 patch.object(wc_ab, 'run'), patch.object(wc_ab, 'output', side_effect=lambda *args:
                     str(wc_ab.layout.ROOT_CAP) if args[0] == 'blockdev' else '/dev/loop9'), \
                 patch.object(wc_ab, 'inspect_ota', side_effect=inspect), patch.object(wc_ab, 'mounted', side_effect=mounted), \
                 patch.object(wc_ab.contract, 'load_manifest', return_value=dict(root_sha256='r' * 64, boot_tree_sha256='b')), \
                 patch.object(wc_ab.contract, 'tree_hash', return_value='b'), \
                 patch.object(wc_ab.subprocess, 'run', return_value=type('R', (), {'returncode': 1, 'stdout': ''})()), \
                 patch.object(wc_ab, 'write_ota_root', side_effect=lambda *a: writes.append(a)), \
                 patch.object(wc_ab, 'copy_partition', side_effect=lambda *a: writes.append(a)), \
                 patch.object(wc_ab, 'persist_login'), \
                 patch('wc_userlayer.preflight', return_value=blocked):
                with self.assertRaisesRegex(ValueError, 'update held: ncdu : Depends'):
                    wc_ab.stage(artifact)
        self.assertEqual(writes, [])


@unittest.skipUnless(shutil.which('dpkg-deb'), 'dpkg-deb required')
class CachedDebIdentity(unittest.TestCase):
    """A saved .deb is reused only when it is exactly what dpkg installed."""
    def build(self, temp, md5sums=False):
        tree = Path(temp)/'pkg'; (tree/'DEBIAN').mkdir(parents=True); (tree/'usr/bin').mkdir(parents=True)
        (tree/'usr/bin/tool').write_text('#!/bin/sh\necho one\n'); (tree/'usr/bin/other').write_text('two\n')
        (tree/'DEBIAN/control').write_text('Package: demo\nVersion: 1.0\nArchitecture: all\nMaintainer: t\nDescription: t\n')
        deb = Path(temp)/'demo_1.0_all.deb'
        layer.run('dpkg-deb', '--root-owner-group', '--build', str(tree), str(deb))
        return deb
    def install_listing(self, root, data):
        info = Path(root)/'var/lib/dpkg/info'; info.mkdir(parents=True, exist_ok=True)
        (info/'demo.md5sums').write_bytes(data)
    def test_a_package_without_md5sums_matches_dpkgs_generated_list(self):
        with tempfile.TemporaryDirectory() as temp:
            deb = self.build(temp, md5sums=False); root = Path(temp)/'root'
            self.install_listing(root, layer.generated_md5sums(deb))
            self.assertTrue(layer.matches_installed(deb, 'demo', '1.0', 'all', root))
            self.assertEqual(layer.generated_md5sums(deb).count(b'\n'), 2)
    def test_a_different_installed_list_is_still_refused(self):
        with tempfile.TemporaryDirectory() as temp:
            deb = self.build(temp, md5sums=False); root = Path(temp)/'root'
            listed = layer.generated_md5sums(deb).replace(b'usr/bin/tool', b'usr/bin/swapped')
            self.install_listing(root, listed)
            self.assertFalse(layer.matches_installed(deb, 'demo', '1.0', 'all', root))
    def test_wrong_version_is_refused_before_digests(self):
        with tempfile.TemporaryDirectory() as temp:
            deb = self.build(temp, md5sums=False); root = Path(temp)/'root'
            self.install_listing(root, layer.generated_md5sums(deb))
            self.assertFalse(layer.matches_installed(deb, 'demo', '1.1', 'all', root))


class BootFirmwareLayer(unittest.TestCase):
    """/boot/firmware config-user.txt, 3-way config.txt merge, custom DTB/DTBO."""

    def _setup_env(self, temp, old_cfg, live_cfg, new_cfg, *, old_kernel='7.3.7-wc+', new_kernel='7.3.7-wc+'):
        t = Path(temp)
        live = t/'live'
        live_boot = t/'live_boot'
        target_boot = t/'target_boot'
        state = t/'state'
        write(live/'etc/wlan-commander-release', 'WC_VERSION=2.1.51\n')
        write(live/'etc/passwd', 'root:x:0:0:root:/root:/bin/bash\n')
        write(live/'etc/group', 'root:x:0:\n')
        write(live/'var/lib/dpkg/status', stanza('base-files', '13'))
        write(live/'var/lib/apt/extended_states', '')
        (live/'var/lib/dpkg/info').mkdir(parents=True, exist_ok=True)
        base.write(live)

        live_boot.mkdir(parents=True, exist_ok=True)
        (live_boot/'overlays').mkdir(parents=True, exist_ok=True)
        (live_boot/'config.txt').write_text(live_cfg)
        (live_boot/'bcm2712-rpi-5-b.dtb').write_bytes(b'base-dtb')
        (live_boot/'overlays/bcm2712d0.dtbo').write_bytes(b'base-dtbo')
        old_index = {
            'schema': 1,
            'boot': {
                'kernel': old_kernel,
                'config_txt': old_cfg,
                'dtbs': ['bcm2712-rpi-5-b.dtb'],
                'dtbos': ['bcm2712d0.dtbo'],
            },
        }
        (live_boot/'wc-base-index.json.gz').write_bytes(gzip.compress(json.dumps(old_index).encode()))

        target_boot.mkdir(parents=True, exist_ok=True)
        (target_boot/'overlays').mkdir(parents=True, exist_ok=True)
        (target_boot/'config.txt').write_text(new_cfg)
        (target_boot/'bcm2712-rpi-5-b.dtb').write_bytes(b'new-dtb')
        (target_boot/'overlays/bcm2712d0.dtbo').write_bytes(b'new-dtbo')

        new_index = {
            'schema': 1,
            'version': '2.1.52',
            'root_free_bytes': 1500 * layer.MIB,
            'dpkg_status': stanza('base-files', '13'),
            'accounts': {'passwd': 'root:x:0:0:root:/root:/bin/bash\n', 'group': 'root:x:0:\n'},
            'boot': {
                'kernel': new_kernel,
                'config_txt': new_cfg,
                'dtbs': ['bcm2712-rpi-5-b.dtb'],
                'dtbos': ['bcm2712d0.dtbo'],
            },
        }
        new_manifest = dict(schema=1, metadata_schema=1, entries={})
        state.mkdir(parents=True, exist_ok=True)
        (state/'record.json').write_text(json.dumps({'cache': {'complete': True, 'missing': []}}))
        return live, live_boot, target_boot, state, new_index, new_manifest

    def _run_preflight(self, live, live_boot, state, new_index, new_manifest):
        solved = dict(install={}, purge=[], notes=[], conflicts=[], installed_kib=0)
        with patch.object(layer, 'STATE', state), \
             patch.object(layer, 'RECORD', state/'record.json'), \
             patch.object(layer, 'DEBS', state/'debs'), \
             patch.object(layer, 'REPORT', state/'preflight.json'), \
             patch.object(layer, 'CHOICES', state/'choices.json'), \
             patch.object(layer, 'RECEIPTS', state/'receipts'), \
             patch.object(layer, 'record', return_value={}), \
             patch.object(layer, 'resolve', return_value=solved):
            return layer.preflight(new_index, new_manifest, 'a' * 64, live=live, live_boot=live_boot)

    def test_config_user_and_clean_three_way_merge_carry_with_include(self):
        old_cfg = '[all]\narm_64bit=1\nkernel=Image\nenable_uart=1\ninclude wc-board.cfg\n'
        live_cfg = '[all]\narm_64bit=1\ndtoverlay=i2c-rtc,pcf85063a\nkernel=Image\nenable_uart=1\ninclude wc-board.cfg\n'
        new_cfg = '[all]\narm_64bit=1\nkernel=Image\nenable_uart=1\ninclude wc-board.cfg\ninclude wc-display.cfg\n'
        with tempfile.TemporaryDirectory() as temp:
            live, live_boot, target_boot, state, new_index, new_manifest = self._setup_env(
                temp, old_cfg, live_cfg, new_cfg)
            (live_boot/'config-user.txt').write_text('dtparam=spi=on\n')
            plan = self._run_preflight(live, live_boot, state, new_index, new_manifest)
            self.assertEqual(plan['report']['state'], 'ready')
            self.assertIn('/boot/firmware/config-user.txt', plan['report']['carried']['boot'])
            self.assertIn('/boot/firmware/config.txt (merged)', plan['report']['carried']['boot'])
            applied = layer.apply_boot(plan, target_boot, live_boot=live_boot)
            self.assertTrue(applied['config_user'])
            self.assertEqual(applied['config_txt'], 'merged')
            self.assertEqual((target_boot/'config-user.txt').read_text(), 'dtparam=spi=on\n')
            merged_lines = (target_boot/'config.txt').read_text().splitlines()
            self.assertIn('dtoverlay=i2c-rtc,pcf85063a', merged_lines)
            self.assertIn('include wc-display.cfg', merged_lines)
            self.assertIn('include config-user.txt', merged_lines)

    def test_overlapping_config_txt_edits_block_preflight_and_drop_allows_new_image(self):
        old_cfg = '[all]\narm_64bit=1\nkernel=Image\nenable_uart=1\n'
        live_cfg = '[all]\narm_64bit=1\nkernel=Image-custom\nenable_uart=1\n'
        new_cfg = '[all]\narm_64bit=1\nkernel=Image-v2\nenable_uart=1\n'
        with tempfile.TemporaryDirectory() as temp:
            live, live_boot, target_boot, state, new_index, new_manifest = self._setup_env(
                temp, old_cfg, live_cfg, new_cfg)
            plan = self._run_preflight(live, live_boot, state, new_index, new_manifest)
            self.assertEqual(plan['report']['state'], 'blocked')
            conflicts = plan['report']['conflicts']
            self.assertEqual([c['code'] for c in conflicts], ['boot_config_conflict'])
            self.assertEqual(conflicts[0]['id'], 'boot:config.txt')
            with patch.object(layer, 'REPORT', state/'preflight.json'), \
                 patch.object(layer, 'CHOICES', state/'choices.json'):
                layer.choose('a' * 64, ['boot:config.txt'])
            plan2 = self._run_preflight(live, live_boot, state, new_index, new_manifest)
            self.assertEqual(plan2['report']['state'], 'ready')
            applied = layer.apply_boot(plan2, target_boot, live_boot=live_boot)
            self.assertEqual(applied['config_txt'], 'dropped')
            self.assertEqual((target_boot/'config.txt').read_text(), new_cfg)

    def test_custom_dtb_and_dtbo_carry_and_warn_on_kernel_abi_change(self):
        cfg = '[all]\narm_64bit=1\nkernel=Image\n'
        with tempfile.TemporaryDirectory() as temp:
            live, live_boot, target_boot, state, new_index, new_manifest = self._setup_env(
                temp, cfg, cfg, cfg, old_kernel='7.3.7-wc+', new_kernel='7.4.0-wc+')
            (live_boot/'custom-board.dtb').write_bytes(b'custom-dtb-bytes')
            (live_boot/'overlays/custom-hat.dtbo').write_bytes(b'custom-dtbo-bytes')
            plan = self._run_preflight(live, live_boot, state, new_index, new_manifest)
            self.assertEqual(plan['report']['state'], 'ready')
            self.assertIn('/boot/firmware/custom-board.dtb', plan['report']['carried']['boot'])
            self.assertIn('/boot/firmware/overlays/custom-hat.dtbo', plan['report']['carried']['boot'])
            self.assertTrue(any('kernel/DT ABI change (7.3.7-wc+ -> 7.4.0-wc+)' in n['result']
                                for n in plan['report']['notes']))
            applied = layer.apply_boot(plan, target_boot, live_boot=live_boot)
            self.assertEqual(applied['dtbs'], ['custom-board.dtb'])
            self.assertEqual(applied['dtbos'], ['custom-hat.dtbo'])
            self.assertEqual((target_boot/'custom-board.dtb').read_bytes(), b'custom-dtb-bytes')
            self.assertEqual((target_boot/'overlays/custom-hat.dtbo').read_bytes(), b'custom-dtbo-bytes')


class SecretsAndNetworkGate(unittest.TestCase):
    """Secret redaction/mode preservation and VLAN/routing health gate."""

    def test_secrets_preserve_modes_and_never_leak_into_preflight_or_receipts(self):
        with tempfile.TemporaryDirectory() as temp:
            t = Path(temp)
            live = t/'live'
            slot = t/'slot'
            state = t/'state'
            write(live/'etc/wlan-commander-release', 'WC_VERSION=2.1.51\n')
            write(live/'etc/passwd', 'root:x:0:0:root:/root:/bin/bash\n')
            write(live/'etc/group', 'root:x:0:\n')
            write(live/'etc/shadow', 'root:*:1::::::\n', 0o640)
            write(live/'etc/gshadow', 'root:*::\n', 0o640)
            write(live/'var/lib/dpkg/status', stanza('base-files', '13'))
            write(live/'var/lib/apt/extended_states', '')
            (live/'var/lib/dpkg/info').mkdir(parents=True, exist_ok=True)
            (live/'usr/sbin').mkdir(parents=True, exist_ok=True)
            write(live/'usr/sbin/policy-rc.d', '#!/bin/sh\nexit 101\n', 0o755)
            write(live/'etc/ssl/private/old.key', 'OLD-BASE-SECRET\n', 0o600)
            base.write(live)

            shutil.copytree(live, slot, symlinks=True)
            (slot/'etc/ssl/private/old.key').write_text('NEW-BASE-SECRET-SHOULD-NOT-LEAK\n')
            (slot/'etc/ssl/private/old.key').chmod(0o600)

            # Owner creates /root/.ssh (0700) + private key (0600) and edits service key.
            ssh_dir = live/'root/.ssh'
            ssh_dir.mkdir(parents=True, mode=0o700)
            ssh_dir.chmod(0o700)
            secret_ssh = '-----BEGIN OPENSSH PRIVATE KEY-----\nSUPER_SECRET_KEY_MATERIAL\n-----END OPENSSH PRIVATE KEY-----\n'
            write(ssh_dir/'id_ed25519', secret_ssh, 0o600)
            secret_tls = '-----BEGIN PRIVATE KEY-----\nSERVICE_TLS_SECRET_XYZ\n-----END PRIVATE KEY-----\n'
            write(live/'etc/ssl/private/old.key', secret_tls, 0o600)
            write(live/'etc/ssl/private/service.pem', secret_tls, 0o600)

            state.mkdir(parents=True, exist_ok=True)
            (state/'record.json').write_text(json.dumps({'cache': {'complete': True, 'missing': []}}))
            new_index = {
                'schema': 1,
                'version': '2.1.52',
                'root_free_bytes': 1500 * layer.MIB,
                'dpkg_status': stanza('base-files', '13'),
                'accounts': {'passwd': 'root:x:0:0:root:/root:/bin/bash\n', 'group': 'root:x:0:\n'},
            }
            solved = dict(install={}, purge=[], notes=[], conflicts=[], installed_kib=0)
            with patch.object(layer, 'STATE', state), \
                 patch.object(layer, 'RECORD', state/'record.json'), \
                 patch.object(layer, 'DEBS', state/'debs'), \
                 patch.object(layer, 'REPORT', state/'preflight.json'), \
                 patch.object(layer, 'CHOICES', state/'choices.json'), \
                 patch.object(layer, 'RECEIPTS', state/'receipts'), \
                 patch.object(layer, 'record', return_value={}), \
                 patch.object(layer, 'resolve', return_value=solved):
                plan = layer.preflight(new_index, base.load(live/base.MANIFEST), 'a' * 64, live=live)

            preflight_text = (state/'preflight.json').read_text()
            self.assertNotIn('SUPER_SECRET_KEY_MATERIAL', preflight_text)
            self.assertNotIn('SERVICE_TLS_SECRET_XYZ', preflight_text)

            with patch.object(layer, 'STATE', state), \
                 patch.object(layer, 'DEBS', state/'debs'), \
                 patch.object(layer, 'RECEIPTS', state/'receipts'), \
                 patch.object(layer, 'run', side_effect=lambda *a, **k: type('R', (), {'returncode': 0, 'stdout': '', 'stderr': ''})()):
                receipt = layer.apply(plan, slot, 'a' * 64, 'g' * 64, live=live)

            self.assertEqual(os.stat(slot/'root/.ssh').st_mode & 0o777, 0o700)
            self.assertEqual(os.stat(slot/'root/.ssh/id_ed25519').st_mode & 0o777, 0o600)
            self.assertEqual((slot/'root/.ssh/id_ed25519').read_text(), secret_ssh)
            self.assertEqual(os.stat(slot/'etc/ssl/private/service.pem').st_mode & 0o777, 0o600)
            self.assertEqual((slot/'etc/ssl/private/old.key').read_text(), secret_tls)
            self.assertFalse((slot/'etc/ssl/private/old.key.wc-new').exists())

            receipt_text = (state/'receipts'/('g' * 64 + '.json')).read_text()
            self.assertNotIn('SUPER_SECRET_KEY_MATERIAL', receipt_text)
            self.assertNotIn('SERVICE_TLS_SECRET_XYZ', receipt_text)
            self.assertNotIn('NEW-BASE-SECRET-SHOULD-NOT-LEAK', receipt_text)
            self.assertTrue(any(s['path'] == '/root/.ssh/id_ed25519' and s['redacted'] and s['mode'] == '0600'
                                for s in receipt.get('secrets', [])))
            self.assertEqual(layer.redact_secret_text(secret_tls), '[REDACTED PRIVATE KEY]\n')

    def test_user_vlan_management_interface_health_gate_blocks_commit_when_down(self):
        with tempfile.TemporaryDirectory() as temp:
            t = Path(temp)
            live = t/'live'
            write(live/'etc/systemd/network/20-mgmt.netdev', '[NetDev]\nName=eth0.100\nKind=vlan\n\n[VLAN]\nId=100\n')
            write(live/'etc/systemd/network/20-mgmt.network',
                  '[Match]\nName=eth0.100\n\n[Network]\nAddress=10.99.100.5/24\nGateway=10.99.100.1\n')
            write(live/'etc/systemd/network/30-optional.network',
                  '[Match]\nName=eth1\n\n[Link]\nRequiredForOnline=no\n\n[Network]\nDHCP=yes\n')
            changes = {'etc': [
                {'path': 'etc/systemd/network/20-mgmt.netdev', 'change': 'added'},
                {'path': 'etc/systemd/network/20-mgmt.network', 'change': 'added'},
                {'path': 'etc/systemd/network/30-optional.network', 'change': 'added'},
            ]}
            ifaces = layer.systemd_network_interfaces(live, changes)
            self.assertEqual(list(ifaces), ['eth0.100'])

            sysfs = t/'sys'
            (sysfs/'eth0.100').mkdir(parents=True)
            (sysfs/'eth0.100/operstate').write_text('up\n')
            (sysfs/'eth0.100/carrier').write_text('1\n')
            (sysfs/'eth0.100/flags').write_text('0x1103\n')

            def fake_ip(*args, **kwargs):
                if args[:3] == ('ip', '-j', 'addr'):
                    return type('R', (), {'returncode': 0, 'stdout': json.dumps([{'addr_info': [{'family': 'inet', 'scope': 'global', 'local': '10.99.100.5'}]}]), 'stderr': ''})()
                if args[:3] == ('ip', '-j', 'route'):
                    return type('R', (), {'returncode': 0, 'stdout': json.dumps([{'dst': 'default', 'gateway': '10.99.100.1'}]), 'stderr': ''})()
                return type('R', (), {'returncode': 0, 'stdout': '', 'stderr': ''})()

            with patch.object(layer, 'run', side_effect=fake_ip):
                states = layer.network_interface_states(ifaces, sysfs=sysfs)
            self.assertTrue(states['eth0.100']['active'])
            self.assertTrue(states['eth0.100']['has_address'])
            self.assertTrue(states['eth0.100']['has_route'])

            # Simulate trial verify() with eth0.100 up -> pass; then down -> fail!
            receipts = t/'receipts'
            receipts.mkdir()
            (receipts/'g.json').write_text(json.dumps({
                'schema': 1,
                'metadata_protocol': layer.METADATA_PROTOCOL,
                'generation': 'g',
                'packages': {},
                'units': {},
                'network_interfaces': {'eth0.100': dict(states['eth0.100'], sources=ifaces['eth0.100'])},
            }))
            with patch.object(layer, 'RECEIPTS', receipts), \
                 patch.object(layer, 'dpkg_records', return_value={}), \
                 patch.object(layer, 'run', side_effect=fake_ip), \
                 patch.object(layer, 'network_interface_states', return_value={'eth0.100': states['eth0.100']}):
                ok_results = layer.verify('g', wait=0)
            self.assertTrue(all(ok for _, ok, _ in ok_results))

            down_state = {'eth0.100': {'active': False, 'operstate': 'down', 'carrier': False, 'has_address': False, 'has_route': False}}
            with patch.object(layer, 'RECEIPTS', receipts), \
                 patch.object(layer, 'dpkg_records', return_value={}), \
                 patch.object(layer, 'run', side_effect=fake_ip), \
                 patch.object(layer, 'network_interface_states', return_value=down_state):
                fail_results = layer.verify('g', wait=0)
            net_check = [r for r in fail_results if r[0] == 'user network interfaces up']
            self.assertEqual(len(net_check), 1)
            self.assertFalse(net_check[0][1])
            self.assertIn('eth0.100 down', net_check[0][2])


if __name__ == '__main__':
    unittest.main()
