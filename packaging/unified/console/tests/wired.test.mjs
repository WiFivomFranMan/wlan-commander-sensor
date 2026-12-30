import assert from 'node:assert/strict';
import test from 'node:test';
import {formatLinkSpeed, snrBarPercent, snrPairGrade, summarizeWiredStatus} from '../src/wired-status.ts';

test('hides gracefully when wired diagnostics are absent or empty', () => {
  assert.equal(summarizeWiredStatus(null).visible, false);
  assert.equal(summarizeWiredStatus({ok: false}).visible, false);
  assert.equal(summarizeWiredStatus({ok: true, ports: []}).visible, false);
});

test('summarizes link-down ports cleanly without fake SNR margins', () => {
  const s = summarizeWiredStatus({
    ok: true,
    ports: [{iface: 'eth0', driver: 'airoha_eth', phy_driver: 'RTL8261CE', carrier: false, operstate: 'down', speed_mbps: null}],
  });
  assert.equal(s.visible, true);
  assert.equal(s.linkUp, false);
  assert.equal(s.speedLabel, 'Down');
  assert.equal(s.snrGrade, 'unavailable');
  assert.ok(s.pairs.every(p => p.db === null));
});

test('formats 10G link, 4-pair SNR margins, CRC/symbol counters, and LLDP/TDR summaries', () => {
  const s = summarizeWiredStatus({
    ok: true,
    ports: [
      {iface: 'lan1', driver: 'mt7530', carrier: true, operstate: 'up', speed_mbps: 1000, duplex: 'full'},
      {
        iface: 'eth0',
        driver: 'airoha_eth',
        phy_driver: 'RTL8261CE',
        carrier: true,
        operstate: 'up',
        speed_mbps: 10000,
        duplex: 'full',
        clause45_10g_snr: {
          supported: true,
          pairs_db: {pair_a: 8.2, pair_b: 7.5, pair_c: 6.4, pair_d: 7.9},
          min_margin_db: 6.4,
          grade: 'pass',
        },
        stats: {rx_crc_errors: 0, rx_symbol_errors: 1, rx_frame_errors: 0},
        neighbors: [{protocol: 'lldp', switch_name: 'core-sw1', port_id: 'Te1/0/4', vlan_id: 100, poe_watts: 25.5}],
        cable_test: {status: 'completed', pairs: {pair_a: 'ok', pair_b: 'ok', pair_c: 'ok', pair_d: 'ok'}},
      },
    ],
  });
  assert.equal(s.visible, true);
  assert.equal(s.iface, 'eth0');
  assert.equal(s.speedLabel, '10G');
  assert.equal(s.snrGrade, 'pass');
  assert.equal(s.pairs[0].db, 8.2);
  assert.equal(s.crcErrors, 0);
  assert.equal(s.symbolErrors, 1);
  assert.equal(s.lldpSummary, 'core-sw1 · Te1/0/4 · VLAN 100 · 25.5 W');
  assert.equal(s.cableSummary, 'TDR: 4/4 pairs OK');
  assert.equal(formatLinkSpeed(2500), '2.5G');
  assert.equal(snrPairGrade(3.5, 10000), 'warn');
  assert.equal(snrPairGrade(8.0, 5000), 'fail');
  assert.equal(snrBarPercent(15), 100);
});
