import React, {useEffect, useState} from 'react';
import {panelMode} from './panel';
import {parseManualUTC} from './clock-value';

type Call = (path: string, method?: string, body?: unknown) => Promise<any>;
type Clock = {utc?: number; source?: string; quality?: string; age_seconds?: number;
  estimated_error_seconds?: number; certificate_ready: boolean; reason?: string;
  correction_pending?: boolean; failure?: string; consumer_failure?: string; conflict?: {reason: string}; source_accuracy_assumed?: boolean;
  browser_clock_available?: boolean;
  settings?: {public_fallback: boolean; servers: {host: string; nts: boolean}[]}};

export async function sendClock(api: Call, manual?: number, force = false) {
  const source = manual === undefined ? 'browser' : 'manual';
  const started = performance.now();
  let best: {probe: any; utc_ns: number; rtt_ns: number} | undefined;
  for (let index = 0; index < 3; index++) {
    const before = performance.now(), wall = Date.now();
    const utc = manual === undefined ? wall : manual + before - started;
    const probe = await api('/time/probe', 'POST', {source});
    const elapsed = performance.now() - before;
    if (Math.abs(Date.now() - wall - elapsed) > 250) throw new Error('This computer’s clock changed during synchronization. Retry.');
    if (elapsed > 2000) continue;
    const candidate = {probe, utc_ns: Math.round((utc + elapsed / 2) * 1e6), rtt_ns: Math.round(elapsed * 1e6)};
    if (!best || candidate.rtt_ns < best.rtt_ns) best = candidate;
  }
  if (!best) throw new Error('The connection is too slow for a time update. Retry when it is responsive.');
  return api('/time/sample', 'POST', {source, nonce: best.probe.nonce, boot_id: best.probe.boot_id,
    utc_ns: best.utc_ns, rtt_ns: best.rtt_ns, force});
}

export function ClockSettings({api}: {api: Call}) {
  const [clock, setClock] = useState<Clock | null>(null), [error, setError] = useState(''), [busy, setBusy] = useState(false);
  const [manual, setManual] = useState(''), [force, setForce] = useState(false);
  const [servers, setServers] = useState(''), [publicFallback, setPublicFallback] = useState(true), [loaded, setLoaded] = useState(false);
  useEffect(() => {
    let live = true;
    const refresh = async () => {
      try {const value = await api('/time'); if (live) {setClock(value); if (!loaded && value.settings) {
        setServers(value.settings.servers.map((v: {host: string; nts: boolean}) => v.host + (v.nts ? ' nts' : '')).join('\n'));
        setPublicFallback(value.settings.public_fallback); setLoaded(true);
      }}} catch (e) {if (live) {setClock(null); setError((e as Error).message);}}
    };
    void refresh(); const timer = window.setInterval(refresh, 5000);
    return () => {live = false; window.clearInterval(timer);};
  }, [api, loaded]);
  async function action(fn: () => Promise<unknown>) {
    setBusy(true); setError('');
    try {await fn(); setClock(await api('/time'));} catch (e) {setError((e as Error).message);} finally {setBusy(false);}
  }
  async function configure() {
    const entries = servers.split('\n').map(v => v.trim()).filter(Boolean).map(line => {
      const parts = line.split(/\s+/);
      if (parts.length > 2 || (parts.length === 2 && parts[1] !== 'nts')) throw new Error('Use one host per line, optionally followed by nts.');
      return {host: parts[0], nts: parts[1] === 'nts'};
    });
    await api('/time/settings', 'PUT', {servers: entries, public_fallback: publicFallback});
  }
  return <section className="card"><h2>Date and time</h2>
    {error && <p className="error" role="alert">{error}</p>}
    <p><strong>{clock?.certificate_ready ? 'Time ready for certificates' : 'Waiting for current time'}</strong></p>
    {clock && <><p>{clock.utc ? new Date(clock.utc * 1000).toISOString().replace('T', ' ').replace('Z', ' UTC') : 'UTC unavailable'}<br/>
      Source: {clock.source || 'Unknown'} · {clock.quality || 'Unknown'}
      {typeof clock.age_seconds === 'number' && <> · updated {Math.floor(clock.age_seconds)} seconds ago</>}
      {typeof clock.estimated_error_seconds === 'number' && <><br/>Estimated error: ±{clock.estimated_error_seconds.toFixed(2)} seconds</>}</p>
      {clock.source_accuracy_assumed && <p className="muted">The owner’s clock is assumed correct. Its calendar time is not independently verified.</p>}
      {clock.reason && <p>{clock.reason}</p>}{clock.correction_pending && <p>Clock correction will apply when active measurements finish.</p>}
      {clock.consumer_failure && <p role="alert">A service needs attention: {clock.consumer_failure}. Check its service status.</p>}
      {clock.conflict && <><p role="alert">{clock.conflict.reason}</p><button disabled={busy} onClick={() => action(() => api('/time/network', 'POST'))}>Use network time when available</button></>}{clock.failure && <p role="alert">{clock.failure}</p>}</>}
    <p className="muted">Paired phones supply time automatically, including over USB. Saved time cannot account for time spent powered off.</p>
    <label className="clock-choice"><input type="checkbox" checked={force} onChange={e => setForce(e.target.checked)}/> Use this clock even if it disagrees with the established source (network updates pause for 10 minutes)</label>
    {clock?.browser_clock_available === false ? <p>This touchscreen uses the sensor’s clock. Connect a paired phone or enter UTC manually.</p> :
      <p><button disabled={busy} onClick={() => action(() => sendClock(api, undefined, force))}>Sync from this computer</button></p>}
    <form onSubmit={e => {e.preventDefault(); void action(async () => {
      await sendClock(api, parseManualUTC(manual), force);
    });}}><label className="field"><span>Manual UTC at submission{panelMode && ' · YYYY-MM-DDTHH:MM:SS'}</span><input aria-label="Manual UTC" type={panelMode ? 'text' : 'datetime-local'} step="1" required min="2026-01-01T00:00:00" max="2099-12-31T23:59:59" maxLength={19} placeholder={panelMode ? '2026-10-17T18:00:00' : undefined} autoCapitalize="off" autoComplete="off" spellCheck={false} value={manual} onChange={e => setManual(e.target.value)}/></label>
    <button disabled={busy}>Set UTC</button></form>
    <details><summary>Network time sources</summary><p>LAN servers advertised by DHCP are used automatically. Wi-Fi radios are never joined or reconfigured to obtain time.</p>
      <label className="field"><span>Configured servers · one host per line; append nts for Network Time Security</span><textarea rows={3} value={servers} onChange={e => setServers(e.target.value)}/></label>
      <label className="clock-choice"><input type="checkbox" checked={publicFallback} onChange={e => setPublicFallback(e.target.checked)}/> Allow public fallback through time.cloudflare.com</label>
      <p className="muted">Ordinary NTP is unauthenticated. NTS verifies its server and needs a plausible date before its TLS handshake can succeed.</p>
      <p><button disabled={busy} onClick={() => action(configure)}>Save time sources</button></p></details>
  </section>;
}
