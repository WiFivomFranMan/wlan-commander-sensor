export type SnrGrade = 'pass' | 'warn' | 'fail' | 'unavailable' | 'unknown';

export interface WiredSnrPair {
  label: string;
  key: 'pair_a' | 'pair_b' | 'pair_c' | 'pair_d';
  db: number | null;
  pct: number;
  grade: SnrGrade;
}

export interface WiredPortSummaryView {
  visible: boolean;
  iface: string;
  driver: string;
  phyDriver: string;
  linkUp: boolean;
  speedLabel: string;
  speedMbps: number | null;
  duplex: string | null;
  downshiftDetected: boolean;
  downshiftReason: string | null;
  snrSupported: boolean;
  snrGrade: SnrGrade;
  minMarginDb: number | null;
  pairs: WiredSnrPair[];
  crcErrors: number | null;
  symbolErrors: number | null;
  frameErrors: number | null;
  lldpSummary: string | null;
  cableSummary: string | null;
}

type Data = Record<string, any>;

function isObj(v: unknown): v is Data {
  return !!v && typeof v === 'object' && !Array.isArray(v);
}

function safeText(v: unknown, maxLen = 64): string {
  if (typeof v !== 'string') return '';
  return v.replace(/[\u0000-\u001f\u007f]/g, ' ').trim().slice(0, maxLen);
}

function finiteNum(v: unknown): number | null {
  return typeof v === 'number' && Number.isFinite(v) ? v : null;
}

export function formatLinkSpeed(mbps: number | null | undefined): string {
  if (typeof mbps !== 'number' || !Number.isFinite(mbps) || mbps <= 0) return '—';
  if (mbps >= 1000) {
    const g = mbps / 1000;
    return (Number.isInteger(g) ? String(g) : g.toFixed(1)) + 'G';
  }
  return `${Math.round(mbps)}M`;
}

export function snrBarPercent(db: number | null): number {
  if (db === null || !Number.isFinite(db) || db <= 0) return 0;
  return Math.max(0, Math.min(100, Math.round((db / 15) * 100)));
}

export function snrPairGrade(db: number | null, speedMbps: number | null): SnrGrade {
  if (db === null || !Number.isFinite(db)) return 'unknown';
  if (speedMbps !== null && speedMbps < 10000) return 'fail';
  if (db >= 6.0) return 'pass';
  if (db >= 2.0) return 'warn';
  return 'fail';
}

function formatLldpSummary(rawNeighbors: unknown): string | null {
  if (!Array.isArray(rawNeighbors) || !rawNeighbors.length) return null;
  const n = rawNeighbors.find(isObj);
  if (!n) return null;
  const parts: string[] = [];
  const sw = safeText(n.switch_name, 32);
  const pid = safeText(n.port_id, 24);
  if (sw) parts.push(sw);
  if (pid) parts.push(pid);
  if (typeof n.vlan_id === 'number' && Number.isFinite(n.vlan_id) && n.vlan_id > 0) {
    parts.push(`VLAN ${n.vlan_id}`);
  }
  if (typeof n.poe_watts === 'number' && Number.isFinite(n.poe_watts) && n.poe_watts > 0) {
    parts.push(`${n.poe_watts.toFixed(1)} W`);
  }
  return parts.length ? parts.join(' · ') : null;
}

function formatCableSummary(rawCable: unknown): string | null {
  if (!isObj(rawCable)) return null;
  const status = safeText(rawCable.status, 24);
  if (status === 'unsupported') return 'Cable test unsupported';
  if (status === 'running') return 'Cable test running…';
  if (status === 'failed') return safeText(rawCable.error, 48) || 'Cable test failed';
  const pairs = isObj(rawCable.pairs) ? rawCable.pairs : null;
  if (!pairs) return null;
  const dist = isObj(rawCable.fault_distance_m) ? rawCable.fault_distance_m : {};
  const faults: string[] = [];
  let okCount = 0;
  for (const [label, key] of [['A', 'pair_a'], ['B', 'pair_b'], ['C', 'pair_c'], ['D', 'pair_d']] as const) {
    const state = safeText(pairs[key], 24);
    if (!state) continue;
    if (state === 'ok') {
      okCount++;
    } else {
      const dm = finiteNum(dist[key]);
      faults.push(`${label} ${state}${dm !== null ? ` (${dm}m)` : ''}`);
    }
  }
  if (faults.length) return `TDR: ${faults.join(', ')}`;
  if (okCount > 0) return `TDR: ${okCount}/4 pairs OK`;
  return null;
}

export function extractWiredPorts(raw: unknown): Data[] {
  if (!isObj(raw) || raw.ok === false) return [];
  if (Array.isArray(raw.ports)) {
    return raw.ports.filter(isObj).map(p => ({
      ...p,
      ...(raw.clause45_10g_snr && !p.clause45_10g_snr && p.iface === raw.iface ? {clause45_10g_snr: raw.clause45_10g_snr} : {}),
      ...(raw.stats && !p.stats && p.iface === raw.iface ? {stats: raw.stats} : {}),
      ...(raw.neighbors && !p.neighbors && p.iface === raw.iface ? {neighbors: raw.neighbors} : {}),
      ...(raw.cable_test && !p.cable_test && p.iface === raw.iface ? {cable_test: raw.cable_test} : {}),
    }));
  }
  if (typeof raw.iface === 'string' && raw.iface) return [raw];
  return [];
}

