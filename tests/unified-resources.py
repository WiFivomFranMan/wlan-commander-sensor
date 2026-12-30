#!/usr/bin/env python3
import importlib.util
from pathlib import Path
import tempfile
import unittest

spec = importlib.util.spec_from_file_location('wc_resources', Path(__file__).resolve().parents[1] /
                                              'packaging/unified/runtime/wc_resources.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class ResourceTests(unittest.TestCase):
    def setUp(self):
        self.now = 100
        self.processes = {10: 'started-at-5', 11: 'started-at-6'}
        self.registry = module.Registry(clock=lambda: self.now,
                                        identity=lambda pid: self.processes.get(pid), external=lambda _: [])

    def acquire(self, owner='Commander capture', resources=None):
        return self.registry.acquire(resources or ['phy0'], owner)['token']

    def test_panel_cannot_preempt_capture_and_other_radio_is_available(self):
        capture = self.acquire()
        self.registry.attach(capture, 10)
        with self.assertRaisesRegex(module.BusyError, 'Commander capture'):
            self.acquire('Profiler')
        self.acquire('Kismet', ['phy1'])
        with self.assertRaises(module.BusyError):
            self.acquire('Update', ['maintenance'])
        with self.assertRaises(module.BusyError):
            self.registry.release(capture)

    def test_the_clock_waits_for_measurements_but_not_for_a_server_that_never_ends(self):
        # A LAN server that starts with the sensor, or a hotspot, kept the clock wrong for as long as it was on.
        for pid, (resources, job) in enumerate(((['tool-iperf3'], 'iperf3'), (['network', 'phy1'], 'network-mode')), 10):
            self.registry.attach(self.registry.acquire(resources, 'Always on', job)['token'], pid)
        self.registry.release(self.acquire('UTC clock correction', ['clock']))
        with self.assertRaises(module.BusyError):
            self.acquire('Update', ['maintenance'])
        capture = self.acquire()
        with self.assertRaisesRegex(module.BusyError, 'Commander capture'):
            self.acquire('UTC clock correction', ['clock'])
        self.registry.release(capture)
        self.acquire('UTC clock correction', ['clock'])
        with self.assertRaisesRegex(module.BusyError, 'UTC clock'):
            self.acquire()
        for resources in (['maintenance'], ['clock']):
            with self.assertRaises(module.BusyError):
                self.acquire('Another', resources)

    def test_pending_expiry_and_process_exit_release_resources(self):
        self.acquire()
        self.now += 61
        token = self.acquire('Profiler')
        self.registry.attach(token, 10)
        self.now += 3600
        with self.assertRaises(module.BusyError):
            self.acquire()
        del self.processes[10]
        self.acquire()

    def test_pid_reuse_does_not_keep_old_job_alive(self):
        self.registry.attach(self.acquire(), 10)
        self.processes[10] = 'started-at-500'
        self.acquire('Scanner')

    def test_long_guard_keeps_reservation_and_cannot_be_released(self):
        token = self.acquire()
        self.registry.guard(token, ['phy0'], 11)
        self.now += 600
        with self.assertRaises(module.BusyError):
            self.acquire('Kismet')
        with self.assertRaises(module.BusyError):
            self.registry.release(token)
        del self.processes[11]
        self.acquire('Kismet')

    def test_capture_attachment_can_overlap_its_own_hop_guard(self):
        token = self.acquire()
        self.registry.guard(token, ['phy0'], 11)
        self.registry.attach(token, 10)
        with self.assertRaises(module.BusyError):
            self.acquire('Profiler')
        del self.processes[10]
        with self.assertRaises(module.BusyError):
            self.acquire('Profiler')
        del self.processes[11]
        self.acquire('Profiler')

    def test_status_never_discloses_tokens(self):
        token = self.acquire()
        self.assertNotIn(token, str(self.registry.status()))
        with self.assertRaises(ValueError):
            self.registry.validate(token, ['phy1'])

    def test_broker_restart_preserves_live_ownership(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / 'leases.json'
            self.registry.state = state
            token = self.acquire()
            self.registry.attach(token, 10)
            self.registry.save()
            restarted = module.Registry(clock=lambda: self.now, identity=lambda pid: self.processes.get(pid),
                                        external=lambda _: [], state=state)
            with self.assertRaises(module.BusyError):
                restarted.acquire(['phy0'], 'Profiler')

    def test_older_unregistered_capture_is_protected(self):
        self.registry.external = lambda _: [{'owner': 'tcpdump', 'pid': 22}]
        with self.assertRaisesRegex(module.BusyError, 'tcpdump'):
            self.acquire('Kismet')

    def test_lldp_discovery_is_not_capture_ownership_but_renamed_capture_is(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            net = root / 'sysnet'
            (net / 'wlan0').mkdir(parents=True)
            (root / 'phy0').mkdir()
            (net / 'wlan0/phy80211').symlink_to(root / 'phy0')
            (net / 'wlan0/ifindex').write_text('3')
            proc = root / 'proc'
            (proc / 'net').mkdir(parents=True)
            (proc / 'net/packet').write_text('header\n0 2 3 0003 3 0 0 103 8973\n')
            (proc / '22/fd').mkdir(parents=True)
            (proc / '22/fd/5').symlink_to('socket:[8973]')
            (proc / '22/comm').write_text('lldpd')
            executable = proc / '22/exe'
            executable.symlink_to('/usr/sbin/lldpd')
            self.assertEqual(module.legacy_packet_owners(['phy0'], net, proc), [])
            executable.unlink()
            executable.symlink_to('/usr/bin/tcpdump')
            self.assertEqual(module.legacy_packet_owners(['phy0'], net, proc)[0]['pid'], 22)

    def test_management_radio_sockets_do_not_block_maintenance(self):
        """A7Z: networkd's DHCP socket on wcmgmt0 refused every update as 'systemd-network'."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            net = root / 'sysnet'
            for name, index, driver in (('wcmgmt0', '4', 'aic8800_fdrv'), ('wlan0', '2', 'iwlwifi')):
                (net / name).mkdir(parents=True)
                (root / ('phy' + index)).mkdir()
                (root / 'drivers' / driver).mkdir(parents=True)
                (net / name / 'phy80211').symlink_to(root / ('phy' + index))
                (net / name / 'ifindex').write_text(index)
                (root / 'devices' / name).mkdir(parents=True)
                (root / 'devices' / name / 'driver').symlink_to(root / 'drivers' / driver)
                (net / name / 'device').symlink_to(root / 'devices' / name)
            proc = root / 'proc'
            (proc / 'net').mkdir(parents=True)
            (proc / 'net/packet').write_text('header\n0 2 3 0003 4 0 0 0 7001\n')
            (proc / '30/fd').mkdir(parents=True)
            (proc / '30/fd/7').symlink_to('socket:[7001]')
            (proc / '30/comm').write_text('systemd-network')
            (proc / '30/exe').symlink_to('/usr/lib/systemd/systemd-networkd')
            marker = root / 'management-driver'
            self.assertEqual(module.legacy_packet_owners(['maintenance'], net, proc, marker)[0]['owner'],
                             'systemd-network')
            marker.write_text('aic8800_fdrv\n')
            self.assertEqual(module.legacy_packet_owners(['maintenance'], net, proc, marker), [])
            (proc / 'net/packet').write_text('header\n0 2 3 0003 2 0 0 0 7001\n')
            self.assertEqual(module.legacy_packet_owners(['maintenance'], net, proc, marker)[0]['pid'], 30)

    def test_mode_transition_reserves_union_atomically_and_cannot_preempt_other_radio(self):
        mode = self.acquire('Hotspot', ['network', 'phy0'])
        self.registry.attach(mode, 10)
        capture = self.acquire('Capture', ['phy1'])
        self.registry.attach(capture, 11)
        with self.assertRaisesRegex(module.BusyError, 'Capture'):
            self.registry.resize(mode, ['network', 'phy0', 'phy1'], 10)
        self.assertEqual(self.registry.get(mode)['resources'], ['network', 'phy0'])
        with self.assertRaises(ValueError):
            self.registry.finish(mode, 11)
        self.registry.finish(capture, 11)
        self.registry.resize(mode, ['network', 'phy0', 'phy1'], 10)
        self.assertEqual(self.registry.get(mode)['resources'], ['network', 'phy0', 'phy1'])
        self.registry.resize(mode, ['network', 'phy1'], 10)
        self.acquire('Independent capture', ['phy0'])



class AttachedTests(unittest.TestCase):
    """module.attached over the real Registry rules; only the transport is replaced."""

    def setUp(self):
        import json, os
        from unittest.mock import patch
        self.pid, self.alive = os.getpid(), {os.getpid()}
        self.registry = module.Registry(identity=lambda pid: 'started' if pid in self.alive else None,
                                        external=lambda _: [], profile=lambda: None)
        call = lambda request, path=None, timeout=10: json.loads(json.dumps(self.registry.dispatch(request, self.pid)))
        item = patch.object(module, 'call', side_effect=call); item.start(); self.addCleanup(item.stop)

    def token(self):
        return self.registry.acquire(['maintenance'], 'Tailscale settings')['token']

    def test_the_owner_gives_its_reservation_back_while_alive(self):
        with module.attached(self.token()):
            self.assertEqual(self.registry.status()[0]['pid'], self.pid)
        self.assertEqual(self.registry.status(), [])

    def test_release_alone_cannot_give_back_an_attached_reservation(self):
        token = self.token()
        self.registry.attach(token, self.pid)
        with self.assertRaisesRegex(module.BusyError, 'Stop the owning process'):
            self.registry.release(token)

    def test_the_blocks_error_wins_and_the_reservation_still_goes(self):
        with self.assertRaisesRegex(RuntimeError, 'the change failed'):
            with module.attached(self.token()):
                raise RuntimeError('the change failed')
        self.assertEqual(self.registry.status(), [])

    def test_a_failed_give_back_after_success_is_a_release_error(self):
        token = self.token()
        with self.assertRaises(module.ReleaseError):
            with module.attached(token):
                self.alive.add(77)
                self.registry.leases[token]['guards']['77'] = 'started'

    def test_a_failed_attach_releases_the_pending_reservation(self):
        token = self.token()
        self.alive.discard(self.pid)
        with self.assertRaisesRegex(ValueError, 'owning process disappeared'):
            with module.attached(token):
                self.fail('the block must not run')
        self.assertEqual(self.registry.leases, {})


if __name__ == '__main__':
    unittest.main()
