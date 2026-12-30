#!/usr/bin/env python3
"""Unit tests for wc-port-diag, wc-wiretap, and wc-capture-spool."""
import gzip
import importlib.machinery
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / 'packaging/unified/runtime'


def load_cli_module(name: str):
    path = RUNTIME / name
    loader = importlib.machinery.SourceFileLoader(name.replace('-', '_'), str(path))
    spec = importlib.util.spec_from_loader(name.replace('-', '_'), loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


port_diag = load_cli_module('wc-port-diag')
wiretap = load_cli_module('wc-wiretap')
spooler = load_cli_module('wc-capture-spool')


def _res(rc=0, stdout='', stderr=''):
    return type('Res', (), {'returncode': rc, 'stdout': stdout, 'stderr': stderr})()


def _build_lldp_frame(switch_name: str, port_id: str, vlan_id: int, poe_watts: float) -> bytes:
    tlvs = bytearray()

    def add_tlv(t: int, val: bytes):
        hdr = ((t & 0x7F) << 9) | (len(val) & 0x1FF)
        tlvs.extend(struct.pack('!H', hdr) + val)

    add_tlv(1, b'\x04' + b'\xaa\xbb\xcc\xdd\xee\xff')  # Chassis ID
    add_tlv(2, b'\x05' + port_id.encode())             # Port ID
    add_tlv(3, struct.pack('!H', 120))                 # TTL
    add_tlv(5, switch_name.encode())                   # System Name
    add_tlv(127, b'\x00\x80\xc2\x01' + struct.pack('!H', vlan_id))  # 802.1 PVID
    add_tlv(127, b'\x00\x12\x0f\x02\x01\x01\x01\x00' + struct.pack('!HH', int(round(poe_watts * 10)), int(round(poe_watts * 10))))
    add_tlv(0, b'')
    eth = b'\x01\x80\xc2\x00\x00\x0e\x00\x11\x22\x33\x44\x55\x88\xcc'
    return eth + bytes(tlvs)


def _build_cdp_frame(device_id: str, port_id: str, vlan_id: int, poe_watts: float) -> bytes:
    tlvs = bytearray()
    for t, v in (
        (0x0001, device_id.encode()),
        (0x0003, port_id.encode()),
        (0x000A, struct.pack('!H', vlan_id)),
        (0x0010, struct.pack('!I', int(round(poe_watts * 1000)))),
    ):
        tlvs.extend(struct.pack('!HH', t, 4 + len(v)) + v)
    cdp_hdr = b'\x02\xb4\x00\x00'
    llc_snap = b'\xaa\xaa\x03\x00\x00\x0c\x20\x00'
    body = llc_snap + cdp_hdr + bytes(tlvs)
    eth = b'\x01\x00\x0c\xcc\xcc\xcc\x00\x11\x22\x33\x44\x55' + struct.pack('!H', len(body))
    return eth + body


def _make_pcap(linktype: int, packets: list[tuple[int, int, bytes]]) -> bytes:
    buf = bytearray(struct.pack('<IHHIIII', 0xA1B2C3D4, 2, 4, 0, 0, 65535, linktype))
    for ts_sec, ts_usec, pkt in packets:
        buf.extend(struct.pack('<IIII', ts_sec, ts_usec, len(pkt), len(pkt)) + pkt)
    return bytes(buf)


class PortDiagTests(unittest.TestCase):
    def test_list_filters_virtual_and_wireless_and_identifies_ssh_and_tap_member(self):
        with tempfile.TemporaryDirectory() as tmp:
            sys_net = Path(tmp) / 'net'
            for name in ('lo', 'wlan0', 'veth12', 'docker0', 'wc-tap0', 'eth0', 'end1'):
                (sys_net / name).mkdir(parents=True)
            (sys_net / 'wlan0/wireless').mkdir()
            (sys_net / 'wc-tap0/bridge').mkdir()
            (sys_net / 'lo/type').write_text('772\n')
            for name in ('wlan0', 'veth12', 'docker0', 'wc-tap0', 'eth0', 'end1'):
                (sys_net / name / 'type').write_text('1\n')
            (sys_net / 'eth0/address').write_text('00:11:22:33:44:55\n')
            (sys_net / 'eth0/operstate').write_text('up\n')
            (sys_net / 'eth0/carrier').write_text('1\n')
            (sys_net / 'eth0/speed').write_text('1000\n')
            (sys_net / 'eth0/duplex').write_text('full\n')
            (sys_net / 'eth0/phydev/driver').parent.mkdir(parents=True)
            os.symlink('/bus/mdio/drivers/Aquantia AQR113C', sys_net / 'eth0/phydev/driver')
            (sys_net / 'eth0/device/driver').parent.mkdir(parents=True)
            os.symlink('/bus/pci/drivers/atlantic', sys_net / 'eth0/device/driver')

            (sys_net / 'end1/address').write_text('00:11:22:33:44:66\n')
            (sys_net / 'end1/operstate').write_text('up\n')
            (sys_net / 'end1/carrier').write_text('1\n')
            os.symlink('/sys/class/net/wc-tap0', sys_net / 'end1/master')

            def fake_run(cmd, timeout=5):
                if cmd[:3] == ['ip', '-j', 'addr']:
                    return _res(0, json.dumps([
                        {'ifname': 'eth0', 'addr_info': [{'family': 'inet', 'local': '192.0.2.50', 'prefixlen': 24}]},
                        {'ifname': 'end1', 'addr_info': []},
                    ]))
                if cmd[:4] == ['ip', '-j', '-4', 'route']:
                    return _res(0, json.dumps([{'dev': 'eth0', 'dst': 'default'}]))
                if cmd[:4] == ['ip', '-j', '-6', 'route']:
                    return _res(0, '[]')
                if cmd[:2] == ['ethtool', '-i']:
                    return _res(0, f'driver: {"atlantic" if cmd[2] == "eth0" else "r8152"}\n')
                if cmd[:1] == ['ethtool']:
                    return _res(0, 'Supported link modes: 1000baseT/Full 10000baseT/Full\nSpeed: 10000Mb/s\nDuplex: Full\nLink detected: yes\n')
                return _res(1)

            res = port_diag.list_ports(sys_net=sys_net, run_fn=fake_run, ssh_ip='192.0.2.50')
            self.assertTrue(res['ok'])
            by_name = {p['iface']: p for p in res['ports']}
            self.assertEqual(set(by_name), {'eth0', 'end1'})
            self.assertTrue(by_name['eth0']['owns_ssh_link'])
            self.assertTrue(by_name['eth0']['owns_default_route'])
            self.assertTrue(by_name['eth0']['supports_clause45_10g'])
            self.assertTrue(by_name['eth0']['supports_tdr'])
            self.assertFalse(by_name['eth0']['tap_member'])
            self.assertTrue(by_name['end1']['tap_member'])
            self.assertEqual(by_name['end1']['tap_master'], 'wc-tap0')

    def test_inspect_downshift_stats_lldp_cdp_and_clause45_snr_grades(self):
        et_out = (
            'Settings for eth0:\n'
            '\tSupported link modes:   100baseT/Full 1000baseT/Full\n'
            '\tAdvertised link modes:  100baseT/Full 1000baseT/Full\n'
            '\tLink partner advertised link modes:  100baseT/Full 1000baseT/Full\n'
            '\tSpeed: 100Mb/s\n'
            '\tDuplex: Full\n'
            '\tAuto-negotiation: on\n'
            '\tMDI-X: off (auto)\n'
            '\tLink detected: yes\n'
        )
        parsed = port_diag.parse_ethtool(et_out)
        self.assertTrue(parsed['downshift_detected'])
        self.assertIn('1000M -> 100M', parsed['downshift_reason'])

        lldp = port_diag._parse_lldp_tlv_packet(_build_lldp_frame('core-sw1', 'Gi1/0/24', 100, 25.5))
        self.assertEqual(lldp['protocol'], 'lldp')
        self.assertEqual(lldp['switch_name'], 'core-sw1')
        self.assertEqual(lldp['port_id'], 'Gi1/0/24')
        self.assertEqual(lldp['vlan_id'], 100)
        self.assertEqual(lldp['poe_watts'], 25.5)

        cdp = port_diag._parse_lldp_tlv_packet(_build_cdp_frame('dist-sw2', 'TenGig1/1', 200, 30.0))
        self.assertEqual(cdp['protocol'], 'cdp')
        self.assertEqual(cdp['switch_name'], 'dist-sw2')
        self.assertEqual(cdp['port_id'], 'TenGig1/1')
        self.assertEqual(cdp['vlan_id'], 200)
        self.assertEqual(cdp['poe_watts'], 30.0)

        # Clause 45 SNR grades: >=6.0 pass, 2.0..5.9 warn, <2.0 fail, <10G fail
        def mk_reader(vals):
            return lambda iface, prtad, devad, reg: vals.get(reg)

        snr_pass = port_diag.read_clause45_10g_snr('eth0', 10000, prtad=0,
                                                   reg_reader=mk_reader({130: 1, 133: 75, 134: 60, 135: 82, 136: 68}))
        self.assertEqual(snr_pass['grade'], 'pass')
        self.assertEqual(snr_pass['min_margin_db'], 6.0)

        snr_warn = port_diag.read_clause45_10g_snr('eth0', 10000, prtad=0,
                                                   reg_reader=mk_reader({130: 1, 133: 35, 134: 60, 135: 70, 136: 68}))
        self.assertEqual(snr_warn['grade'], 'warn')
        self.assertEqual(snr_warn['min_margin_db'], 3.5)

        snr_fail = port_diag.read_clause45_10g_snr('eth0', 10000, prtad=0,
                                                   reg_reader=mk_reader({130: 1, 133: 15, 134: 60, 135: 70, 136: 68}))
        self.assertEqual(snr_fail['grade'], 'fail')

        snr_downshifted = port_diag.read_clause45_10g_snr('eth0', 5000, prtad=0,
                                                          reg_reader=mk_reader({130: 1, 133: 80, 134: 80, 135: 80, 136: 80}))
        self.assertEqual(snr_downshifted['grade'], 'fail')

    def test_cable_test_invalid_iface_and_tdr_status_persistence(self):
        with tempfile.TemporaryDirectory() as tmp:
            sys_net = Path(tmp) / 'net'
            run_dir = Path(tmp) / 'run'
            (sys_net / 'eth0').mkdir(parents=True)
            (sys_net / 'eth0/carrier').write_text('1\n')

            bad = port_diag.cable_test('bad;iface', sys_net=sys_net, run_dir=run_dir)
            self.assertFalse(bad['ok'])

            tdr_out = (
                'Pair A: OK\n'
                'Pair B: Open Circuit, Distance to Fault: 14.5m\n'
                'Pair C: Short within Pair, 8.2m\n'
                'Pair D: Cross-pair Short\n'
            )
            res = port_diag.cable_test(
                'eth0', use_tdr=True, detach=False, sys_net=sys_net, run_dir=run_dir,
                run_fn=lambda cmd, timeout=30: _res(0, tdr_out),
            )
            self.assertTrue(res['ok'])
            self.assertEqual(res['status'], 'completed')
            self.assertTrue(res['carrier_recovered'])
            self.assertEqual(res['pairs']['pair_a'], 'ok')
            self.assertEqual(res['pairs']['pair_b'], 'open')
            self.assertEqual(res['pairs']['pair_c'], 'short')
            self.assertEqual(res['pairs']['pair_d'], 'cross_short')
            self.assertEqual(res['fault_distance_m']['pair_b'], 14.5)
            self.assertEqual(res['fault_distance_m']['pair_c'], 8.2)
            persisted = port_diag.cable_test_status('eth0', run_dir=run_dir)
            self.assertEqual(persisted['status'], 'completed')

    def test_phy_capabilities_conservative_and_unsupported_cable_test_status(self):
        self.assertEqual(port_diag._detect_phy_capabilities('r8152', '', 2500), (False, False))
        self.assertEqual(port_diag._detect_phy_capabilities('macb', 'Broadcom BCM54210E', 1000), (False, False))
        self.assertEqual(port_diag._detect_phy_capabilities('igc', 'Generic PHY', 2500), (False, False))
        self.assertEqual(port_diag._detect_phy_capabilities('ax88179_178a', '', 1000), (False, False))
        self.assertEqual(port_diag._detect_phy_capabilities('rk_gmac-dwmac', 'RTL8211F Gigabit Ethernet', 1000), (False, False))
        self.assertEqual(port_diag._detect_phy_capabilities('stmmac', 'RTL8224 2.5Gbps Ethernet', 2500), (True, False))
        self.assertEqual(port_diag._detect_phy_capabilities('mtk_soc_eth', 'MediaTek MT7530', 1000), (True, False))
        self.assertEqual(port_diag._detect_phy_capabilities('atlantic', 'Aquantia AQR113C', 10000), (True, True))

        with tempfile.TemporaryDirectory() as tmp:
            sys_net = Path(tmp) / 'net'
            run_dir = Path(tmp) / 'run'
            (sys_net / 'eth0').mkdir(parents=True)
            (sys_net / 'eth0/carrier').write_text('1\n')
            calls = []

            def fake_unsup(cmd, timeout=30):
                calls.append(cmd)
                return _res(1, '', 'netlink error: Operation not supported\n')

            res = port_diag.cable_test('eth0', use_tdr=True, detach=False, sys_net=sys_net, run_dir=run_dir, run_fn=fake_unsup)
            self.assertEqual([c[1] for c in calls], ['--cable-test-tdr', '--cable-test'])
            self.assertTrue(res['ok'])
            self.assertEqual(res['status'], 'unsupported')
            self.assertTrue(res['carrier_recovered'])
            self.assertIn('does not support cable testing', res['error'])

            with patch.object(port_diag, 'RUN_DIR', run_dir):
                rc = port_diag.main(['cable-test-status', '--iface', 'eth0'])
            self.assertEqual(rc, 0)

    def test_soak_computes_crc_and_symbol_deltas_and_verdict(self):
        with tempfile.TemporaryDirectory() as tmp:
            sys_net = Path(tmp) / 'net'
            (sys_net / 'eth0').mkdir(parents=True)
            calls = {'stats': 0}

            def fake_run(cmd, timeout=15):
                if cmd[:2] == ['ethtool', '-S']:
                    calls['stats'] += 1
                    crc = 0 if calls['stats'] == 1 else 2
                    return _res(0, f'NIC statistics:\n     rx_crc_errors: {crc}\n     rx_symbol_errors: 0\n')
                if cmd[:1] == ['ethtool']:
                    return _res(0, 'Speed: 1000Mb/s\nLink detected: yes\n')
                if cmd[:1] == ['iperf3']:
                    return _res(0, json.dumps({
                        'end': {
                            'sum_sent': {'bits_per_second': 940e6},
                            'sum_received': {'bits_per_second': 935e6},
                        }
                    }))
                return _res(1)

            out = port_diag.soak_test('eth0', '192.0.2.17', duration=5, sys_net=sys_net, run_fn=fake_run)
            self.assertTrue(out['ok'])
            self.assertEqual(out['tx_mbps'], 940.0)
            self.assertEqual(out['rx_mbps'], 935.0)
            self.assertEqual(out['delta_crc_errors'], 2)
            self.assertEqual(out['verdict'], 'fail')


class WiretapTests(unittest.TestCase):
    def test_management_link_safety_guards_and_up_down_lifecycle(self):
        with tempfile.TemporaryDirectory() as tmp:
            sys_net = Path(tmp) / 'net'
            state_file = Path(tmp) / 'run/wiretap-state.json'
            for name in ('eth0', 'eth1', 'eth2', 'wlan0'):
                (sys_net / name).mkdir(parents=True)
                (sys_net / name / 'flags').write_text('0x1003\n')
            (sys_net / 'wlan0/wireless').mkdir()

            def fake_run(cmd, timeout=10):
                if cmd[:5] == ['ip', '-j', 'addr', 'show', 'dev']:
                    dev = cmd[5]
                    if dev == 'eth0':
                        return _res(0, json.dumps([{'addr_info': [{'local': '192.0.2.50'}]}]))
                    return _res(0, '[]')
                if cmd[:4] == ['ip', '-j', '-4', 'route']:
                    return _res(0, json.dumps([{'dev': 'eth1', 'dst': 'default'}]))
                if cmd[:4] == ['ip', '-j', '-6', 'route']:
                    return _res(0, '[]')
                if cmd[:2] == ['ethtool', '-k']:
                    return _res(0, 'generic-receive-offload: on\nlarge-receive-offload: off [fixed]\n')
                return _res(0)

            # Reject SSH owner, default route owner, identical ifaces, wireless
            r_ssh = wiretap.wiretap_up('eth0', 'eth2', sys_net=sys_net, state_file=state_file, run_fn=fake_run, ssh_ip='192.0.2.50')
            self.assertFalse(r_ssh['ok'])
            self.assertIn('SSH link', r_ssh['error'])

            # Also verify sudo env_reset fallback via `ss` with IPv6 link-local %zone
            def fake_ss_run(cmd, timeout=10):
                if cmd and cmd[0] == 'ss':
                    return _res(0, '0 0 [fe80::200:5eff:fe00:5301]%eth0:22 [fe80::1]:55094\n')
                return fake_run(cmd, timeout=timeout)

            with patch.dict(os.environ, {'SSH_CONNECTION': ''}):
                r_sudo_ssh = wiretap.wiretap_up('eth0', 'eth2', sys_net=sys_net, state_file=state_file, run_fn=fake_ss_run)
                self.assertFalse(r_sudo_ssh['ok'])
                self.assertIn('SSH link', r_sudo_ssh['error'])

            r_def = wiretap.wiretap_up('eth2', 'eth1', sys_net=sys_net, state_file=state_file, run_fn=fake_run, ssh_ip='192.0.2.50')
            self.assertFalse(r_def['ok'])
            self.assertIn('default route', r_def['error'])

            r_wlan = wiretap.wiretap_up('wlan0', 'eth2', sys_net=sys_net, state_file=state_file, run_fn=fake_run, ssh_ip='192.0.2.50')
            self.assertFalse(r_wlan['ok'])
            self.assertIn('wireless', r_wlan['error'])

            # Valid pair eth2 + eth3
            (sys_net / 'eth3').mkdir()
            (sys_net / 'eth3/flags').write_text('0x1003\n')
            cmds = []

            def run_record(cmd, timeout=10):
                cmds.append(cmd)
                if cmd[:3] == ['ip', 'link', 'add'] and 'wc-tap0' in cmd:
                    (sys_net / 'wc-tap0/bridge').mkdir(parents=True)
                    (sys_net / 'wc-tap0/bridge/group_fwd_mask').write_text('0xfff8\n')
                    (sys_net / 'wc-tap0/bridge/stp_state').write_text('0\n')
                if cmd[:3] == ['ip', 'link', 'del'] and 'wc-tap0' in cmd:
                    shutil.rmtree(sys_net / 'wc-tap0', ignore_errors=True)
                return fake_run(cmd, timeout=timeout)

            with patch.object(wiretap, '_read_ipv6_disabled', return_value=0), \
                 patch.object(wiretap, '_write_ipv6_disabled'):
                up_res = wiretap.wiretap_up('eth2', 'eth3', sys_net=sys_net, state_file=state_file,
                                            run_fn=run_record, ssh_ip='192.0.2.50')
            self.assertTrue(up_res['ok'])
            self.assertTrue(up_res['active'])
            self.assertEqual(up_res['group_fwd_mask'], '0xfff8')
            self.assertTrue(state_file.is_file())
            self.assertIn(['ip', 'link', 'set', 'dev', 'eth2', 'promisc', 'on', 'up'], cmds)
            self.assertIn(['ethtool', '-K', 'eth2', 'gro', 'off'], cmds)

            st = wiretap.wiretap_status(sys_net=sys_net, state_file=state_file)
            self.assertTrue(st['active'])

            with patch.object(wiretap, '_write_ipv6_disabled'):
                down_res = wiretap.wiretap_down(sys_net=sys_net, state_file=state_file, run_fn=run_record)
            self.assertTrue(down_res['ok'])
            self.assertFalse(down_res['active'])
            self.assertFalse(state_file.exists())
            self.assertIn(['ip', 'link', 'set', 'dev', 'eth2', 'promisc', 'off'], cmds)


class CaptureSpoolTests(unittest.TestCase):
    def test_ram_to_disk_spill_byte_exact_resume_and_live_mux_wcsp_frames(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            run_root = t / 'run_spool'
            data_root = t / 'data_spool'
            eth_pkts = [(1700000000, i, (b'\xaa' * 120) + struct.pack('<I', i)) for i in range(1, 30)]
            wifi_pkts = [(1700000001, i, (b'\xbb' * 140) + struct.pack('<I', i)) for i in range(1, 20)]
            src0 = t / 'eth.pcap'
            src1 = t / 'mon.pcap'
            src0.write_bytes(_make_pcap(1, eth_pkts))
            src1.write_bytes(_make_pcap(127, wifi_pkts))

            mux_buf = io.BytesIO()
            st = spooler.start_spool(
                'sess-01',
                ['eth0', 'mon0'],
                live_mux=True,
                run_root=run_root,
                data_root=data_root,
                ram_cap=4096,       # Force RAM -> /data spill
                data_floor=0,       # Unit test temp dir may have varying host free space
                source_pcaps={0: src0, 1: src1},
                mux_out=mux_buf,
            )
            self.assertTrue(st['ok'])
            self.assertTrue(st['complete'])
            self.assertGreater(st['disk_bytes'], 0)
            self.assertEqual(st['interfaces'][0]['linktype'], 1)
            self.assertEqual(st['interfaces'][1]['linktype'], 127)

            # Verify byte-identical fetch from offset 0 AND mid-stream offset resume (including gzip)!
            full0 = io.BytesIO()
            spooler.fetch_spool('sess-01', 0, offset=0, run_root=run_root, data_root=data_root, out_stream=full0)
            self.assertEqual(full0.getvalue(), src0.read_bytes())

            split = 333
            part_a = io.BytesIO()
            part_b = io.BytesIO()
            spooler.fetch_spool('sess-01', 0, offset=0, run_root=run_root, data_root=data_root, out_stream=part_a)
            # Simulate reconnect at `split`
            spooler.fetch_spool('sess-01', 0, offset=split, compress='gzip', run_root=run_root, data_root=data_root, out_stream=part_b)
            self.assertEqual(part_a.getvalue()[:split] + gzip.decompress(part_b.getvalue()), src0.read_bytes())

            # Verify WCSP binary frames
            frames = list(spooler.decode_wcsp_frames(mux_buf.getvalue()))
            hdr_frames = {idx: payload for mtype, idx, payload in frames if mtype == spooler.MSG_PCAP_HDR}
            self.assertEqual(len(hdr_frames[0]), 24)
            self.assertEqual(len(hdr_frames[1]), 24)
            self.assertEqual(spooler.parse_pcap_header(hdr_frames[0])[2], 1)
            self.assertEqual(spooler.parse_pcap_header(hdr_frames[1])[2], 127)
            pkt_frames_0 = [payload for mtype, idx, payload in frames if mtype == spooler.MSG_FULL_PKT and idx == 0]
            self.assertEqual(len(pkt_frames_0), len(eth_pkts))
            stats_frames = [json.loads(payload.decode()) for mtype, _, payload in frames if mtype == spooler.MSG_STATS]
            self.assertTrue(any(s['complete'] is True for s in stats_frames))

            # Cleanup removes both RAM and disk dirs
            cleaned = spooler.cleanup_spool('sess-01', run_root=run_root, data_root=data_root)
            self.assertTrue(cleaned['ok'])
            self.assertFalse((run_root / 'sess-01').exists())
            self.assertFalse((data_root / 'sess-01').exists())

    def test_data_free_space_floor_enforced_with_explicit_gaps(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            run_root = t / 'run_spool'
            data_root = t / 'data_spool'
            pkts = [(1700000100, i, b'\xcc' * 200) for i in range(1, 40)]
            src0 = t / 'eth.pcap'
            src0.write_bytes(_make_pcap(1, pkts))

            # Set data_floor higher than host disk free space so spill is refused!
            huge_floor = shutil.disk_usage(t).free + 100 * 1024 * 1024
            st = spooler.start_spool(
                'sess-floor',
                ['eth0'],
                run_root=run_root,
                data_root=data_root,
                ram_cap=4096,
                data_floor=huge_floor,
                source_pcaps={0: src0},
            )
            self.assertTrue(st['gap_detected'])
            self.assertGreater(len(st['gaps']), 0)
            self.assertEqual(st['disk_bytes'], 0)

    def test_sampled_mode_triggers_when_live_backlog_exceeds_threshold(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            pkts = [(1700000200, i, b'\xdd' * 300) for i in range(1, 25)]
            src0 = t / 'eth.pcap'
            src0.write_bytes(_make_pcap(1, pkts))

            class SlowLink(io.BytesIO):   # a link that keeps up would never leave a backlog
                def write(self, data):
                    spooler.time.sleep(0.005)
                    return super().write(data)

            mux_buf = SlowLink()
            st = spooler.start_spool(
                'sess-sampled',
                ['eth0'],
                live_mux=True,
                run_root=t / 'run',
                data_root=t / 'data',
                ram_cap=1024 * 1024,
                data_floor=0,
                source_pcaps={0: src0},
                mux_out=mux_buf,
                live_high=100,  # Trigger sampled mode immediately after first frame
                live_low=10,
            )
            frames = list(spooler.decode_wcsp_frames(mux_buf.getvalue()))
            sampled = [payload for mtype, idx, payload in frames if mtype == spooler.MSG_SAMPLED_PKT]
            self.assertGreater(len(sampled), 0)
            # Sampled record truncates incl_len to SAMPLED_HEADER_BYTES while preserving orig_len=300
            _, _, incl_len, orig_len = struct.unpack_from('<IIII', sampled[0], 0)
            self.assertEqual(incl_len, spooler.SAMPLED_HEADER_BYTES)
            self.assertEqual(orig_len, 300)
            # Spool on disk/RAM still retained 100% full packets!
            self.assertEqual(st['interfaces'][0]['packets_written'], len(pkts))

    def test_sanitize_bpf_strips_ipv6_zone_suffixes(self):
        self.assertEqual(
            spooler._sanitize_bpf('not host fe80::200:5eff:fe00:5301%eth0 and not port 22'),
            'not host fe80::200:5eff:fe00:5301 and not port 22',
        )
        self.assertEqual(spooler._sanitize_bpf('host 192.0.2.17 and port 80'), 'host 192.0.2.17 and port 80')

    def test_stop_subcommand_and_tail_drain_and_capture_failure(self):
        import time
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            run_root = t / 'run'
            data_root = t / 'data'

            # 1. Nonexistent session returns ok=False
            missing = spooler.stop_spool('no-such-session', run_root=run_root, data_root=data_root)
            self.assertFalse(missing['ok'])

            # 2. Fake tcpdump subprocess: writes pcap header + 2 packets, then on SIGTERM
            #    flushes 3 tail packets + tcpdump stats on stderr before exiting.
            fake_bin = t / 'fake_tcpdump.py'
            fake_bin.write_text(
                'import signal, struct, sys, time\n'
                'stop = False\n'
                'def on_term(_s, _f):\n'
                '    global stop\n'
                '    stop = True\n'
                'signal.signal(signal.SIGTERM, on_term)\n'
                'out = sys.stdout.buffer\n'
                'out.write(struct.pack("<IHHIIII", 0xA1B2C3D4, 2, 4, 0, 0, 65535, 1))\n'
                'pkt = b"\\xaa" * 64\n'
                'for i in range(2):\n'
                '    out.write(struct.pack("<IIII", 1700000300, i, len(pkt), len(pkt)) + pkt)\n'
                'out.flush()\n'
                'while not stop:\n'
                '    time.sleep(0.02)\n'
                'for i in range(2, 5):\n'
                '    out.write(struct.pack("<IIII", 1700000300, i, len(pkt), len(pkt)) + pkt)\n'
                'out.flush()\n'
                'sys.stderr.write("5 packets received by filter\\n1 packets dropped by kernel\\n")\n'
                'sys.stderr.flush()\n'
            )

            # Launch child process to exercise real SIGTERM delivery via stop_spool
            runner = t / 'run_spool.py'
            runner.write_text(
                f'import importlib.machinery, importlib.util, subprocess, sys\n'
                f'from pathlib import Path\n'
                f'from unittest.mock import patch\n'
                f'loader = importlib.machinery.SourceFileLoader("sp", {str(RUNTIME / "wc-capture-spool")!r})\n'
                f'spec = importlib.util.spec_from_loader("sp", loader)\n'
                f'm = importlib.util.module_from_spec(spec)\n'
                f'loader.exec_module(m)\n'
                f'def sp(iface, snaplen, bpf, source_pcap=None):\n'
                f'    p = subprocess.Popen([sys.executable, {str(fake_bin)!r}], stdout=subprocess.PIPE, stderr=subprocess.PIPE)\n'
                f'    return p.stdout, p\n'
                f'with patch.object(m, "_spawn_capture_stream", side_effect=sp):\n'
                f'    m.start_spool("sess-child", ["eth0"], run_root=Path({str(run_root)!r}), data_root=Path({str(data_root)!r}), data_floor=0)\n'
            )
            child = subprocess.Popen([sys.executable, str(runner), 'start', '--session', 'sess-child'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                for _ in range(100):
                    st = spooler.status_spool('sess-child', run_root=run_root, data_root=data_root)
                    if st.get('ok') and st['interfaces'][0]['packets_written'] >= 2:
                        break
                    time.sleep(0.05)
                stopped = spooler.stop_spool('sess-child', run_root=run_root, data_root=data_root, timeout=5.0)
                self.assertTrue(stopped['ok'])
                self.assertTrue(stopped['complete'])
                self.assertIsNone(stopped['pid'])
                # All 5 packets (2 initial + 3 flushed on SIGTERM) must be preserved
                self.assertEqual(stopped['interfaces'][0]['packets_written'], 5)
                self.assertEqual(stopped['kernel_received'], 5)
                self.assertEqual(stopped['kernel_dropped'], 1)
                # Idempotent second stop
                stopped2 = spooler.stop_spool('sess-child', run_root=run_root, data_root=data_root)
                self.assertTrue(stopped2['ok'])
                self.assertTrue(stopped2['complete'])
            finally:
                if child.poll() is None:
                    child.terminate()
                child.wait(timeout=5)

            # 3. Immediate tcpdump error (no pcap header written, rc=1) reports ok=False
            fail_bin = t / 'fail_tcpdump.py'
            fail_bin.write_text('import sys\nsys.stderr.write("tcpdump: bad0: No such device\\n")\nsys.exit(1)\n')

            def fake_fail(iface, snaplen, bpf, source_pcap=None):
                p = subprocess.Popen([sys.executable, str(fail_bin)], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                return p.stdout, p

            with patch.object(spooler, '_spawn_capture_stream', side_effect=fake_fail):
                bad = spooler.start_spool('sess-fail', ['bad0'], run_root=run_root, data_root=data_root, data_floor=0)
            self.assertFalse(bad['ok'])
            self.assertIn('No such device', bad['error'])

    def _live_child(self, t, session, *, args='', fail_second=False, burst=0):
        """The shipped `start --live-mux` in its own process, with a fake endless tcpdump."""
        fake = t / 'endless_tcpdump.py'
        fake.write_text(
            'import signal, struct, sys, time\n'
            'signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))\n'
            'if "bad0" in sys.argv:\n'
            '    sys.stderr.write("tcpdump: bad0: No such device\\n"); sys.exit(1)\n'
            'out = sys.stdout.buffer\n'
            'out.write(struct.pack("<IHHIIII", 0xA1B2C3D4, 2, 4, 0, 0, 65535, 1))\n'
            'pkt = b"\\xaa" * 1400\n'
            'n = 0\n'
            'while True:\n'
            '    out.write(struct.pack("<IIII", 1700000300 + n // 1000000, n % 1000000, 1400, 1400) + pkt); n += 1\n'
            f'    if n > {burst}:\n'
            '        out.flush(); time.sleep(0.002)\n')
        runner = t / f'run_{session}.py'
        runner.write_text(
            'import importlib.machinery, importlib.util, subprocess, sys\n'
            'from pathlib import Path\n'
            f'loader = importlib.machinery.SourceFileLoader("sp", {str(RUNTIME / "wc-capture-spool")!r})\n'
            'm = importlib.util.module_from_spec(importlib.util.spec_from_loader("sp", loader))\n'
            'loader.exec_module(m)\n'
            'def sp(iface, *_a, **_k):\n'
            f'    p = subprocess.Popen([sys.executable, {str(fake)!r}, iface], stdout=subprocess.PIPE, stderr=subprocess.PIPE)\n'
            '    return p.stdout, p\n'
            'm._spawn_capture_stream = sp\n'
            'start = m.start_spool\n'
            f'm.start_spool = lambda *a, **k: start(*a, run_root=Path({str(t / "run")!r}), data_root=Path({str(t / "data")!r}), data_floor=0, **k{args})\n'
            'sys.exit(m.main())\n')
        ifaces = ['--iface', 'eth0'] + (['--iface', 'bad0'] if fail_second else [])
        child = subprocess.Popen([sys.executable, str(runner), 'start', '--session', session, '--live-mux', *ifaces],
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE)

        def clean():
            if child.poll() is None:
                child.kill()
            child.wait(timeout=5)
            for pipe in (child.stdout, child.stderr):
                pipe.close()
        self.addCleanup(clean)
        return child

    def _packets(self, t, session, at_least):
        import time
        for _ in range(200):
            st = spooler.status_spool(session, run_root=t / 'run', data_root=t / 'data')
            if st.get('interfaces') and st['interfaces'][0]['packets_written'] >= at_least:
                return st['interfaces'][0]['packets_written']
            time.sleep(0.05)
        self.fail(f'{session} never reached {at_least} packets')

    def _stop(self, t, session):
        import time
        began = time.monotonic()
        st = spooler.stop_spool(session, run_root=t / 'run', data_root=t / 'data', timeout=5.0)
        return st, time.monotonic() - began

    def test_a_broken_live_connection_leaves_a_recording_that_stops_and_adds_up(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            child = self._live_child(t, 'sess-broken')
            child.stdout.read(4096)
            child.stdout.close()                      # the phone's connection drops
            seen = self._packets(t, 'sess-broken', 20)
            self._packets(t, 'sess-broken', seen + 200)   # and the recording goes on
            st, took = self._stop(t, 'sess-broken')
            self.assertTrue(st['ok'])
            self.assertTrue(st['complete'])
            self.assertIsNone(st['pid'])
            self.assertLess(took, 3)
            self.assertEqual(child.wait(timeout=5), 0)
            self.assertEqual(child.stderr.read(), b'')
            stored = io.BytesIO()
            spooler.fetch_spool('sess-broken', 0, run_root=t / 'run', data_root=t / 'data', out_stream=stored)
            self.assertEqual(len(stored.getvalue()), st['spool_bytes'])
            self.assertEqual(st['spool_bytes'], 24 + 1416 * st['interfaces'][0]['packets_written'])

    def test_a_phone_that_stops_reading_does_not_hold_up_stop(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            child = self._live_child(t, 'sess-stalled', args=', live_drain_s=0.5', burst=400)
            self._packets(t, 'sess-stalled', 400)     # far more than the pipe holds, and nobody reads
            st, took = self._stop(t, 'sess-stalled')
            self.assertTrue(st['complete'])
            self.assertLess(took, 3)
            self.assertEqual(child.wait(timeout=5), 0)

    def test_live_memory_is_bounded_and_a_skipped_packet_is_never_silent(self):
        import threading

        class Stream(io.BytesIO):
            """Takes the first write, then nothing until `release`; fails if `breaks`."""
            def __init__(self, breaks):
                super().__init__()
                self.breaks, self.release, self.writes = breaks, threading.Event(), 0

            def write(self, data):
                self.writes += 1
                if self.writes > 1:
                    self.release.wait(5)
                    if self.breaks:
                        raise BrokenPipeError()
                return super().write(data)

        for breaks in (False, True):
            with self.subTest(breaks=breaks), tempfile.TemporaryDirectory() as tmp:
                t = Path(tmp)
                pkts = [(1700000400, i, bytes([i % 251]) * 1000) for i in range(400)]
                src = t / 'eth.pcap'
                src.write_bytes(_make_pcap(1, pkts))
                out, queues, held = Stream(breaks), [], []

                class Watched(spooler.queue.Queue):
                    def __init__(self):
                        super().__init__()
                        queues.append(self)

                    def put(self, frame, *a, **k):
                        super().put(frame, *a, **k)
                        held.append(sum(map(len, list(self.queue))))

                record = spooler.SessionSpool.write_bytes

                def write_bytes(self, idx, data, **k):
                    kept = record(self, idx, data, **k)
                    if self.packets_written[idx] == 300:   # let the phone read again
                        out.release.set()
                        spooler.time.sleep(0.3)
                    return kept

                with patch.object(spooler.queue, 'Queue', Watched), \
                        patch.object(spooler.SessionSpool, 'write_bytes', write_bytes):
                    st = spooler.start_spool('sess-bound', ['eth0'], live_mux=True, run_root=t / 'run',
                                             data_root=t / 'data', data_floor=0, source_pcaps={0: src},
                                             mux_out=out, live_high=10 ** 9, live_max=20_000)
                self.assertTrue(st['ok'] and st['complete'])
                self.assertEqual(st['live_broken'], breaks)
                self.assertEqual(st['interfaces'][0]['packets_written'], 400)
                self.assertLessEqual(max(held), 20_000)
                self.assertTrue(queues[0].empty())
                if breaks:
                    continue
                live = [(kind, struct.unpack_from('<II', body)[1])
                        for kind, _, body in spooler.decode_wcsp_frames(out.getvalue())
                        if kind in (spooler.MSG_FULL_PKT, spooler.MSG_SAMPLED_PKT)]
                self.assertLess(len(live), 400)
                for (_, before), (kind, after) in zip(live, live[1:]):
                    if after != before + 1:
                        self.assertEqual(kind, spooler.MSG_SAMPLED_PKT, f'hole before packet {after}')

    def test_stop_ends_the_capture_when_another_interface_failed(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            child = self._live_child(t, 'sess-half', fail_second=True)
            child.stdout.close()
            self._packets(t, 'sess-half', 20)
            for _ in range(100):
                if not spooler.status_spool('sess-half', run_root=t / 'run', data_root=t / 'data')['ok']:
                    break
                spooler.time.sleep(0.05)
            st, _ = self._stop(t, 'sess-half')
            self.assertFalse(st['ok'])
            self.assertTrue(st['complete'])
            self.assertEqual(child.wait(timeout=5), 2)

    def test_stop_closes_the_record_of_a_capture_that_died_and_signals_nobody_else(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            child = self._live_child(t, 'sess-dead')
            child.stdout.close()
            self._packets(t, 'sess-dead', 20)
            child.kill()
            child.wait(timeout=5)
            other = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])
            try:
                status = t / 'run/sess-dead/status.json'
                if Path('/proc/self/cmdline').exists():   # its old pid now belongs to someone else
                    doc = json.loads(status.read_text())
                    doc['pid'] = other.pid
                    status.write_text(json.dumps(doc))
                st, took = self._stop(t, 'sess-dead')
                self.assertLess(took, 1)
                self.assertTrue(st['complete'])
                self.assertIsNone(st['pid'])
                self.assertEqual(st['spool_bytes'], (t / 'data/sess-dead/iface_0.pcap').stat().st_size)   # out of memory, on the card
                self.assertIn('ended without being stopped', st['errors'][-1])
                self.assertIsNone(other.poll())
            finally:
                other.kill()
                other.wait()

    # A finished recording was left in /run: gone after a restart, and a few of them filled it for the whole sensor.

    def _record(self, t, session, packets=200, **options):
        src = t / 'air.pcap'
        src.write_bytes(_make_pcap(127, [(1700000500, i, bytes([i % 251]) * 1000) for i in range(packets)]))
        return src.read_bytes(), spooler.start_spool(session, ['mon0'], run_root=t / 'run', data_root=t / 'data',
                                                     source_pcaps={0: src}, **{'data_floor': 0, **options})

    def _fetch(self, t, session, **options):
        out = io.BytesIO()
        spooler.fetch_spool(session, 0, run_root=t / 'run', data_root=t / 'data', out_stream=out, **options)
        return out.getvalue()

    def test_a_finished_recording_is_on_the_card_and_out_of_memory(self):
        with tempfile.TemporaryDirectory() as tmp:
            t, order = Path(tmp), []
            save, fsync = spooler.SessionSpool.save_status, os.fsync

            def saved(spool, **options):
                order.append('complete' if spool.complete else 'running')
                save(spool, **options)
            with patch.object(spooler.SessionSpool, 'save_status', saved), \
                    patch.object(spooler.os, 'fsync', lambda fd: (order.append('synced'), fsync(fd))):
                sent, st = self._record(t, 'small')
            self.assertEqual((st['ram_bytes'], st['disk_bytes'], st['errors']), (0, len(sent), []))
            done = order.index('complete')
            self.assertIn('synced', order[:done])       # the recording, and then the word that it is finished
            self.assertIn('synced', order[done:])
            self.assertEqual(list((t / 'run').rglob('*.pcap')), [])
            shutil.rmtree(t / 'run')                    # the sensor restarts
            self.assertEqual(self._fetch(t, 'small'), sent)
            self.assertTrue(spooler.status_spool('small', run_root=t / 'run', data_root=t / 'data')['complete'])

    def test_waiting_for_the_card_does_not_hold_up_the_recording(self):
        with tempfile.TemporaryDirectory() as tmp:
            t, waits, write = Path(tmp), [], spooler.SessionSpool.write_bytes

            def timed(spool, *a, **k):
                began = spooler.time.monotonic()
                try:
                    return write(spool, *a, **k)
                finally:
                    waits.append(spooler.time.monotonic() - began)
                    spooler.time.sleep(0.005)           # let the card be asked while packets still come
            with patch.object(spooler.SessionSpool, 'write_bytes', timed), \
                    patch.object(spooler.os, 'fsync', lambda _fd: spooler.time.sleep(0.6)):
                sent, st = self._record(t, 'slow-card', packets=400, ram_cap=65536)
            self.assertEqual(st['disk_bytes'], len(sent))
            self.assertLess(max(waits), 0.4)

    def test_memory_is_shared_and_a_full_run_does_not_end_the_recording(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            with patch.object(spooler.shutil, 'disk_usage', lambda _p: shutil._ntuple_diskusage(10 ** 9, 0, 10 * 2 ** 20)):
                self.assertEqual(spooler.SessionSpool('s', ['mon0'], run_root=t / 'run', data_root=t / 'data').ram_cap, 5 * 2 ** 20)
            real = open

            def full(path, mode='r', *a, **k):
                if str(path).startswith(str(t / 'run')) and str(path).endswith('.pcap') and 'a' in mode and full.left > 0:
                    full.left -= 1
                    raise OSError(28, 'No space left on device')
                return real(path, mode, *a, **k)
            full.left = 3
            with patch.object(spooler, 'open', full, create=True):
                sent, st = self._record(t, 'full')
            self.assertTrue(st['complete'] and st['gap_detected'])
            self.assertIn('no memory left', st['errors'][0])
            self.assertEqual(st['interfaces'][0]['packets_written'] + st['gaps'][0]['dropped_packets'] + len(st['gaps']) - 1, 201)

    def test_without_room_on_the_card_it_stays_in_memory_says_so_and_moves_later(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            status = lambda name: spooler.status_spool(name, run_root=t / 'run', data_root=t / 'data')
            full = shutil.disk_usage(tmp).free + 2 ** 30
            sent, st = self._record(t, 'kept', data_floor=full)
            self.assertEqual((st['disk_bytes'], st['ram_bytes']), (0, len(sent)))
            self.assertIn("only in the sensor's memory", st['errors'][-1])
            self.assertEqual(self._fetch(t, 'kept'), sent)
            _, refused = self._record(t, 'more', data_floor=full)       # or each one would keep its part of /run
            self.assertFalse(refused['ok'])
            self.assertIn('earlier recording', refused['error'])
            self.assertEqual(status('more')['error'], 'Session not found')
            self._record(t, 'next')                     # somebody made room
            self.assertFalse((t / 'run/kept').exists())
            self.assertEqual(self._fetch(t, 'kept'), sent)
            st = status('kept')                         # the app asks this first
            self.assertEqual((st['complete'], st['ram_bytes'], st['disk_bytes'], st['errors']), (True, 0, len(sent), []))
            self.assertEqual(st['interfaces'][0]['total_bytes'], len(sent))

    def test_a_move_that_fails_with_room_on_the_card_is_not_called_a_full_card(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            self._record(t, 'kept', data_floor=shutil.disk_usage(tmp).free + 2 ** 30)

            def no_memory(*_):
                raise OSError(28, 'No space left on device')         # /run is full: not even the move's note fits
            with patch.object(spooler, '_move_to_card', no_memory):
                _, refused = self._record(t, 'more')
            self.assertFalse(refused['ok'])
            self.assertIn('earlier recording', refused['error'])
            self.assertNotIn('card is full', refused['error'])
            self.assertTrue((t / 'run/kept/iface_0.pcap').stat().st_size, 'the recording was lost')

    def test_packets_left_in_memory_under_a_status_that_says_none_go_to_the_card_too(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            sent, st = self._record(t, 'late')
            self.assertEqual((st['complete'], st['ram_bytes']), (True, 0))
            late = sent[-1016:]                         # a reader that was still writing when the recording was closed
            (t / 'run/late/iface_0.pcap').write_bytes(late)
            _, following = self._record(t, 'next')      # there is room on the card
            self.assertTrue(following['ok'], following.get('error'))
            self.assertFalse((t / 'run/late').exists())
            self.assertEqual(self._fetch(t, 'late'), sent + late)
            st = spooler.status_spool('late', run_root=t / 'run', data_root=t / 'data')
            self.assertEqual((st['ram_bytes'], st['disk_bytes']), (0, len(sent + late)))

    def test_a_capture_that_died_while_it_moved_packets_has_none_of_them_twice(self):
        for room in (True, False):
            with self.subTest(room=room), tempfile.TemporaryDirectory() as tmp:
                t = Path(tmp)
                ram, disk = t / 'run/dead', t / 'data/dead'
                for folder in (ram, disk):
                    folder.mkdir(parents=True)
                (disk / 'iface_0.pcap').write_bytes(b'first' + b'sec')      # half of the move had arrived
                (ram / 'iface_0.pcap').write_bytes(b'second')
                (ram / 'move.lock').write_text(json.dumps({'iface_0.pcap': 5}))
                (ram / 'status.json').write_text(json.dumps({'interfaces': [{'iface_index': 0}], 'complete': False, 'pid': 2 ** 22 + 1}))
                self._record(t, 'next', data_floor=0 if room else shutil.disk_usage(tmp).free + 2 ** 30)
                self.assertEqual(self._fetch(t, 'dead'), b'firstsecond')
                st = spooler.status_spool('dead', run_root=t / 'run', data_root=t / 'data')
                self.assertEqual((st['complete'], st['spool_bytes'], st['ram_bytes']), (True, 11, 0 if room else 6))

    def test_fetching_a_running_capture_gets_every_byte_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            spool = spooler.SessionSpool('live', ['mon0'], run_root=t / 'run', data_root=t / 'data', data_floor=0)
            spool.write_bytes(0, b'a' * 100000)

            class Phone(io.BytesIO):
                def write(self, data):                  # packets move to the card while the phone reads
                    if not self.tell():
                        with spool.lock:
                            spool._spill_locked()
                        spool.write_bytes(0, b'b' * 300000)
                    return super().write(data)
            phone = Phone()
            spooler.fetch_spool('live', 0, run_root=t / 'run', data_root=t / 'data', out_stream=phone)
            self.assertEqual(phone.getvalue(), b'a' * 100000)
            self.assertEqual(self._fetch(t, 'live', offset=100000), b'b' * 300000)

    def test_no_recording_is_ever_deleted(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            self._record(t, 'live', live_mux=True, mux_out=io.BytesIO())
            self._record(t, 'on-sensor')
            self._record(t, 'short', data_floor=shutil.disk_usage(tmp).free // 2)
            self.assertEqual(sorted(p.name for p in (t / 'data').iterdir()), ['live', 'on-sensor', 'short'])

    def test_install_runtime_wires_all_three_helpers(self):
        installer = (ROOT / 'packaging/unified/install-runtime.py').read_text()
        for helper in ('wc-port-diag', 'wc-wiretap', 'wc-capture-spool'):
            self.assertIn(helper, installer)
            self.assertTrue(os.access(RUNTIME / helper, os.X_OK), f'{helper} is not executable')

    def test_cli_entrypoints_emit_single_valid_json(self):
        for cmd, expected_rc in (
            ([str(RUNTIME / 'wc-port-diag'), 'cable-test-status', '--iface', 'nonexistent0'], 2),
            ([str(RUNTIME / 'wc-wiretap'), 'status'], 0),
            ([str(RUNTIME / 'wc-capture-spool'), 'status', '--session', 'no-such-session'], 2),
        ):
            proc = subprocess.run([sys.executable, *cmd], capture_output=True, text=True, timeout=10)
            self.assertEqual(proc.returncode, expected_rc, proc.stderr)
            doc = json.loads(proc.stdout.strip())
            self.assertIsInstance(doc, dict)


if __name__ == '__main__':
    unittest.main()
