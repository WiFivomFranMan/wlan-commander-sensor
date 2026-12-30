#!/usr/bin/env python3
"""Radio readiness producer: identity, regulatory unlock order, tuning, and the file contract.

Every fixture is synthetic: locally administered MACs (02:00:00:…), invented bus paths, and
`iw` text built from a model rather than copied from a unit.
"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

BASE = Path(__file__).resolve().parents[1] / 'packaging/unified'
sys.path.insert(0, str(BASE / 'runtime'))
import wc_radio_readiness as rr  # noqa: E402
import wc_resources  # noqa: E402

TWO = list(range(2412, 2473, 5))
FIVE = list(range(5180, 5321, 20)) + list(range(5500, 5721, 20)) + list(range(5745, 5886, 20))
SIX = list(range(5955, 7116, 20))

# name: (bus kind, vendor, device, subsystem, driver, bands, self-managed, max width)
CHIPS = {
    'be200': ('pci', '0x8086', '0x272b', '0x00f4', 'iwlwifi', '256', True, 320),
    'ax210': ('pci', '0x8086', '0x2725', '0x0024', 'iwlwifi', '256', True, 160),
    'mt7921u': ('usb', '0e8d', '7961', '', 'mt7921u', '256', False, 160),
    'mt7925u': ('usb', '0e8d', '7925', '', 'mt7925u', '256', False, 160),
    'wcn7850': ('pci', '0x17cb', '0x1107', '0x3378', 'ath12k_wifi7_pci', '256', False, 320),
    'brcmfmac': ('sdio', '0x02d0', '0xa9a6', '', 'brcmfmac', '25', False, 80),
}


class Done:
    def __init__(self, code=0, out='', err=''):
        self.returncode, self.stdout, self.stderr = code, out, err


class Machine:
    """A sensor: sysfs on disk plus an `iw`/`ip` that obeys the measured driver rules."""

    def __init__(self, root, radios, global_country='00', op_modules=('iwlmld',)):
        self.root = Path(root)
        self.sys = self.root / 'sys'
        self.proc = self.root / 'proc'
        self.kmsg = self.root / 'kmsg'
        self.kmsg.write_text('')
        (self.proc / 'sys/kernel/random').mkdir(parents=True)
        (self.proc / 'sys/kernel/random/boot_id').write_text('boot-a\n')
        (self.proc / 'uptime').write_text('120.00 400.00\n')
        (self.proc / 'modules').write_text(''.join(m + ' 1 0 - Live 0x0\n' for m in op_modules))
        (self.sys / 'class/net').mkdir(parents=True)
        (self.sys / 'class/ieee80211').mkdir(parents=True)
        self.global_country = global_country
        self.phys, self.ifaces, self.commands = {}, {}, []
        self.scan_hangs, self.scan_asserts, self.violations = set(), set(), []
        self.time = 0.0
        # WCN7850 receivers at low gain, those that stay good for the rest of the boot, scans under way.
        self.deaf, self.immune, self.priming, self.used_six = set(), set(), {}, set()
        self.crashes = set()  # 'scan' or 'freq': the command that restarts the ath12k firmware
        for index, (name, slot, interfaces) in enumerate(radios):
            self.add_radio('phy%d' % index, name, slot, interfaces)

    # -- sysfs ---------------------------------------------------------------
    def add_radio(self, phy, name, slot, interfaces, mac=None):
        kind, vendor, device, subsystem, driver, bands, self_managed, max_width = CHIPS[name]
        drivers = self.sys / 'bus/drivers' / driver
        drivers.mkdir(parents=True, exist_ok=True)
        if kind == 'pci':
            dev = self.sys / 'devices/platform/fe000000.pcie/pci0000:00/0000:00:00.0' / ('0000:0%d:00.0' % slot)
            dev.mkdir(parents=True)
            for file, value in (('vendor', vendor), ('device', device), ('subsystem_device', subsystem)):
                (dev / file).write_text(value + '\n')
        elif kind == 'usb':
            usb = self.sys / 'devices/platform/usb/usb1' / ('1-%d' % slot)
            dev = usb / ('1-%d:1.0' % slot)
            dev.mkdir(parents=True)
            (usb / 'idVendor').write_text(vendor + '\n')
            (usb / 'idProduct').write_text(device + '\n')
        else:
            dev = self.sys / 'devices/platform/mmc/mmc1:0001' / ('mmc1:0001:%d' % slot)
            dev.mkdir(parents=True)
            (dev / 'vendor').write_text(vendor + '\n')
            (dev / 'device').write_text(device + '\n')
        if driver.startswith('ath12k'):
            (dev / 'mhi0/mhi0_IPCR').mkdir(parents=True)
        (dev / 'driver').symlink_to(drivers)
        node = self.sys / 'class/ieee80211' / phy
        node.mkdir()
        (node / 'device').symlink_to(dev)
        (node / 'macaddress').write_text((mac or '02:00:00:00:00:%02x' % (len(self.phys) + 1)) + '\n')
        frequencies = TWO + (FIVE if '5' in bands else []) + (SIX if '6' in bands else [])
        self.phys[phy] = dict(name=name, driver=driver, self_managed=self_managed, max_width=max_width,
                              frequencies=frequencies, country='00', device=dev)
        for iface, kind_, up in interfaces:
            self.add_iface(phy, iface, kind_, up)

    def restart_firmware(self, phy):
        """The phy stays; the MHI channel device is a new node (a new inode, as in sysfs)."""
        mhi = self.phys[phy]['device'] / 'mhi0'
        (mhi / 'new').mkdir()  # before the old one goes, so the test filesystem cannot reuse its inode
        (mhi / 'mhi0_IPCR').rmdir()
        (mhi / 'new').rename(mhi / 'mhi0_IPCR')

    def remove_radio(self, phy):
        for name in [n for n, i in self.ifaces.items() if i['phy'] == phy]:
            self.del_iface(name)
        node = self.sys / 'class/ieee80211' / phy
        (node / 'device').unlink()
        (node / 'macaddress').unlink()
        node.rmdir()
        shutil.rmtree(self.phys[phy]['device'])
        del self.phys[phy]

    def add_iface(self, phy, name, kind, up=False, channel=None):
        self.ifaces[name] = dict(phy=phy, type=kind, up=up, channel=channel)
        net = self.sys / 'class/net' / name
        net.mkdir()
        (net / 'phy80211').symlink_to(self.sys / 'class/ieee80211' / phy)
        self.flags(name)

    def del_iface(self, name):
        net = self.sys / 'class/net' / name
        (net / 'phy80211').unlink()
        (net / 'flags').unlink()
        net.rmdir()
        del self.ifaces[name]

    def flags(self, name):
        (self.sys / 'class/net' / name / 'flags').write_text('0x1003\n' if self.ifaces[name]['up'] else '0x1002\n')

    # -- model ---------------------------------------------------------------
    def disabled(self, phy, mhz):
        p = self.phys[phy]
        country = p['country'] if p['self_managed'] else self.global_country
        if mhz == 2484:
            return True
        return mhz >= 5925 and country == '00'

    def bus_id(self, phy):
        return self.phys[phy]['device'].name

    def iwlmld(self):
        return 'iwlmld' in (self.proc / 'modules').read_text()

    def check_iwlmld(self, phy):
        p = self.phys[phy]
        if p['driver'] != 'iwlwifi' or not self.iwlmld():
            return
        up = [i for i in self.ifaces.values() if i['phy'] == phy and i['up']]
        if any(i['type'] == 'monitor' for i in up) and any(i['type'] == 'managed' for i in up):
            self.violations.append(phy)
            with open(self.kmsg, 'a') as log:
                log.write('3,1,1,-;iwlwifi %s: Microcode SW error detected. Restarting 0x0.\n' % self.bus_id(phy))

    # -- commands ------------------------------------------------------------
    def run(self, args, capture_output=True, text=True, timeout=None):
        self.commands.append(list(args))
        if args[:2] == ['iw', 'phy'] and args[3] == 'info':
            if args[2] not in self.phys:
                return Done(1, '', 'no such phy')
            lines = ['Wiphy ' + args[2], '\tSupported interface modes:', '\t\t * managed', '\t\t * monitor',
                     '\tBand 1:', '\t\tFrequencies:']
            for mhz in self.phys[args[2]]['frequencies'] + [2484]:
                channel = (mhz - 2407) // 5 if mhz < 3000 else (mhz - 5000) // 5 if mhz < 5925 else (mhz - 5950) // 5
                lines.append('\t\t\t* %d.0 MHz [%d] %s' % (mhz, channel, '(disabled)' if self.disabled(args[2], mhz)
                                                             else '(20.0 dBm)'))
            return Done(0, '\n'.join(lines) + '\n')
        if args == ['iw', 'dev']:
            out = []
            for phy in self.phys:
                out.append('phy#' + phy[3:])
                for name, i in self.ifaces.items():
                    if i['phy'] == phy:
                        out += ['\tInterface ' + name, '\t\ttype ' + i['type']]
                        if i['channel']:
                            f, w, c = i['channel']
                            out.append('\t\tchannel 1 (%d MHz), width: %d MHz%s, center1: %d MHz' %
                                       (f, w, ' (no HT)' if w == 20 else '', c))
            return Done(0, '\n'.join(out) + '\n')
        if args == ['iw', 'reg', 'get']:
            out = ['global', 'country %s: %s' % (self.global_country, 'DFS-FCC' if self.global_country == 'US' else 'DFS-UNSET'), '']
            for phy, p in self.phys.items():
                if p['self_managed']:
                    out += ['phy#%s (self-managed)' % phy[3:],
                            'country %s: %s' % (p['country'], 'DFS-FCC' if p['country'] == 'US' else 'DFS-UNSET'), '']
            return Done(0, '\n'.join(out))
        if args[:3] == ['ip', 'link', 'set']:
            name, state = args[3], args[4]
            if name not in self.ifaces:
                return Done(1, '', 'Cannot find device')
            phy = self.ifaces[name]['phy']
            p = self.phys[phy]
            if state == 'up' and p['driver'] == 'iwlwifi' and self.iwlmld() and \
                    not any(i['up'] for i in self.ifaces.values() if i['phy'] == phy):
                p['country'] = '00'  # firmware restarts from all-down: the learned country is gone
            if state == 'down' and name in self.priming:
                if self.time - self.priming.pop(name) >= 1.0 and phy in self.deaf:
                    self.deaf.discard(phy)  # a prime before the first 6 GHz use protects from nothing
                    self.immune.add(phy)
            if state == 'down' and p['driver'].startswith('ath12k'):
                self.ifaces[name]['channel'] = None  # whoever lowers it has to put its channel back
                if phy in self.used_six - self.immune:
                    self.deaf.add(phy)  # measured: 6 GHz use, then the monitor lowered
            self.ifaces[name]['up'] = state == 'up'
            self.flags(name)
            self.check_iwlmld(self.ifaces[name]['phy'])
            return Done()
        if args[:2] == ['iw', 'phy'] and args[3:5] == ['interface', 'add']:
            self.add_iface(args[2], args[5], args[7])
            return Done()
        if args[:2] == ['iw', 'dev'] and args[3:] == ['del']:
            if args[2] not in self.ifaces:
                return Done(237, '', 'No such device (-19)')
            self.del_iface(args[2])
            return Done()
        if args[:2] == ['iw', 'dev'] and args[3] == 'scan':
            iface = self.ifaces[args[2]]
            phy = iface['phy']
            if not iface['up']:
                return Done(240, '', 'Network is down (-100)')
            if self.phys[phy]['driver'].startswith('ath12k'):
                if any(i['type'] == 'monitor' and i['up'] for i in self.ifaces.values() if i['phy'] == phy):
                    self.violations.append(phy)
                if 'scan' in self.crashes:
                    self.restart_firmware(phy)
                if self.disabled(phy, int(args[-1])):
                    return Done(234, '', 'command failed: Invalid argument (-22)')
                if int(args[-1]) >= 5000:
                    self.priming[args[2]] = self.time
                return Done(0, '')
            if 'freq' not in args and phy in self.scan_hangs:
                return Done(0, '')  # accepted, but nothing is learned from it
            if phy in self.scan_asserts or phy in self.violations:
                with open(self.kmsg, 'a') as log:
                    log.write('3,2,2,-;iwlwifi %s: Hardware restart was requested\n' % self.bus_id(phy))
                return Done(0, '')
            if 'freq' in args and self.phys[phy]['country'] == '00' and phy not in self.scan_hangs:
                return Done(234, '', 'command failed: Invalid argument (-22)')
            if self.phys[phy]['self_managed']:
                self.phys[phy]['country'] = 'US'
            return Done(0, 'BSS 02:00:00:00:99:01(on %s)\n' % args[2])
        if args[:2] == ['iw', 'dev'] and args[3:5] == ['set', 'freq']:
            iface = self.ifaces[args[2]]
            freq = int(args[5])
            if 'freq' in self.crashes and freq != 2437:  # while tuning, not the prime's own restore
                self.crashes.clear()
                self.restart_firmware(iface['phy'])
            width = 20 if args[6] in ('NOHT', 'HT20') else 40 if args[6].startswith('HT40') else int(args[6])
            # iwlmld tunes a monitor on 6 GHz whatever the phy's regulatory flags say.
            ignores_flags = self.phys[iface['phy']]['driver'] == 'iwlwifi' and self.iwlmld()
            if not iface['up'] or (self.disabled(iface['phy'], freq) and not ignores_flags) or \
                    width > self.phys[iface['phy']]['max_width']:
                return Done(1, '', 'Invalid argument (-22)')
            iface['channel'] = (freq, width, int(args[7]) if len(args) > 7 else freq)
            if freq >= 5925:
                self.used_six.add(iface['phy'])
            return Done()
        if args[0] == 'systemctl':
            return Done()
        raise AssertionError('unexpected command ' + ' '.join(args))

    def clock(self):
        return self.time

    def sleep(self, seconds):
        self.time += seconds


class Listener:
    """Pretend traffic on 2.4 and 5 GHz, silence on 6 GHz."""

    def __init__(self, iface):
        self.iface = iface

    def drain(self):
        pass

    def heard(self, low, high, seconds):
        return high < 5925

    def close(self):
        pass


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.broker_calls = []
        self.busy = None
        self.owners = []

    def tearDown(self):
        self.tmp.cleanup()

    def machine(self, radios, **kw):
        self.m = Machine(self.root, radios, **kw)
        return self.m

    def broker(self, request):
        self.broker_calls.append(request)
        if request['op'] == 'acquire':
            if self.busy:
                raise wc_resources.BusyError('Busy: ' + self.busy + '; stop that job first')
            return {'token': 't' * 64}
        return {}

    def system(self, settings=None, defaults=''):
        settings_dir = self.root / 'data-settings'
        settings_dir.mkdir(exist_ok=True)
        if settings:
            (settings_dir / 'regdomain.conf').write_text('options cfg80211 ieee80211_regdom=%s\n' % settings)
        (self.root / 'defaults').write_text(defaults)
        return rr.System(management_marker=self.root / 'no-management-marker', live_root=self.root / 'run',
                         sysfs=self.m.sys, run=self.m.run, clock=self.m.clock, sleep=self.m.sleep,
                         broker=self.broker, packet_owners=lambda phys: list(self.owners),
                         output=self.root / 'run/wlan-commander/radio-inventory.json',
                         retries=self.root / 'run/wlan-commander/radio-readiness.retries',
                         asserted=self.root / 'run/wlan-commander/radio-readiness.asserted',
                         primed=self.root / 'run/wlan-commander/radio-readiness.primed',
                         monitor_lock=self.root / 'run/wc-monitor.lock', settings=settings_dir,
                         defaults=self.root / 'defaults', kmsg=str(self.m.kmsg), proc=self.m.proc,
                         listener=Listener, drvinfo=lambda iface: ('7.3.0', 'fw-' + iface),
                         now=lambda: '2026-11-17T12:00:00Z')

    def produce(self, **kw):
        system = self.system(**kw)
        self.assertEqual(rr.run(system), 0)
        return json.loads(system.output.read_text()), system

    def radio(self, document, phy):
        return next(r for r in document['radios'] if r['phy'] == phy)


class Identity(Base):
    def test_every_chip_family_fingerprint_matches_the_phone_probe(self):
        self.machine([('be200', 1, [('wlan0', 'managed', False), ('mon0', 'monitor', True)]),
                      ('ax210', 2, [('wlan1', 'managed', False)]),
                      ('mt7921u', 1, [('wlan2', 'managed', False)]),
                      ('mt7925u', 2, [('wlan3', 'managed', False)]),
                      ('wcn7850', 3, [('wlan4', 'managed', False)]),
                      ('brcmfmac', 1, [('wlan5', 'managed', False)])])
        document, _ = self.produce(settings='US')
        prints = {r['chip']: r['fingerprint'] for r in document['radios']}
        self.assertEqual(sorted(prints), ['Broadcom BCM43455', 'Intel AX210', 'Intel BE200', 'MT7921U',
                                          'MT7925U', 'Qualcomm WCN7850'])
        be200 = prints['Intel BE200']
        self.assertEqual(be200, dict(bus_path='platform/fe000000.pcie/pci0000:00/0000:00:00.0/0000:01:00.0',
                                     vendor_id='8086', device_id='272b', subsystem_device_id='00f4',
                                     driver='iwlwifi', mac='02:00:00:00:00:01'))
        usb = prints['MT7925U']
        self.assertEqual(usb['bus_path'], 'platform/usb/usb1/1-2/1-2:1.0')
        self.assertEqual((usb['vendor_id'], usb['device_id'], usb['subsystem_device_id']), ('0e8d', '7925', ''))
        sdio = prints['Broadcom BCM43455']
        self.assertEqual((sdio['vendor_id'], sdio['device_id'], sdio['driver']), ('02d0', 'a9a6', 'brcmfmac'))
        for radio in document['radios']:
            self.assertNotIn('phy', radio['fingerprint'])
            self.assertFalse(any(v.startswith('0x') for v in radio['fingerprint'].values()))
        self.assertEqual(document['regulatory'], dict(country='US', source='wc-config', dfs_region='unset'))
        self.assertEqual(self.radio(document, 'phy0')['firmware_version'], 'fw-mon0')

    def test_swapped_card_in_the_same_slot_is_a_new_radio(self):
        m = self.machine([('be200', 1, [('wlan0', 'managed', False)]), ('mt7921u', 1, [('wlan1', 'managed', False)])])
        first, _ = self.produce()
        old = rr.key(self.radio(first, 'phy1')['fingerprint'])
        m.remove_radio('phy1')
        m.add_radio('phy2', 'mt7925u', 1, [('wlan2', 'managed', False)], mac='02:00:00:00:00:77')
        writes = []
        original = rr.publish
        rr.publish = lambda system, document: writes.append(document['status']) or original(system, document)
        try:
            second, _ = self.produce()
        finally:
            rr.publish = original
        self.assertEqual(writes[0], 'pending', 'a hardware change is announced before the slow work')
        new = rr.key(self.radio(second, 'phy2')['fingerprint'])
        self.assertNotEqual(old, new)
        self.assertEqual(new.split('|')[0], old.split('|')[0], 'same USB port, different card')
        self.assertEqual([r['chip'] for r in second['radios']], ['Intel BE200', 'MT7925U'])
        self.assertGreater(second['generation'], first['generation'])
        self.assertEqual(self.radio(second, 'phy0')['unlock'], 'done', 'the untouched card keeps its facts')

    def test_management_radio_is_listed_but_never_touched(self):
        m = self.machine([('be200', 1, [('wlan0', 'managed', False)]), ('mt7921u', 1, [('wcmgmt0', 'managed', True)])])
        marker = self.root / 'management-driver'
        marker.write_text('mt7921u\n')
        system = self.system()
        system.management_marker = marker
        rr.run(system)
        document = json.loads(system.output.read_text())
        radio = self.radio(document, 'phy1')
        self.assertEqual((radio['role'], radio['tuning'], radio['errors']), ('management', 'skipped', []))
        self.assertFalse([c for c in m.commands if 'wcmgmt0' in c or 'phy1' in c and c[-1] != 'info'])


class Unlock(Base):
    def test_be200_fresh_boot_unlocks_with_every_monitor_down_and_restores(self):
        m = self.machine([('be200', 1, [('wlan0', 'managed', False), ('mon0', 'monitor', True)])])
        m.ifaces['mon0']['channel'] = (5180, 20, 5180)
        document, system = self.produce()
        self.assertEqual(m.violations, [], 'monitor UP beside an UP managed interface asserts iwlmld')
        radio = self.radio(document, 'phy0')
        self.assertEqual((document['status'], radio['unlock'], radio['tuning'], radio['errors']),
                         ('ready', 'done', 'done', []))
        # Stated as it is after the monitor came back up: iwlmld forgot the country again.
        self.assertEqual([s for s, v in radio['regulatory_unlock'].items() if v == 'locked'],
                         ['6-unii5', '6-unii6', '6-unii7', '6-unii8'])
        self.assertEqual(document['regulatory'], dict(country='US', source='firmware', dfs_region='unset'))
        self.assertEqual(radio['regulatory'], dict(country='00', dfs_region='unset', self_managed=True,
                                                   learned_country='US'))
        scans = [c for c in m.commands if 'scan' in c]
        self.assertEqual(scans, [['iw', 'dev', 'wlan0', 'scan', 'trigger'],
                                 ['iw', 'dev', 'wlan0', 'scan', 'trigger', 'freq', '5975', '6115', '6535', '6895']])
        self.assertFalse([c for c in m.commands if c[:3] == ['iw', 'reg', 'set']])
        self.assertEqual((m.ifaces['wlan0']['up'], m.ifaces['mon0']['up'], m.ifaces['mon0']['channel']),
                         (False, True, (5180, 20, 5180)), 'left exactly as found')
        tuned = {(t['frequency_mhz'], t['result']): t['widths_mhz'] for t in radio['tunable']}
        self.assertEqual(tuned[(5955, 'accepted')], [20, 40, 80, 160, 320])
        self.assertEqual(tuned[(2412, 'verified')], [20, 40])
        self.assertEqual(tuned[(5180, 'verified')], [20, 40, 80, 160])
        self.assertEqual(oct(system.output.stat().st_mode & 0o777), '0o644')
        self.assertFalse(system.output.with_name('radio-inventory.json.tmp').exists())
        self.assertEqual((document['schema'], document['schema_version'], document['boot_id']),
                         ('wlan-commander.radio-inventory', 1, 'boot-a'))
        self.assertEqual(document['generation'], 2, 'pending, then ready')
        self.assertEqual(list(document)[:5], ['schema', 'schema_version', 'generation', 'produced_at', 'boot_id'])

    def test_phy_without_a_managed_interface_gets_a_temporary_one_on_the_same_phy(self):
        m = self.machine([('be200', 1, [('mon0', 'monitor', False)])])
        document, _ = self.produce()
        self.assertIn(['iw', 'phy', 'phy0', 'interface', 'add', 'wcrr0', 'type', 'managed'], m.commands)
        self.assertIn(['iw', 'dev', 'wcrr0', 'scan', 'trigger'], m.commands)
        self.assertEqual(sorted(m.ifaces), ['mon0'], 'temporary interfaces are removed')
        self.assertEqual(self.radio(document, 'phy0')['interfaces'], [dict(name='mon0', mode='monitor')])
        # The scan unlocked 6 GHz with everything down; raising the monitor to tune lost it again.
        radio = self.radio(document, 'phy0')
        self.assertEqual((radio['regulatory_unlock']['6-unii5'], radio['regulatory']['learned_country']),
                         ('locked', 'US'), 'stated as it is after the run, not as it was mid-run')

    def test_iwlmvm_only_keeps_the_monitor_up_while_scanning(self):
        m = self.machine([('ax210', 1, [('wlan0', 'managed', False), ('mon0', 'monitor', False)])],
                         op_modules=('iwlmvm',))
        self.produce()
        scan = m.commands.index(['iw', 'dev', 'wlan0', 'scan', 'trigger'])
        self.assertIn(['ip', 'link', 'set', 'mon0', 'up'], m.commands[:scan])
        self.assertFalse(m.ifaces['mon0']['up'], 'restored to down afterwards')

    def test_non_intel_radios_are_recorded_without_a_regulatory_scan(self):
        m = self.machine([('mt7925u', 1, [('wlan0', 'managed', False)]), ('wcn7850', 1, [('wlan1', 'managed', False)])])
        document, _ = self.produce()
        self.assertEqual([c for c in m.commands if 'scan' in c or c[:3] == ['iw', 'reg', 'set']],
                         [['iw', 'dev', 'wlan1', 'scan', 'trigger', 'freq', '5180']], 'the WCN7850 prime only')
        for radio in document['radios']:
            self.assertEqual(radio['unlock'], 'not-applicable')
            self.assertEqual(radio['regulatory_unlock']['6-unii5'], 'locked', 'country 00 has no 6 GHz')
            self.assertTrue(radio['tunable'])
        self.assertEqual(document['regulatory'], dict(country='00', source='unset', dfs_region='unset'))

    def test_brcmfmac_never_gets_a_temporary_interface(self):
        m = self.machine([('brcmfmac', 1, [('wlan0', 'managed', False)])])
        document, _ = self.produce()
        self.assertFalse([c for c in m.commands if 'add' in c])
        self.assertEqual((self.radio(document, 'phy0')['tuning'], document['status']), ('skipped', 'ready'))

    def test_a_firmware_assert_is_reported_and_the_radio_is_left_alone_for_the_boot(self):
        m = self.machine([('be200', 1, [('wlan0', 'managed', False), ('mon0', 'monitor', True)])])
        m.scan_asserts.add('phy0')
        document, system = self.produce()
        radio = self.radio(document, 'phy0')
        self.assertEqual((document['status'], radio['unlock']), ('partial', 'failed'))
        self.assertEqual([e['code'] for e in radio['errors']], ['FIRMWARE_ASSERT'])
        self.assertFalse([c for c in m.commands if 'set' in c and 'freq' in c], 'no tuning after an assert')
        m.commands.clear()
        system.output.unlink()
        document = self.produce()[0]
        self.assertFalse([c for c in m.commands if 'scan' in c], 'never retried in the same boot')
        self.assertEqual(self.radio(document, 'phy0')['unlock'], 'skipped')

    def test_hung_scan_cannot_spin_the_producer(self):
        m = self.machine([('be200', 1, [('wlan0', 'managed', False)])])
        original = m.run

        def hang(args, **kw):
            if args[-1] == 'scan':
                m.commands.append(list(args))
                raise AssertionError('a waiting `iw scan` hung and spun a core on a BE200')
            return original(args, **kw)
        m.run = hang
        document, _ = self.produce()
        self.assertEqual(self.radio(document, 'phy0')['regulatory']['learned_country'], 'US')
        self.assertLessEqual(m.time, 20.0, 'the country wait is bounded')

    def test_scan_timeout_is_an_error_only_when_nothing_was_learned(self):
        m = self.machine([('be200', 1, [('wlan0', 'managed', False)])])
        m.scan_hangs.add('phy0')
        document, _ = self.produce()
        radio = self.radio(document, 'phy0')
        self.assertEqual(radio['errors'], [], 'the targeted scan still taught it the country')
        self.assertEqual(radio['regulatory']['learned_country'], 'US')

        m2_root = self.root / 'second'
        m2_root.mkdir()
        self.root, saved = m2_root, self.root
        try:
            m = self.machine([('be200', 1, [('wlan0', 'managed', False)])])
            m.scan_hangs.add('phy0')
            m.run_targeted_fails = True
            original = m.run

            def no_learning(args, **kw):
                if 'scan' in args:
                    m.commands.append(list(args))
                    return Done(0, '')  # the trigger is accepted and the firmware learns nothing
                return original(args, **kw)
            m.run = no_learning
            document, _ = self.produce()
        finally:
            self.root = saved
        radio = self.radio(document, 'phy0')
        self.assertEqual([e['code'] for e in radio['errors']], ['REG_SCAN_TIMEOUT'])
        self.assertEqual(document['status'], 'partial')


class ReceiverPrime(Base):
    SCAN = ['iw', 'dev', 'wlan0', 'scan', 'trigger', 'freq', '5180']
    BOTH = [('wlan0', 'managed', False), ('mon0', 'monitor', True)]

    def wcn(self, interfaces=None):
        m = self.machine([('wcn7850', 1, self.BOTH if interfaces is None else interfaces)], global_country='US')
        if 'mon0' in m.ifaces:
            m.ifaces['mon0']['channel'] = (2437, 20, 2437)
        return m

    def scans(self):
        return [c for c in self.m.commands if 'scan' in c]

    def failing(self, m, words, code=240, err='command failed: Device or resource busy (-16)'):
        original = m.run

        def run(args, **kw):
            if all(w in args for w in words):
                m.commands.append(list(args))
                return Done(code, '', err)
            return original(args, **kw)
        m.run = run
        return original

    def assert_restored(self, m, names=('mon0', 'wlan0')):
        self.assertEqual(sorted(m.ifaces), sorted(names))
        self.assertEqual((m.ifaces['mon0']['up'], m.ifaces['mon0']['channel']), (True, (2437, 20, 2437)))
        self.assertFalse(any(i['up'] for i in m.ifaces.values() if i['type'] == 'managed'))

    def test_a_boot_primes_after_the_tuning_with_every_monitor_down_and_restores(self):
        m = self.wcn()
        document, _ = self.produce()
        radio = self.radio(document, 'phy0')
        self.assertEqual((document['status'], radio['receiver_prime'], radio['tuning'], radio['errors']),
                         ('ready', 'done', 'done', []))
        self.assertEqual((m.deaf, m.violations, self.scans()), (set(), [], [self.SCAN]))
        self.assertGreater(m.commands.index(self.SCAN), max(i for i, c in enumerate(m.commands)
                                                            if c[3:5] == ['set', 'freq'] and c[5] != '2437'),
                           'primed after the tuning, which is what makes the card deaf')
        self.assertEqual(m.immune, {'phy0'})
        self.assert_restored(m)

    def test_a_second_monitor_is_lowered_too_and_a_down_one_stays_down(self):
        m = self.wcn(self.BOTH + [('mon1', 'monitor', True), ('mon2', 'monitor', False)])
        self.produce()
        self.assertEqual((m.deaf, m.violations), (set(), []))
        self.assertEqual([m.ifaces[n]['up'] for n in ('mon0', 'mon1', 'mon2')], [True, True, False])
        self.assertFalse([c for c in m.commands if 'mon2' in c])

    def test_without_a_managed_interface_a_temporary_one_is_used_and_removed(self):
        m = self.wcn([('mon0', 'monitor', True)])
        self.produce()
        self.assertIn(['iw', 'dev', 'wcrr0', 'scan', 'trigger', 'freq', '5180'], m.commands)
        self.assertEqual(m.deaf, set())
        self.assert_restored(m, ['mon0'])

    def test_every_failing_step_restores_the_monitor_and_is_reported(self):
        steps = {'monitor down': (self.BOTH, ['mon0', 'down']), 'managed up': (self.BOTH, ['wlan0', 'up']),
                 'scan': (self.BOTH, ['scan']), 'temporary add': (self.BOTH[1:], ['add', 'wcrr0'])}
        for name, (interfaces, words) in steps.items():
            with self.subTest(name), tempfile.TemporaryDirectory() as root:
                self.root = Path(root)
                m = self.wcn(interfaces)
                self.failing(m, words)
                document, _ = self.produce()
                radio = self.radio(document, 'phy0')
                self.assertEqual((document['status'], radio['receiver_prime'], [e['code'] for e in radio['errors']]),
                                 ('partial', 'failed', ['RECEIVER_PRIME_FAILED']))
                self.assertIn('resource busy', radio['errors'][0]['detail'])
                self.assertEqual(radio['tuning'], 'done', 'the other facts are still collected')
                self.assert_restored(m, [i[0] for i in interfaces])
                self.assertIn(['systemctl', '--no-block', 'start', 'wc-radio-readiness-retry.timer'], m.commands)

    def test_an_exception_in_the_scan_still_restores_the_monitor(self):
        m = self.wcn()
        system = self.system()

        def sleep(seconds):
            m.time += seconds
            if seconds == rr.PRIME_SECONDS:
                raise RuntimeError('boom')
        system.sleep = sleep
        rr.run(system)
        self.assertEqual(json.loads(system.output.read_text())['status'], 'failed')
        self.assert_restored(m)

    def test_a_failed_prime_runs_again_and_a_good_one_does_not(self):
        m = self.wcn()
        original = self.failing(m, ['scan'])
        self.produce()
        self.assertEqual(m.deaf, {'phy0'})
        m.run = original
        m.commands.clear()
        document, _ = self.produce()
        self.assertEqual((document['status'], self.radio(document, 'phy0')['receiver_prime'], m.deaf),
                         ('ready', 'done', set()))
        self.assertFalse([c for c in m.commands if c[3:5] == ['set', 'freq'] and c[5] != '2437'], 'tuning is reused')
        self.assert_restored(m)
        m.commands.clear()
        self.assertEqual(self.produce()[0], document)
        self.assertFalse([c for c in m.commands if 'scan' in c or c[0] == 'ip'])

    def test_a_new_tuning_pass_is_followed_by_a_new_prime(self):
        m = self.wcn()
        self.produce(defaults='RADIO_READINESS_TUNE=off\n')
        self.assertEqual(self.scans(), [self.SCAN])
        m.commands.clear()
        self.produce()
        self.assertEqual((self.scans(), m.deaf), ([self.SCAN], set()))

    def test_a_firmware_restart_a_new_phy_and_a_new_card_are_each_primed_again(self):
        m = self.wcn()
        self.produce()
        m.commands.clear()
        m.restart_firmware('phy0')
        self.produce()
        self.assertEqual(self.scans(), [self.SCAN])
        self.assert_restored(m)
        m.commands.clear()
        m.add_radio('phy1', 'wcn7850', 2, [], mac='02:00:00:00:00:09')  # keeps phy0's inode from being reused
        node = m.sys / 'class/ieee80211'
        (node / 'phy0').rename(node / 'phy2')  # the same card registered again
        shutil.copytree(node / 'phy2', node / 'phy3', symlinks=True)
        shutil.rmtree(node / 'phy2')
        m.phys['phy3'] = m.phys.pop('phy0')
        for i in m.ifaces.values():
            i['phy'] = 'phy3'
        for name in m.ifaces:
            (m.sys / 'class/net' / name / 'phy80211').unlink()
            (m.sys / 'class/net' / name / 'phy80211').symlink_to(node / 'phy3')
        document, _ = self.produce()
        self.assertEqual(sorted(c[2] for c in self.scans()), ['wcrr1', 'wlan0'])
        self.assertEqual([r['receiver_prime'] for r in document['radios']], ['done', 'done'])

    def test_a_restart_while_the_check_runs_gets_another_pass(self):
        m = self.wcn()
        system = self.system()
        original = rr.publish

        def publish(s, document):
            if document['status'] == 'ready' and len(self.scans()) == 1:
                m.restart_firmware('phy0')
            return original(s, document)
        rr.publish = publish
        try:
            rr.run(system)
        finally:
            rr.publish = original
        self.assertEqual(self.scans(), [self.SCAN, self.SCAN])

    def test_firmware_that_we_restart_is_left_alone_for_the_boot(self):
        for crash in ('scan', 'freq'):
            with self.subTest(crash), tempfile.TemporaryDirectory() as root:
                self.root = Path(root)
                m = self.wcn()
                m.crashes.add(crash)
                document, _ = self.produce()
                self.assertIn('FIRMWARE_ASSERT', [e['code'] for e in self.radio(document, 'phy0')['errors']])
                self.assertEqual(len(self.scans()), 1 if crash == 'scan' else 0)
                self.assertTrue(m.ifaces['mon0']['up'])
                m.commands.clear()
                self.produce()  # what udev starts after the restart
                self.assertFalse([c for c in m.commands if c[0] == 'ip' or 'scan' in c or 'freq' in c])

    def test_a_radio_in_use_is_not_primed_until_it_is_free(self):
        m = self.wcn()
        self.busy = 'Commander capture'
        document, _ = self.produce()
        radio = self.radio(document, 'phy0')
        self.assertEqual((radio['receiver_prime'], radio['errors'][0]['code']), ('deferred', 'RADIO_BUSY'))
        self.assertFalse([c for c in m.commands if c[0] == 'ip' or 'scan' in c])
        self.busy = None
        document, _ = self.produce()
        self.assertEqual((self.radio(document, 'phy0')['receiver_prime'], m.deaf), ('done', set()))

    def test_a_capture_that_starts_during_the_scan_keeps_its_channel(self):
        m = self.wcn()
        system = self.system(defaults='RADIO_READINESS_TUNE=off\n')
        system.packet_owners = lambda phys: [dict(owner='tcpdump', pid=99)] if self.scans() else []
        rr.run(system)
        self.assertTrue(m.ifaces['mon0']['up'])
        self.assertFalse([c for c in m.commands if 'freq' in c and 'set' in c])

    def test_another_channel_is_scanned_where_5180_is_not_allowed(self):
        m = self.wcn()
        original = m.disabled
        m.disabled = lambda phy, mhz: 5000 <= mhz < 5745 or original(phy, mhz)
        self.produce()
        self.assertEqual((self.scans(), m.deaf), ([self.SCAN[:-1] + ['5745']], set()))

    def test_other_radios_and_the_operator_switch(self):
        m = self.machine([('be200', 1, self.BOTH), ('mt7925u', 1, [('wlan1', 'managed', False)]),
                          ('wcn7850', 2, [('wlan2', 'managed', False)])], global_country='US')
        document, _ = self.produce(defaults='RADIO_READINESS_PRIME=off\n')
        self.assertFalse([c for c in m.commands if '5180' in c and 'scan' in c])
        self.assertEqual([r.get('receiver_prime') for r in document['radios']], [None, None, 'skipped'])


class Sessions(Base):
    def test_a_reserved_radio_is_deferred_untouched_and_retried_three_times_at_most(self):
        m = self.machine([('be200', 1, [('wlan0', 'managed', False), ('mon0', 'monitor', True)])])
        self.busy = 'Commander capture'
        document, system = self.produce()
        radio = self.radio(document, 'phy0')
        self.assertEqual((document['status'], radio['unlock'], radio['tuning']), ('partial', 'deferred', 'deferred'))
        self.assertEqual([e['code'] for e in radio['errors']], ['RADIO_BUSY'])
        self.assertFalse([c for c in m.commands if c[0] == 'ip' or 'scan' in c or 'freq' in c])
        self.assertIn(['systemctl', '--no-block', 'start', 'wc-radio-readiness-retry.timer'], m.commands)
        for _ in range(5):
            rr.run(system)
        self.assertEqual(sum(c[0] == 'systemctl' for c in m.commands), 3)
        self.busy = None
        document = self.produce()[0]
        self.assertEqual((document['status'], self.radio(document, 'phy0')['unlock']), ('ready', 'done'))

    def test_an_unreserved_ssh_capture_is_recognised_without_a_broker(self):
        m = self.machine([('be200', 1, [('wlan0', 'managed', False), ('mon0', 'monitor', True)])])
        self.owners = [dict(owner='tcpdump', pid=4242)]

        def no_broker(request):
            raise FileNotFoundError('no control socket')
        system = self.system()
        system.broker = no_broker
        rr.run(system)
        document = json.loads(system.output.read_text())
        self.assertEqual(self.radio(document, 'phy0')['errors'][0]['detail'], 'Busy: tcpdump')
        self.assertFalse([c for c in m.commands if c[0] == 'ip'])

    def test_client_mode_interface_up_means_in_use(self):
        m = self.machine([('be200', 1, [('wlan0', 'managed', True), ('mon0', 'monitor', False)])])
        document, _ = self.produce()
        self.assertIn('wlan0 is up', self.radio(document, 'phy0')['errors'][0]['detail'])
        self.assertEqual(m.violations, [])
        self.assertFalse([c for c in m.commands if c[0] == 'ip'])

    def test_a_capture_starting_mid_tune_is_left_on_its_channel(self):
        m = self.machine([('mt7921u', 1, [('wlan0', 'managed', False), ('mon0', 'monitor', True)])])
        m.ifaces['mon0']['channel'] = (2437, 20, 2437)
        calls = []

        def owners(phys):
            calls.append(phys)
            return [dict(owner='tcpdump', pid=99)] if len(calls) > 3 else []
        system = self.system()
        system.packet_owners = owners
        rr.run(system)
        document = json.loads(system.output.read_text())
        radio = self.radio(document, 'phy0')
        self.assertEqual((radio['tuning'], radio['errors'][0]['code']), ('deferred', 'RADIO_BUSY'))
        last = [c for c in m.commands if c[:3] == ['iw', 'dev', 'mon0']][-1]
        self.assertNotEqual(last[5], '2437', 'never retunes the capture back')

    def test_reservation_is_attached_and_finished(self):
        self.machine([('be200', 1, [('wlan0', 'managed', False)])])
        self.produce()
        self.assertEqual([c['op'] for c in self.broker_calls], ['acquire', 'attach', 'finish'])
        self.assertEqual(self.broker_calls[0]['resources'], ['phy0'])


class FileContract(Base):
    def test_rerun_with_nothing_changed_rewrites_nothing_and_rescans_nothing(self):
        m = self.machine([('be200', 1, [('wlan0', 'managed', False), ('mon0', 'monitor', True)])])
        first, system = self.produce()
        stamp = system.output.stat().st_mtime_ns
        m.commands.clear()
        second = self.produce()[0]
        self.assertEqual(second['generation'], first['generation'])
        self.assertEqual(system.output.stat().st_mtime_ns, stamp)
        self.assertFalse([c for c in m.commands if 'scan' in c or 'freq' in c or c[0] == 'ip'])

    def test_new_boot_restarts_the_generation(self):
        m = self.machine([('mt7921u', 1, [('wlan0', 'managed', False)])])
        first = self.produce()[0]
        (m.proc / 'sys/kernel/random/boot_id').write_text('boot-b\n')
        second = self.produce()[0]
        self.assertEqual((first['generation'], second['boot_id'], second['generation']), (2, 'boot-b', 2))

    def test_producer_failure_is_stated_not_raised(self):
        self.machine([('be200', 1, [('wlan0', 'managed', False)])])
        system = self.system()
        system.run = lambda *a, **k: (_ for _ in ()).throw(RuntimeError('boom'))
        self.assertEqual(rr.run(system), 0)
        document = json.loads(system.output.read_text())
        self.assertEqual((document['status'], document['errors'][0]['code']), ('failed', 'PRODUCER_FAILED'))

    def test_operator_can_turn_the_unlock_off(self):
        m = self.machine([('be200', 1, [('wlan0', 'managed', False)])])
        document, _ = self.produce(defaults='RADIO_READINESS_UNLOCK=off\nRADIO_READINESS_TUNE="off"\n')
        self.assertFalse([c for c in m.commands if c[0] == 'ip' or 'scan' in c])
        self.assertEqual((self.radio(document, 'phy0')['unlock'], document['status']), ('skipped', 'ready'))

    def test_hotplug_debounce_waits_for_quiet(self):
        m = self.machine([('be200', 1, [('wlan0', 'managed', False)])])
        system = self.system()
        sleeps = []

        def sleep(seconds):
            sleeps.append(seconds)
            m.time += seconds
            if len(sleeps) == 2:
                m.add_radio('phy1', 'mt7921u', 1, [('wlan1', 'managed', False)])
        system.sleep = sleep
        result = rr.settle(system)
        self.assertEqual([p for p, _ in result], ['phy0', 'phy1'])
        self.assertGreaterEqual(m.time, 4.0)
        self.assertLessEqual(m.time, 20.0)


class Pure(unittest.TestCase):
    def test_width_forms_match_core(self):
        cases = {(2412, 40): ['2412', 'HT40+'], (2462, 40): ['2462', 'HT40-'], (5180, 20): ['5180', 'NOHT'],
                 (5180, 40): ['5180', 'HT40+'], (5200, 40): ['5200', 'HT40-'], (5180, 80): ['5180', '80', '5210'],
                 (5180, 160): ['5180', '160', '5250'], (5500, 160): ['5500', '160', '5570'],
                 (5745, 160): ['5745', '160', '5815'], (5865, 40): ['5865', 'HT40+'],
                 (5955, 80): ['5955', '80', '5985'], (5955, 320): ['5955', '320', '6105'],
                 (6435, 160): ['6435', '160', '6505'], (6535, 40): ['6535', 'HT40-'],
                 (6535, 320): ['6535', '320', '6425'], (6875, 160): ['6875', '160', '6825']}
        for (freq, width), expected in cases.items():
            self.assertEqual(rr.width_args(freq, width), expected, (freq, width))
        self.assertEqual(rr.width_args(5260, 160), ['5260', '160', '5250'], 'UNII-2 shares the 36-64 block')
        self.assertIsNone(rr.width_args(5865, 320), '320 MHz is 6 GHz only')
        self.assertIsNone(rr.width_args(7115, 320))
        self.assertIsNone(rr.width_args(5935, 40))

    def test_radiotap_channel_field(self):
        # present: TSFT|FLAGS|RATE|CHANNEL; 8 bytes TSFT, flags, rate, then 2+2 channel
        frame = bytes([0, 0, 24, 0]) + (0b1111).to_bytes(4, 'little') + bytes(8) + bytes([0x10, 0x02]) + \
            (5955).to_bytes(2, 'little') + (0x0140).to_bytes(2, 'little') + bytes(2)
        self.assertEqual(rr.radiotap_frequency(frame), 5955)
        extended = bytes([0, 0, 20, 0]) + ((1 << 31) | 0b1010).to_bytes(4, 'little') + bytes(4) + \
            bytes([0x10, 0]) + (2437).to_bytes(2, 'little') + bytes(6)
        self.assertEqual(rr.radiotap_frequency(extended), 2437)
        self.assertIsNone(rr.radiotap_frequency(bytes([0, 0, 8, 0, 0, 0, 0, 0])))
        self.assertIsNone(rr.radiotap_frequency(b'\x01'))

    def test_rebranded_usb_ids_still_name_the_chip(self):
        # A Netgear A9000 enumerates with Netgear's vendor id, not MediaTek's.
        self.assertEqual(rr.chip(dict(vendor_id='0846', device_id='9072', driver='mt7925u')), 'MT7925U')
        self.assertEqual(rr.chip(dict(vendor_id='abcd', device_id='0001', driver='mt7921u')), 'mt7921u abcd:0001')

    def test_segment_states(self):
        freqs = [dict(mhz=2412, disabled=False), dict(mhz=5955, disabled=True), dict(mhz=6435, disabled=False)]
        states = rr.segment_states(freqs)
        self.assertEqual((states['2.4'], states['6-unii5'], states['6-unii6'], states['5-unii1']),
                         ('unlocked', 'locked', 'unlocked', 'not-supported'))
        self.assertEqual(set(rr.segment_states([], known=False).values()), {'unknown'})

    def test_reg_parse(self):
        text = ('global\ncountry US: DFS-FCC\n\t(2400 - 2472 @ 40)\n\n'
                'phy#1 (self-managed)\ncountry 00: DFS-UNSET\n\t(2402 - 2437 @ 40)\n\nphy#2\ncountry DE: DFS-ETSI\n')
        self.assertEqual(rr.parse_reg(text), (('US', 'FCC'), {'phy1': ('00', 'unset')}))

    def test_iw_dev_parse(self):
        text = ('phy#1\n\tInterface mon0\n\t\tifindex 6\n\t\ttype monitor\n'
                '\t\tchannel 229 (7095 MHz), width: 20 MHz (no HT), center1: 7095 MHz\n'
                '\tInterface wlan1\n\t\ttype managed\n\t\tchannel 37 (6135.0 MHz), width: 320 MHz, center1: 6105 MHz\n')
        parsed = rr.parse_iw_dev(text)
        self.assertEqual(parsed['mon0'], dict(phy='phy1', type='monitor',
                                              channel=dict(freq=7095, width=20, noht=True, center1=7095)))
        self.assertEqual(rr.restore_args(parsed['mon0']['channel']), ['7095', 'NOHT'])
        self.assertEqual(rr.restore_args(parsed['wlan1']['channel']), ['6135', '320', '6105'])

    def test_config_defaults_and_overrides(self):
        with tempfile.NamedTemporaryFile('w', suffix='.conf', delete=False) as handle:
            handle.write('# comment\nRADIO_READINESS_TUNE=off  # quiet\nUNRELATED=1\n')
        try:
            values = rr.config(handle.name)
        finally:
            os.unlink(handle.name)
        self.assertEqual((values['RADIO_READINESS_TUNE'], values['RADIO_READINESS_UNLOCK']), ('off', 'on'))
        self.assertNotIn('UNRELATED', values)


class Packaging(unittest.TestCase):
    RUNTIME = BASE / 'runtime'

    def test_units_are_low_impact_and_cannot_write_flash(self):
        service = (self.RUNTIME / 'wc-radio-readiness.service').read_text()
        for line in ('Type=oneshot', 'Nice=19', 'IOSchedulingClass=idle', 'ProtectSystem=strict',
                     'ReadWritePaths=/run', 'PYTHONDONTWRITEBYTECODE=1', 'TimeoutStartSec='):
            self.assertIn(line, service)
        self.assertNotIn('Restart=', service)
        timer = (self.RUNTIME / 'wc-radio-readiness-retry.timer').read_text()
        self.assertIn('OnActiveSec=', timer)
        self.assertNotIn('OnUnitActiveSec', timer, 'not a polling loop')
        rule = (self.RUNTIME / '90-wc-radio-readiness.rules').read_text()
        self.assertIn('SUBSYSTEM=="ieee80211"', rule)
        self.assertIn('systemctl --no-block start wc-radio-readiness.service', rule)
        self.assertRegex(rule, r'(?m)^ACTION=="add", SUBSYSTEM=="mhi", KERNEL=="mhi\*_IPCR", ATTRS\{vendor\}=="0x17cb", '
                               r'ATTRS\{device\}=="0x1107", RUN\+="/usr/bin/systemctl --no-block start ')
        path = (self.RUNTIME / 'wc-radio-readiness.path').read_text()
        self.assertIn('PathChanged=/data/settings/regdomain.conf', path)

    def test_installed_and_enabled_by_the_image(self):
        text = (BASE / 'install-runtime.py').read_text()
        for name in ('wc_radio_readiness.py', 'wc-radio-readiness.service', 'wc-radio-readiness-retry.timer',
                     'wc-radio-readiness.path', '90-wc-radio-readiness.rules'):
            self.assertIn(name, text)
        self.assertIn("'wc-radio-readiness'", text)

    def test_refuses_to_write_outside_run(self):
        system = rr.System(live_root=Path(tempfile.gettempdir()) / 'wc-rr-live-root')
        with self.assertRaises(ValueError):
            rr._live_write(system, Path(tempfile.gettempdir()) / 'elsewhere/radio-inventory.json', '{}')
        self.assertEqual(rr.System().live_root, Path('/run'))
        self.assertTrue(str(rr.OUTPUT).startswith('/run/'))

    def test_never_sets_the_regulatory_domain(self):
        source = (self.RUNTIME / 'wc_radio_readiness.py').read_text()
        self.assertNotIn("'reg', 'set'", source)
        self.assertNotIn('reg set', source.replace('Never `iw reg set`', ''))


if __name__ == '__main__':
    unittest.main()