function portScore(p: Data): number {
  const link = isObj(p.link) ? p.link : null;
  const up = p.carrier === true || p.operstate === 'up' || link?.link_detected === true;
  const spd = finiteNum(link?.speed_mbps ?? p.speed_mbps) ?? 0;
  const hasSnr = isObj(p.clause45_10g_snr) && isObj(p.clause45_10g_snr.pairs_db) && Object.keys(p.clause45_10g_snr.pairs_db).length > 0;
  return (up ? 1_000_000 : 0) + (hasSnr ? 100_000 : 0) + spd;
}

const EMPTY_PAIRS: WiredSnrPair[] = [
  {label: 'A', key: 'pair_a', db: null, pct: 0, grade: 'unknown'},
  {label: 'B', key: 'pair_b', db: null, pct: 0, grade: 'unknown'},
  {label: 'C', key: 'pair_c', db: null, pct: 0, grade: 'unknown'},
  {label: 'D', key: 'pair_d', db: null, pct: 0, grade: 'unknown'},
];

export function summarizeWiredStatus(raw: unknown, preferredIface?: string): WiredPortSummaryView {
  const ports = extractWiredPorts(raw);
  if (!ports.length) {
    return {
      visible: false, iface: '', driver: '', phyDriver: '', linkUp: false,
      speedLabel: '—', speedMbps: null, duplex: null,
      downshiftDetected: false, downshiftReason: null,
      snrSupported: false, snrGrade: 'unavailable', minMarginDb: null,
      pairs: EMPTY_PAIRS, crcErrors: null, symbolErrors: null, frameErrors: null,
      lldpSummary: null, cableSummary: null,
    };
  }
  const selected = (preferredIface && ports.find(p => p.iface === preferredIface)) ||
    [...ports].sort((a, b) => portScore(b) - portScore(a))[0];

  const link = isObj(selected.link) ? selected.link : null;
  const linkUp = selected.carrier === true || link?.link_detected === true || selected.operstate === 'up';
  const speedMbps = linkUp ? finiteNum(link?.speed_mbps ?? selected.speed_mbps) : null;
  const duplexRaw = safeText(link?.duplex ?? selected.duplex, 16).toLowerCase();
  const duplex = linkUp && duplexRaw ? (duplexRaw === 'full' ? 'Full' : duplexRaw === 'half' ? 'Half' : duplexRaw) : null;
  const downshiftDetected = linkUp && link?.downshift_detected === true;
  const downshiftReason = downshiftDetected ? (safeText(link?.downshift_reason, 96) || 'Speed downshifted') : null;

  const snr = isObj(selected.clause45_10g_snr) ? selected.clause45_10g_snr : null;
  const pairsObj = snr && isObj(snr.pairs_db) ? snr.pairs_db : {};
  const pairs: WiredSnrPair[] = (
    [['A', 'pair_a'], ['B', 'pair_b'], ['C', 'pair_c'], ['D', 'pair_d']] as const
  ).map(([label, key]) => {
    const db = linkUp ? finiteNum(pairsObj[key]) : null;
    return {label, key, db, pct: snrBarPercent(db), grade: snrPairGrade(db, speedMbps)};
  });
  const anySnrPair = pairs.some(p => p.db !== null);
  const rawGrade = safeText(snr?.grade, 16) as SnrGrade;
  const snrGrade: SnrGrade = !linkUp
    ? 'unavailable'
    : (['pass', 'warn', 'fail', 'unavailable'].includes(rawGrade) ? rawGrade : (anySnrPair ? 'pass' : 'unavailable'));

  const stats = isObj(selected.stats) ? selected.stats : null;
  const crcErrors = finiteNum(stats?.rx_crc_errors ?? selected.rx_crc_errors);
  const symbolErrors = finiteNum(stats?.rx_symbol_errors ?? selected.rx_symbol_errors);
  const frameErrors = finiteNum(stats?.rx_frame_errors ?? selected.rx_frame_errors);

  return {
    visible: true,
    iface: safeText(selected.iface, 32),
    driver: safeText(selected.driver, 32),
    phyDriver: safeText(selected.phy_driver, 48),
    linkUp,
    speedLabel: linkUp ? formatLinkSpeed(speedMbps) : 'Down',
    speedMbps,
    duplex,
    downshiftDetected,
    downshiftReason,
    snrSupported: Boolean(snr?.supported || selected.supports_clause45_10g || anySnrPair),
    snrGrade,
    minMarginDb: linkUp ? finiteNum(snr?.min_margin_db) : null,
    pairs,
    crcErrors,
    symbolErrors,
    frameErrors,
    lldpSummary: formatLldpSummary(selected.neighbors),
    cableSummary: formatCableSummary(selected.cable_test),
  };
}
