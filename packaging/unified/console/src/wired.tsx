import React, {useEffect, useState} from 'react';
import {extractWiredPorts, summarizeWiredStatus, type WiredPortSummaryView} from './wired-status';

type Data = Record<string, any>;
type Call = (path: string, method?: string, body?: unknown) => Promise<any>;

declare global {
  interface Window {
    __WC_WIRED_STATUS?: unknown;
  }
}

export function useWiredStatus(api?: Call, health?: Data | null) {
  const [fetched, setFetched] = useState<unknown>(null);
  useEffect(() => {
    if (window.__WC_WIRED_STATUS !== undefined) {
      setFetched(window.__WC_WIRED_STATUS);
      return;
    }
    if (health?.wired !== undefined) {
      setFetched(health.wired);
      return;
    }
    if (!api) return;
    let alive = true;
    const load = async () => {
      try {
        const data = await api('/wired/status');
        if (alive) setFetched(data);
      } catch (error) {
        // Optional: a sensor without wired diagnostics has no such address, so stop asking.
        if ((error as {status?: number}).status === 404) clearInterval(timer);
      }
    };
    const timer = setInterval(() => void load(), 10000);
    void load();
    return () => {
      alive = false;
      clearInterval(timer);
    };
  }, [api, health?.wired]);

  return window.__WC_WIRED_STATUS ?? health?.wired ?? fetched;
}

function GradeBadge({summary}: {summary: WiredPortSummaryView}) {
  if (!summary.linkUp) return <span className="wired-pill wired-down">Down</span>;
  if (summary.downshiftDetected) return <span className="wired-pill wired-warn">Downshift</span>;
  if (summary.snrGrade === 'pass') return <span className="wired-pill wired-pass">10G PASS</span>;
  if (summary.snrGrade === 'warn') return <span className="wired-pill wired-warn">SNR WARN</span>;
  if (summary.snrGrade === 'fail') return <span className="wired-pill wired-fail">SNR FAIL</span>;
  return <span className="wired-pill wired-up">Up</span>;
}

export function WiredTouchTile({api, health, data}: {api?: Call; health?: Data | null; data?: unknown}) {
  const live = useWiredStatus(api, health);
  const summary = summarizeWiredStatus(data ?? live);
  if (!summary.visible) return null;

  const hasPairs = summary.linkUp && summary.pairs.some(p => p.db !== null);
  const errSummary = summary.crcErrors !== null || summary.symbolErrors !== null
    ? `CRC ${summary.crcErrors ?? 0} · Sym ${summary.symbolErrors ?? 0}`
    : null;
  const subParts = [errSummary, summary.lldpSummary || summary.cableSummary].filter(Boolean);

  return (
    <a className="wired-touch-tile" href="#/wired" aria-label={`Wired port ${summary.iface} ${summary.speedLabel}`}>
      <div className="wired-tile-head">
        <strong>{summary.iface} · {summary.linkUp ? `${summary.speedLabel}${summary.duplex ? ' ' + summary.duplex : ''}` : 'Link down'}</strong>
        <GradeBadge summary={summary}/>
      </div>
      {hasPairs && (
        <div className="wired-snr-strip" aria-label="10GBASE-T pair SNR margins">
          {summary.pairs.map(p => (
            <div className="wired-snr-mini" key={p.key}>
              <span className="wired-snr-lbl">{p.label}</span>
              <span className="wired-snr-track" aria-hidden="true">
                <span className={'wired-snr-fill wired-' + p.grade} style={{width: `${p.pct}%`}}/>
              </span>
              <span className="wired-snr-val">{p.db !== null ? `${p.db.toFixed(1)}` : '—'}</span>
            </div>
          ))}
        </div>
      )}
      {subParts.length > 0 ? (
        <small className="wired-tile-meta">{subParts.join(' · ')}</small>
      ) : !summary.linkUp ? (
        <small className="wired-tile-meta">{summary.cableSummary || 'No Ethernet carrier detected'}</small>
      ) : null}
    </a>
  );
}

export function WiredPortCard({api, health, data, optional}: {api?: Call; health?: Data | null; data?: unknown; optional?: boolean}) {
  const live = useWiredStatus(api, health);
  const raw = data ?? live;
  const ports = extractWiredPorts(raw);
  const [selectedIface, setSelectedIface] = useState('');
  const summary = summarizeWiredStatus(raw, selectedIface || undefined);

  if (!summary.visible) {
    if (optional) return null;
    return (
      <section className="card wired-card">
        <h2>Wired / 10G Port Health</h2>
        <p className="muted">No wired Ethernet telemetry available on this sensor.</p>
      </section>
    );
  }

  const hasPairs = summary.linkUp && summary.pairs.some(p => p.db !== null);
  return (
    <section className="card wired-card">
      <div className="card-top">
        <h2>Wired / 10G Port Health</h2>
        <GradeBadge summary={summary}/>
      </div>
      {ports.length > 1 && (
        <label className="field">
          <span>Wired interface</span>
          <select value={summary.iface} onChange={e => setSelectedIface(e.target.value)}>
            {ports.map(p => <option key={p.iface} value={p.iface}>{p.iface}</option>)}
          </select>
        </label>
      )}
      <div className="wired-kv-grid">
        <div className="wired-kv">
          <span className="eyebrow">Link</span>
          <strong>{summary.iface} · {summary.linkUp ? `${summary.speedLabel}${summary.duplex ? ' ' + summary.duplex : ''}` : 'Down'}</strong>
          <small>{[summary.driver, summary.phyDriver].filter(Boolean).join(' · ') || 'Ethernet PHY'}</small>
        </div>
        <div className="wired-kv">
          <span className="eyebrow">Errors</span>
          <strong>CRC {summary.crcErrors ?? '—'} · Sym {summary.symbolErrors ?? '—'}</strong>
          <small>{summary.frameErrors !== null ? `Frame errors: ${summary.frameErrors}` : 'MAC counters'}</small>
        </div>
      </div>
      {summary.downshiftReason && <p className="notice" role="status">{summary.downshiftReason}</p>}
      {hasPairs && (
        <div className="wired-snr-grid" aria-label="10GBASE-T 4-pair SNR margins">
          {summary.pairs.map(p => (
            <div className="wired-snr-row" key={p.key}>
              <span>Pair {p.label}</span>
              <span className="wired-snr-track" aria-hidden="true">
                <span className={'wired-snr-fill wired-' + p.grade} style={{width: `${p.pct}%`}}/>
              </span>
              <strong>{p.db !== null ? `${p.db.toFixed(1)} dB` : '—'}</strong>
            </div>
          ))}
          {summary.minMarginDb !== null && (
            <small className="muted">Min operating SNR margin: {summary.minMarginDb.toFixed(1)} dB ({summary.snrGrade.toUpperCase()})</small>
          )}
        </div>
      )}
      {(summary.lldpSummary || summary.cableSummary) && (
        <div className="wired-meta-list">
          {summary.lldpSummary && <p className="small"><strong>Neighbor:</strong> {summary.lldpSummary}</p>}
          {summary.cableSummary && <p className="small"><strong>Cable:</strong> {summary.cableSummary}</p>}
        </div>
      )}
    </section>
  );
}
