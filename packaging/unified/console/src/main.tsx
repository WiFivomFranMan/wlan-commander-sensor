import React, {useCallback, useEffect, useRef, useState} from 'react';
import {createRoot} from 'react-dom/client';
import './style.css';
import {RadiusToolkit} from './radius';
import {assessMemory} from './memory';
import {passwordProblem, readSetupCode, takeSetupCode} from './setup';
import {missed, networkText, problemText} from './problems';
import {c5Channels, rfBudget, relativeSpectrum} from './c5';
import {Integrations, Security} from './standalone';
import {ClockSettings} from './clock';
import {panelMode, PanelHome, PanelMenu, DisplaySettings} from './panel';
import {Bluetooth} from './bluetooth';
import {C5Upgrade} from './c5-upgrade';
import {DeviceAccess, visiblePages} from './device-access';
import {WiredPortCard} from './wired';
import {DevicePassword, RestartWait, Software} from './software';
import {SoftwareReport} from './software-report';
import {outdated, restartExpected, signInText} from './updates';
import {Values, words} from './values';
import {checkText} from './checks';
import {boardName, jobText, radioChoices, radioUses, runState, stateText, waitingBytes} from './names';
import {WifiChange, WifiConnection, WifiLink} from './wifi';

const API = '/api/v2/commander';
let csrf: string | null = null;
// Which parts of this version are on (wc_parts.py). The sensor says it as it signs a browser in, so they are
// known before the console draws anything, also while a busy sensor answers little else.
let parts: string[] = [];
const signedIn = (session: {csrf: string; parts?: string[]}) => {csrf = session.csrf; parts = session.parts || [];};
const on = (part: string) => parts.includes(part);
type Data = Record<string, any>;
class ApiError extends Error { constructor(message: string, public status: number) { super(message); } }
// While a restart is expected: a sensor that checks its new version is busy, and one late answer does not mean that it is away.
// Once the new version has answered, no restart is due, and only silence counts: no refused connection or 502 by itself.
let answered = 0; const SILENCE = 20000;
const away = (atOnce: boolean) => {const restart = restartExpected(); if (restart && ((atOnce && !restart.seen) || Date.now() - answered > SILENCE)) window.dispatchEvent(new Event('wc-sensor-restarting'));};
// Every request of the console: one place that turns a failure into a sentence for the owner.
async function request(path: string, init: RequestInit = {}, retry = true): Promise<Response> {
  const write = !!init.method && init.method !== 'GET', restart = !write && !!restartExpected();
  let response: Response;
  try {response = await fetch(API + path, {...init, ...(restart && AbortSignal.timeout ? {signal: AbortSignal.timeout(10000)} : {}), credentials: 'same-origin', headers: {...init.headers, ...(write && csrf ? {'X-WC-CSRF': csrf} : {})}});}
  catch (e) {if (restart) away((e as Error)?.name !== 'TimeoutError'); throw new ApiError(networkText(e), 0);}
  // The web server in front of the sensor answers 502 or 504 when the sensor behind it does not.
  const behind = [502, 504].includes(response.status);
  if (!behind) answered = Date.now();
  if (response.ok) return response;
  if (restart && behind) away(true);
  const detail = (await response.json().catch(() => ({})))?.detail;
  if (response.status === 403 && detail === 'CSRF token required' && write && retry) {
    // Signing in again in another tab replaced this tab's token; the session itself is good.
    csrf = (await (await request('/auth/session')).json()).csrf;
    return request(path, init, false);
  }
  if (response.status === 401 && detail === 'Sign in required') window.dispatchEvent(new Event('wc-session-expired'));
  throw new ApiError(problemText(response.status, detail), response.status);
}
async function api<T = any>(path: string, method = 'GET', body?: unknown): Promise<T> {
  const response = await request(path, {method, headers: {Accept: 'application/json', ...(body === undefined ? {} : {'Content-Type': 'application/json'})},
    body: body === undefined ? undefined : JSON.stringify(body)});
  return response.json().catch(() => ({}));
}
// strict: report the first miss. For permissions, where not knowing means no.
function useRemote<T = Data>(path: string, interval = 10000, strict = false) {
  const [data, setData] = useState<T | null>(null), [error, setError] = useState('');
  const generation = useRef(0);
  const inFlight = useRef<Promise<void> | null>(null), misses = useRef(0);
  // fresh: after a change made here. A read that was already on its way may still say what was true before it.
  const refresh = useCallback(async (fresh = false) => {
    while (inFlight.current) {if (!fresh) return; await inFlight.current;}
    let done = () => {}; inFlight.current = new Promise<void>(resolve => {done = resolve;});
    const ticket = generation.current;
    try { const value = await api<T>(path); if (ticket === generation.current) {misses.current = 0; setData(value); setError('');} }
    catch (e) { if (ticket === generation.current && (missed(misses, e) || strict)) setError((e as Error).message); }
    finally {inFlight.current = null; done();}
  }, [path, strict]);
  useEffect(() => {generation.current++; misses.current = 0; setData(null); void refresh(); const timer = interval ? setInterval(() => void refresh(), interval) : undefined;
    return () => {generation.current++; clearInterval(timer);}; }, [refresh, interval]);
  return {data, error, refresh};
}
const NAV = [['dashboard', 'Dashboard', 'Your sensor at a glance'], ['wifi', 'Wi-Fi', 'Discover networks and understand clients'],
  ['capture', 'Capture', 'Record Wi-Fi traffic on one channel'], ['spectrum', 'Spectrum', 'See the RF environment'],
  ['rf-test', 'RF tests', 'Finite packet and tone tests with a USB C5'], ['network', 'Network tests', 'Measure performance and monitor connectivity'], ['radius', 'RADIUS', 'Authentication and accounting'],
  ['results', 'Results', 'Find and export your work'], ['device', 'Device', 'Health, interfaces and management'],
  ['integrations', 'Integrations', 'Scripts, MQTT and local AI agents'], ['security', 'Security', 'Password, certificate and time']];
const glyphs: Record<string, React.ReactNode> = {
  dashboard: <><rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/><rect x="14" y="14" width="7" height="7" rx="1"/></>,
  wifi: <><path d="M2 8a16 16 0 0 1 20 0M5 12a11 11 0 0 1 14 0M8 16a6 6 0 0 1 8 0"/><circle cx="12" cy="20" r="1"/></>,
  capture: <><rect x="3" y="5" width="18" height="14" rx="2"/><path d="m8 10 3 2-3 2m6 0h3"/></>,
  spectrum: <path d="M2 18h3l2-8 3 11 3-17 3 13 2-6 2 7h2"/>,
  network: <><circle cx="12" cy="5" r="3"/><circle cx="5" cy="19" r="3"/><circle cx="19" cy="19" r="3"/><path d="m10 8-4 8m8-8 4 8M8 19h8"/></>,
  radius: <><path d="m12 2 9 4v7c0 5-9 9-9 9s-9-4-9-9V6z"/><path d="m8 12 3 3 5-6"/></>,
  results: <><path d="M5 2h9l5 5v15H5zM14 2v6h5M8 12h8M8 16h8"/></>,
  device: <><rect x="5" y="5" width="14" height="14" rx="2"/><rect x="9" y="9" width="6" height="6"/><path d="M9 2v3m6-3v3M9 19v3m6-3v3M2 9h3m-3 6h3m14-6h3m-3 6h3"/></>,
};
function Icon({name}: {name: string}) {return <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.6" aria-hidden="true">{glyphs[name] || glyphs.device}</svg>;}
function Badge({children, kind = ''}: {children: React.ReactNode; kind?: string}) {return <span className={'badge ' + kind}>{children}</span>;}
function Card({title, children, className = ''}: {title: string; children: React.ReactNode; className?: string}) {return <section className={'card ' + className}><h2>{title}</h2>{children}</section>;}
function Notice({children}: {children: React.ReactNode}) {return <p className="notice" role="status">{children}</p>;}
function Fail({message}: {message?: string}) {return message ? <p className="error" role="alert">{message}</p> : null;}
function bytes(value?: number) {return typeof value !== 'number' ? 'Unavailable' : value >= 2 ** 30 ? (value / 2 ** 30).toFixed(1) + ' GiB' : value >= 2 ** 20 ? (value / 2 ** 20).toFixed(0) + ' MiB' : Math.ceil(value / 1024) + ' KiB';}
function MemoryNotice({health, stale}: {health: Data | null; stale: boolean}) {
  if (stale) return null;
  const memory = assessMemory(health?.memory);
  if (!memory.smallDevice && !['low', 'critical'].includes(memory.state)) return null;
  return <Notice><strong>{memory.state === 'critical' ? 'Very little RAM available. ' : memory.state === 'low' ? 'RAM is running low. ' : 'Small-memory device. '}</strong>
    {memory.available === undefined ? 'The available-memory reading is unavailable. ' : `${bytes(memory.available)} available of ${bytes(memory.total)} usable RAM. `}
    {memory.state === 'critical' ? 'Stop tools you are not using; memory shortages can slow the sensor or stop a process. ' : ''}
    Run heavier tools one at a time and leave Grafana dashboards off when not needed. Installing a tool does not keep it running.
    {' '}<a href="#/device">View device memory and dashboard controls →</a></Notice>;
}
const LOW_STORAGE = 1e9;
function StorageNotice({health, stale}: {health: Data | null; stale: boolean}) {
  const free = health?.disk?.free;
  if (stale || typeof free !== 'number' || free >= LOW_STORAGE) return null;
  return <Notice><strong>Storage is nearly full. </strong>{bytes(free)} free. Captures can stop early and an update cannot be downloaded. Download the files you want to keep under <a href="#/results">Results</a>, then delete them there.</Notice>;
}
function Field({label, children}: {label: string; children: React.ReactNode}) {return <label className="field"><span>{label}</span>{children}</label>;}
function Brand() {return <a className="brand" href="#/dashboard"><img src="/assets/wc-logo.png" alt=""/><span>WLAN<span className="brand-sub">COMMANDER</span></span></a>;}
function Auth({setup, initialCode, notice = '', complete, recheck}: {setup: boolean; initialCode: string | null; notice?: string; complete: () => void; recheck: (notice: string) => void}) {
  const [showPassword, setShowPassword] = useState(false);
  const [error, setError] = useState(''), [busy, setBusy] = useState(false), [code, setCode] = useState(setup ? initialCode || '' : ''), [password, setPassword] = useState(''), [usb, setUsb] = useState(false);
  useEffect(() => {if (setup && !initialCode) api('/setup/usb-secret').then(v => {setCode(v.code); setUsb(true);}).catch(() => {});}, [setup, initialCode]);
  async function submit(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault(); setError('');
    const fields = new FormData(event.currentTarget), typed = readSetupCode(code);
    const problem = setup ? typed.problem || passwordProblem(password, String(fields.get('confirm') || '')) : '';
    if (problem) {setError(problem); return;}
    setBusy(true);
    try {
      const result = await api(setup ? '/setup/claim' : '/auth/session', 'POST', setup ? {code: typed.code, password} : {username: fields.get('username'), password});
      signedIn(result); complete();
    } catch (e) {
      // Set up, or sent back to setup, somewhere else since this page was opened.
      if ((e as ApiError).status === 409) recheck((e as Error).message); else setError((e as Error).message);
    } finally {setBusy(false);}
  }
  return <main className="auth"><section className="auth-panel"><Brand/><p className="eyebrow">YOUR PORTABLE NETWORK WORKBENCH</p>
    <h1>{setup ? 'Set up your sensor' : 'Welcome to Commander'}</h1><p className="muted">{setup ? initialCode ? 'Code loaded from the sensor’s screen. Choose a password to finish setup.' : usb ? 'Code loaded over the direct USB connection. Choose a password to finish setup.' : 'Enter the one-time code from the sensor and choose a password.' : 'Sign in with this sensor’s device account. Your tools and results stay on the device.'}</p>
    {setup && !initialCode && !usb && <details><summary>Where is the code?</summary><ul><li><strong>On the sensor’s screen,</strong> as a QR code to scan or as text.</li><li><strong>Over USB:</strong> connect the sensor’s USB data port directly to this computer or phone, open https://198.18.42.1/ and the code fills in by itself.</li><li><strong>On its card:</strong> switch the sensor off, put the card in a computer and open WC-SETUP.TXT on the small CONFIGFS drive. If the computer offers to format anything, say no.</li></ul></details>}
    {notice && !error && <Notice>{notice}</Notice>}<Fail message={error}/><form onSubmit={submit}>
      {setup ? <Field label="One-time setup code"><input required value={code} onChange={e => setCode(e.target.value)} autoComplete="one-time-code" autoCapitalize="characters" autoCorrect="off" spellCheck={false}/></Field> : <Field label="Username"><input name="username" defaultValue="wlanpi" required autoComplete="username" autoCapitalize="none" autoCorrect="off" spellCheck={false}/></Field>}
      <Field label={setup ? 'New password · 8 characters minimum' : 'Password'}><input type={showPassword ? 'text' : 'password'} data-wc-secret="true" required maxLength={128} value={password} onChange={e => setPassword(e.target.value)} autoComplete={setup ? 'new-password' : 'current-password'}/></Field>
      {setup && <><Field label="Confirm password"><input type={showPassword ? 'text' : 'password'} data-wc-secret="true" name="confirm" required autoComplete="new-password"/></Field>{password.length > 0 && password.length < 12 && <Notice>Use 12+ characters when possible. This password also protects SSH on your network.</Notice>}</>}
      <div className="actions"><button type="button" aria-pressed={showPassword} onClick={() => setShowPassword(!showPassword)}>{showPassword ? 'Hide password' : 'Show password'}</button></div>
      <button className="primary full" disabled={busy}>{busy ? 'Working…' : setup ? 'Set password and open Commander' : 'Sign in'}</button></form>
    {!setup && <details><summary>Forgot the password?</summary><p>On a sensor with a removable card: switch it off, put the card in a computer and make a folder named WC-RESET on the small CONFIGFS drive. If the computer offers to format anything, say no. Put the card back and start the sensor. It shows a new setup code and keeps your files and settings.</p></details>}
    {!panelMode && <details><summary>Why did the browser warn me?</summary><p>The sensor makes its own certificate, and a browser cannot check who made it. That is normal for a device on your own network. {setup ? 'To be sure you reached your sensor, compare the SHA-256 fingerprint the browser shows for the certificate with the one in WC-SETUP.TXT on the sensor’s card.' : 'If you accepted this sensor’s certificate before and the warning is new, its card was written again, its certificate was replaced, or you reached another device.'}</p></details>}
    <a className="help-link" href="/guide/usb-setup">USB setup guide ↗</a></section></main>;
}
function Metric({label, value, note}: {label: string; value: React.ReactNode; note: string}) {return <div className="metric"><span className="eyebrow">{label}</span><strong>{value}</strong><small>{note}</small></div>;}
function AppLinks({section}: {section?: string}) {
  const {data, error} = useRemote<Data[]>('/apps');
  return <><Fail message={error}/><div className="tool-grid">{data?.filter(a => !section || a.section === section).map(a => <article className="tool-card" key={a.id}><div className="card-top"><Icon name={a.section}/><Badge>{stateText(a.state)}</Badge></div><h3>{a.name}</h3><p className="muted">{a.description}</p>
    {a.launch_url ? <a className="text-link" href={a.launch_url}>Open {a.name} →</a> : <><p className="muted small">{a.reason || 'Enable or start this tool in Commander.'}</p>{!section && <a className="text-link" href={'#/' + a.section}>Go to {NAV.find(p => p[0] === a.section)?.[1] || 'Device'} →</a>}</>}</article>)}</div></>;
}
function Dashboard({cap, health}: {cap: Data | null; health: Data | null}) {
  const orb = useRemote('/monitoring/orb');
  const integration = useRemote('/integrations/summary', 30000);
  return <><section className="hero"><div><p className="eyebrow">READY FOR YOUR NEXT INVESTIGATION</p><h2>Understand the network.<br/><span>Keep every tool within reach.</span></h2><p>Start with discovery, record the evidence, then follow the results.</p></div><Icon name="wifi"/></section>
    <div className="metrics"><Metric label="Wi-Fi radios" value={cap?.radios?.length ?? '—'} note={cap ? boardName(cap.board) : 'Checking hardware'}/><Metric label="Active jobs" value={cap?.jobs?.length ?? '—'} note="Shared with the app and front panel"/>
      <Metric label="Storage free" value={health ? bytes(health.disk?.free) : '—'} note="Captures and results on this sensor"/><Metric label="Orb monitoring" value={stateText(orb.data?.state) || '—'} note={orb.data?.enabled ? 'Monitoring enabled' : 'Enable when you need continuous monitoring'}/></div>
    <div className="quick-grid">{[['wifi', 'Discover Wi-Fi', 'Scan networks and explore clients'], ['capture', 'Capture traffic', 'Choose a radio and collect evidence'], ['network', 'Test a connection', 'Speed, reachability and continuous monitoring'], ['radius', 'Investigate 802.1X', 'Configure authentication and review results']].map(([id, title, detail]) =>
      <a className="quick-card" href={'#/' + id} key={id}><Icon name={id}/><h3>{title}</h3><p>{detail}</p><span>Get started →</span></a>)}</div>
    <Card title="Standalone connections"><Fail message={integration.error}/><p>MQTT: {words(integration.data?.mqtt?.publisher?.state) || 'Checking'} · {integration.data?.mqtt?.queue?.events || 0} buffered job events.</p>
      {integration.data?.certificate?.expires && <p>HTTPS certificate expires {new Date(integration.data.certificate.expires * 1000).toLocaleDateString()}.</p>}
      {integration.data?.certificate?.renewal?.state === 'failed' && <Notice>Certificate renewal failed. Review CA trust, DNS and device time under Security.</Notice>}
      <div className="actions"><a href="#/integrations">Manage integrations →</a><a href="#/security">Certificate trust →</a></div></Card>
    <Card title="Your toolbench"><AppLinks/></Card></>;
}
function ToolControl({tool, cap, refresh}: {tool: Data; cap: Data; refresh: (fresh?: boolean) => Promise<void>}) {
  const [iface, setIface] = useState(''), [frequency, setFrequency] = useState(''), [doing, setDoing] = useState(''), [error, setError] = useState('');
  const job = cap.jobs.find((j: Data) => j.resources.includes('tool-' + tool.id)), running = !!job, busy = !!doing;
  const choices = radioChoices(cap.radios, tool, cap.jobs), choice = choices.find(c => c.name === iface) || choices[0];
  const selected = choice?.name || '', radio = choice?.radio, name = tool.id === 'capture' ? 'capture' : tool.label;
  // A capture may listen on any enabled channel; a test network only where the radio may transmit.
  const channels: Data[] = (radio?.frequencies || []).filter((c: Data) => !c.disabled && (tool.id === 'capture' || (!c.no_ir && !c.radar)));
  const bands: [string, Data[]][] = [['2.4 GHz', channels.filter(c => c.mhz < 3000)], ['5 GHz', channels.filter(c => c.mhz >= 3000 && c.mhz < 5950)], ['6 GHz', channels.filter(c => c.mhz >= 5950)]];
  const chosen = channels.some(c => String(c.mhz) === frequency) ? frequency : '';
  async function action(start: boolean) {
    setDoing(start ? 'Starting' : 'Stopping'); setError(''); if (start) setIface(selected);
    // The sensor answers once the tool runs or has ended, which takes a few seconds; what runs is read again before the buttons come back.
    // Not for ever: when the connection breaks just then, the next regular read tells.
    try {await api(`/tools/${tool.id}/${start ? 'start' : 'stop'}`, 'POST', start ? {interface: selected, frequency: chosen ? Number(chosen) : null} : undefined); await Promise.race([refresh(true), new Promise(resolve => setTimeout(resolve, 10000))]);}
    catch (e) {setError((e as Error).message);} finally {setDoing('');}
  }
  return <Card title={tool.label}><p className="muted">{tool.id === 'capture' ? 'Record up to 15 minutes on one 20 MHz channel. A radio that is connected to a Wi-Fi network is left alone.' : tool.id === 'kismet' ? 'List networks, clients and alerts across all channels. Open its explorer once it runs.' : tool.id === 'scanner' ? 'Record the networks in range, again and again, for up to 15 minutes or until you press Stop. The file then appears under Results.' : tool.id === 'profiler' ? 'Open a test network and record what a phone or laptop supports when it joins. Its name starts with “Profiler”; the password is “profiler” unless you changed it.' : ''}</p>
    <Fail message={error}/>{tool.reason && !running && <Notice>{cap.radios.length ? tool.reason : 'No Wi-Fi radio was found. Fit a supported Wi-Fi card or connect a USB adapter, then restart the sensor.'}</Notice>}{(busy || running) && <p role="status"><Badge kind={busy ? '' : 'good'}>{busy ? doing + '…' : 'Running'}</Badge>{doing === 'Starting' ? ' The sensor prepares the radio. This can take a few seconds.' : !busy && tool.id === 'scanner' ? ' Press Stop when you have enough.' : ''}</p>}<div className="form-grid"><Field label="Radio"><select value={selected} onChange={e => setIface(e.target.value)}>{choices.map(c => <option key={c.name} value={c.name}>{c.label}</option>)}</select></Field>
      {['profiler', 'capture'].includes(tool.id) && <Field label="Channel"><select value={chosen} onChange={e => setFrequency(e.target.value)}><option value="">{tool.id === 'capture' ? 'The channel the radio is on' : 'Choose a channel'}</option>{bands.filter(([, list]) => list.length).map(([band, list]) => <optgroup label={band} key={band}>{list.map(c => <option value={c.mhz} key={c.mhz}>{c.channel} · {c.mhz} MHz</option>)}</optgroup>)}</select></Field>}</div>
    <div className="actions"><button className="primary" disabled={busy || running || !tool.available || !selected || (tool.id === 'profiler' && !chosen)} onClick={() => action(true)}>{doing === 'Starting' ? 'Starting…' : 'Start ' + name}</button><button disabled={busy || !running} onClick={() => action(false)}>{doing === 'Stopping' ? 'Stopping…' : 'Stop'}</button>
      {tool.id === 'kismet' && running && <a href="/tools/kismet/" className="text-link">Open explorer →</a>}</div></Card>;
}
function Wifi({cap, refresh, capture = false}: {cap: Data | null; refresh: (fresh?: boolean) => Promise<void>; capture?: boolean}) {
  return <><Notice>{capture ? 'Finished captures appear under Results.' : 'These tools and the WLAN Commander app share the radios. One radio does one job at a time.'}</Notice>
    {!cap ? <p>Checking radios…</p> : <div className="grid">{cap.tools.filter((t: Data) => capture ? t.id === 'capture' : t.id !== 'capture').map((tool: Data) => <ToolControl key={tool.id} tool={tool} cap={cap} refresh={refresh}/>)}</div>}
    </>;
}
const PAUSES: Record<string, string> = {'browser-speed': 'a speed test', operator: 'your 15-minute pause', iperf3: 'the iPerf3 listener', xfr: 'the xfr listener'};
function Orb() {
  const status = useRemote('/monitoring/orb'), [error, setError] = useState(''), [summary, setSummary] = useState<Data | null>(null), [link, setLink] = useState(''), [hold, setHold] = useState<string | null>(null), [busy, setBusy] = useState(false);
  async function action(fn: () => Promise<unknown>) {setBusy(true); setError(''); try {await fn(); await status.refresh();} catch(e) {setError((e as Error).message);} finally {setBusy(false);}}
  return <Card title="Orb · continuous monitoring"><div className="card-top"><p className="muted">Track connection quality over time. Orb makes active measurements and can use uplink bandwidth.</p><Badge>{stateText(status.data?.state) || 'Checking'}</Badge></div>
    <Fail message={error || status.error}/><Notice>Monitoring is opt-in on fresh installs. Account linking opens Orb’s website; your Orb password stays with Orb.</Notice>
    {status.data?.pause_reasons?.length > 0 && <Notice>Paused for: {status.data?.pause_reasons.map((r: string) => PAUSES[r] || r).join(', ')}</Notice>}
    <div className="actions"><button className="primary" disabled={busy || !status.data?.installed} onClick={() => action(() => api('/monitoring/orb', 'PUT', {enabled: !status.data?.enabled}))}>{status.data?.enabled ? 'Disable monitoring' : 'Enable monitoring'}</button>
      <button disabled={busy || !status.data?.active} onClick={() => action(async () => {const v = await api('/monitoring/orb/link', 'POST'); setLink(v.url);})}>Link Orb account</button>
      <button disabled={busy || !status.data?.active} onClick={() => action(async () => {setSummary(await api('/monitoring/orb/summary'));})}>Read summary</button>
      <button disabled={busy || (!hold && !status.data?.active)} onClick={() => action(async () => {if (hold) {await api('/monitoring/orb/holds/' + hold, 'DELETE'); setHold(null);} else {const v = await api('/monitoring/orb/holds', 'POST', {reason: 'operator', seconds: 900}); setHold(v.token);}})}>{hold ? 'Resume my pause' : 'Pause for 15 minutes'}</button></div>
    <Field label="Orb automatic updates"><input type="checkbox" checked={!!status.data?.updates} disabled={busy || !status.data?.installed} onChange={e => action(() => api('/monitoring/orb', 'PUT', {updates: e.target.checked}))}/></Field>
    {link && <div className="link-box"><a href={link} target="_blank" rel="noopener noreferrer" className="primary">Continue to Orb account linking ↗</a><button onClick={() => navigator.clipboard.writeText(link).catch(() => setError('Copy unavailable; open the link instead.'))}>Copy linking URL</button></div>}
    {summary && <><p className="muted">{summary.version}</p><pre className="output">{summary.summary}</pre></>}<p className="small muted">{status.data?.link_status_reason}</p></Card>;
}
function Speed() {
  const [busy, setBusy] = useState(false), [error, setError] = useState(''), [progress, setProgress] = useState(''), [result, setResult] = useState<Data | null>(null);
  async function run() {
    setBusy(true); setError(''); let hold: string | null = null;
    try {
      // Without the pause the result can be a little low; that is no reason to refuse the test.
      hold = await api('/monitoring/orb/holds', 'POST', {reason: 'browser-speed', seconds: 300}).then(v => v.token).catch(() => null);
      setProgress('Measuring download…'); let started = performance.now();
      const down = await request('/speed/download', {cache: 'no-store', signal: AbortSignal.timeout(120000)});
      const download = (await down.arrayBuffer()).byteLength * 8 / ((performance.now() - started) / 1000) / 1e6;
      const payload = new Uint8Array(16 * 1024 * 1024);
      for (let offset = 0; offset < payload.length; offset += 65536) crypto.getRandomValues(payload.subarray(offset, offset + 65536));
      setProgress('Measuring upload…'); started = performance.now();
      const up = await request('/speed/upload', {method: 'POST', body: payload, signal: AbortSignal.timeout(120000)});
      await up.json(); const upload = payload.byteLength * 8 / ((performance.now() - started) / 1000) / 1e6;
      setResult(await api('/reports/speed', 'POST', {download_mbps: download, upload_mbps: upload})); setProgress('Saved to Results');
    } catch(e) {setError((e as Error).message);} finally {
      if (hold) try {await api('/monitoring/orb/holds/' + hold, 'DELETE');} catch {setError('Test finished; Orb restoration is pending. Its pause expires automatically.');}
      setBusy(false);
    }
  }
  return <Card title="Browser ↔ sensor speed"><p className="muted">Measure this browser’s path to the sensor. Results are client-reported LAN measurements, not an Internet speed rating. Orb pauses during the test.</p><Fail message={error}/><div className="actions"><button className="primary" disabled={busy} onClick={run}>{busy ? progress : 'Run speed test'}</button>{!busy && progress && <span className="muted">{progress}</span>}</div>
    {result && <div className="metrics"><Metric label="Download" value={result.download_mbps + ' Mbps'} note="Client-reported"/><Metric label="Upload" value={result.upload_mbps + ' Mbps'} note="Client-reported"/></div>}</Card>;
}
function Servers() {
  const servers = useRemote<Data[]>('/servers'), interfaces = useRemote<Data[]>('/servers/interfaces'), [iface, setIface] = useState(''), [error, setError] = useState(''), [busy, setBusy] = useState(false);
  async function action(id: string, start: boolean) {setBusy(true); setError(''); try {await api(`/servers/${id}/${start ? 'start' : 'stop'}`, 'POST', start ? {interface: iface || interfaces.data?.[0]?.interface} : undefined); await servers.refresh();} catch(e) {setError((e as Error).message);} finally {setBusy(false);}}
  return <Card title="iPerf3 and xfr listeners"><p className="muted">Start a 15-minute listener bound to a selected address. Orb pauses while the listener is active.</p><Fail message={error || servers.error || interfaces.error}/><Field label="Listen on"><select value={iface || interfaces.data?.[0]?.interface || ''} onChange={e => setIface(e.target.value)}>{interfaces.data?.map(i => <option value={i.interface} key={i.interface}>{i.interface} · {i.address}</option>)}</select></Field>
    {servers.data?.map(s => <div className="list-row" key={s.id}><div><strong>{s.id}</strong><p className="muted small">Port {s.port} · {s.active ? 'Listening' : 'Stopped'}</p></div><button disabled={busy || !s.installed || !interfaces.data?.length} onClick={() => action(s.id, !s.active)}>{s.active ? 'Stop' : 'Start'}</button></div>)}</Card>;
}
function Diagnostics() {
  const [kind, setKind] = useState('ping'), [target, setTarget] = useState(''), [busy, setBusy] = useState(false), [error, setError] = useState(''), [result, setResult] = useState<Data | null>(null);
  const verdict = result && checkText(result);
  return <Card title="Reachability and DNS"><form onSubmit={async e => {e.preventDefault(); setBusy(true); setError(''); setResult(null); try {setResult(await api('/diagnostics/run', 'POST', {kind, target: target.trim()}));} catch(e) {setError((e as Error).message);} finally {setBusy(false);}}}>
    <div className="form-grid"><Field label="Check"><select value={kind} onChange={e => setKind(e.target.value)}><option value="ping">Ping</option><option value="trace">Traceroute</option><option value="dns">DNS lookup</option></select></Field><Field label="Host or IP"><input required value={target} onChange={e => setTarget(e.target.value)} placeholder="gateway.example or 192.0.2.1"/></Field></div><button className="primary" disabled={busy}>{busy ? 'Checking…' : 'Run check'}</button></form><Fail message={error}/>{result && verdict && <div role="status"><p className={verdict.ok ? '' : 'notice'}>{verdict.text}</p>{result.output?.trim() && <pre className="output">{result.output.trim()}</pre>}</div>}</Card>;
}
function Network() {return <><div className="grid">{panelMode ? <Notice>For LAN throughput, use an iPerf3/xfr peer. The built-in browser here connects over loopback.</Notice> : <Speed/>}<Servers/><Diagnostics/></div><Orb/></>;}
function Spectrum() {
  const inventory = useRemote('/spectrum'), session = useRemote('/spectrum/session', panelMode ? 500 : 150), [band, setBand] = useState('5'), [source, setSource] = useState('wcn7850'), [error, setError] = useState(''), [busy, setBusy] = useState(false), [boards, setBoards] = useState<string[] | null>(null);
  const canvas = useRef<HTMLCanvasElement>(null), peak = useRef<(number | null)[]>([]), waterfall = useRef<(number | null)[][]>([]), sequence = useRef<number | null>(null), geometry = useRef('');
  useEffect(() => {if (session.data?.active) {setSource(session.data.source); if (session.data.band) setBand(session.data.band);}}, [session.data?.active, session.data?.source, session.data?.band]);
  useEffect(() => {const frame = session.data?.frame; if (!frame && session.data?.source === 'esp_sdr' && session.data?.error && canvas.current) {peak.current = []; waterfall.current = []; sequence.current = null; const context = canvas.current.getContext('2d'); if (context) {context.fillStyle = '#091626'; context.fillRect(0, 0, canvas.current.width, canvas.current.height);} } if (!frame || !canvas.current || sequence.current === frame.sequence) return;
    sequence.current = frame.sequence; const bins: (number | null)[] = frame.samples, key = `${frame.source}/${frame.start_mhz}/${frame.step_mhz}/${bins.length}`;
    if (key !== geometry.current) {peak.current = []; waterfall.current = []; geometry.current = key;}
    peak.current = bins.map((v, i) => v === null ? peak.current[i] ?? null : Math.max(v, peak.current[i] ?? -Infinity)); waterfall.current.unshift(bins); waterfall.current = waterfall.current.slice(0, 80);
    const chart = canvas.current; const observedWidth = Math.max(260, Math.floor(chart.clientWidth)); if (chart.width !== observedWidth) chart.width = observedWidth;
    const ctx = chart.getContext('2d'); if (!ctx) return; const width = chart.width, relative = relativeSpectrum(frame.units), floor = relative ? 0 : -110, top = relative ? Math.max(1, ...peak.current.filter((v): v is number => v !== null)) : -10;
    const scale = (v: number) => Math.min(1, Math.max(0, (v - floor) / (top - floor))), left = 58, plot = width - left - 20;
    ctx.fillStyle = '#091626'; ctx.fillRect(0, 0, width, canvas.current.height); ctx.font = '12px system-ui';
    for (let n = 0; n <= 4; n++) {const y = 25 + n * 42; ctx.strokeStyle = '#234158'; ctx.beginPath(); ctx.moveTo(left, y); ctx.lineTo(width - 20, y); ctx.stroke(); ctx.fillStyle = '#afc2d4'; ctx.fillText((top - n * (top - floor) / 4).toFixed(0), 8, y + 4);}
    for (const [values, color] of [[peak.current, '#ff9d48'], [bins, '#53d4cc']] as [(number | null)[], string][]) {ctx.beginPath(); ctx.strokeStyle = color; let started = false; values.forEach((v, i) => {if (v === null) {started = false; return;} const x = left + (i + .5) * plot / bins.length, y = 193 - scale(v) * 168; started ? ctx.lineTo(x, y) : ctx.moveTo(x, y); started = true;}); ctx.stroke();}
    const start = frame.start_mhz - frame.step_mhz / 2, end = frame.start_mhz + (bins.length - .5) * frame.step_mhz; ctx.fillStyle = '#afc2d4'; ctx.fillText(`${start.toFixed(1)} MHz`, left, 217); if (width >= 500) ctx.fillText(`${((start + end) / 2).toFixed(1)} MHz`, width / 2 - 35, 217); ctx.fillText(`${end.toFixed(1)} MHz`, width - 115, 217);
    waterfall.current.forEach((row, y) => row.forEach((v, x) => {if (v === null) return; const level = scale(v); ctx.fillStyle = `hsl(${220 - 180 * level} 75% ${20 + 40 * level}%)`; ctx.fillRect(left + x * plot / bins.length, 240 + y * 2, plot / bins.length + .5, 2);}));
  }, [session.data]);
  async function toggle() {setBusy(true); setError(''); try {if (session.data?.active) await api('/spectrum/session', 'DELETE'); else {peak.current = []; waterfall.current = []; sequence.current = null; await api('/spectrum/session', 'POST', {band, source, ...(source === 'esp_sdr' ? {boards: selectedBoards} : {})});} await session.refresh();} catch(e) {setError((e as Error).message);} finally {setBusy(false);}}
  const idleBoards: string[] = inventory.data?.esp_sdr?.boards?.filter((b: Data) => b.compatible && !b.busy).map((b: Data) => b.serial) || [];
  const selectedBoards = boards ?? idleBoards;
  const choices = [{id:'esp_sdr', label:'ESP32-C5 · grouped USB boards', available: inventory.data?.esp_sdr?.available}, {id:'wcn7850', label:'Qualcomm WCN7850', available: inventory.data?.wcn7850?.available}, {id:'wipry', label:'Oscium WiPry Clarity', available: inventory.data?.wipry_clarity?.present && inventory.data?.wipry_clarity?.installed}, {id:'nxt2000', label:'NetAlly NXT-2000', available: inventory.data?.nxt_2000?.present && inventory.data?.nxt_2000?.installed}];
  const relative = (session.data?.active ? session.data?.source : source) === 'wcn7850' || (session.data?.active ? session.data?.source : source) === 'esp_sdr';
  const none = !!inventory.data && !choices.some(c => c.available) && !session.data?.active;
  return <><Card title="Live spectrum">{none && <Notice>No spectrum analyzer was found. Connect an ESP32-C5 board with WLAN Commander firmware, a WiPry Clarity or an NXT-2000 over USB, or fit a Qualcomm WCN7850 card.</Notice>}<Notice>{source === 'esp_sdr' ? 'Relative, uncalibrated FFT levels from one to six USB C5 boards. Captures have time gaps; levels across boards are not calibrated.' : relative ? 'Sweeps enabled channels at 20 MHz using relative, uncalibrated FFT magnitudes. Disconnect the Qualcomm station first.' : 'Device-scaled dBm; no user calibration applied. USB analyzers do not retune Wi-Fi radios.'} One band at a time, at most 10 updates/second for ten minutes. Missing measurements remain blank.</Notice><Fail message={error || inventory.error || session.error || session.data?.error}/>
    <div className="actions"><Field label="Analyzer"><select value={source} disabled={!!session.data?.active} onChange={e => {setSource(e.target.value); if ((band === '2' && e.target.value === 'wcn7850') || (band === '6' && e.target.value === 'esp_sdr')) setBand('5');}}>{choices.map(c => <option value={c.id} key={c.id}>{c.label}{!c.available ? ' · unavailable' : ''}</option>)}</select></Field><Field label="Band"><select value={band} disabled={!!session.data?.active} onChange={e => setBand(e.target.value)}>{source !== 'wcn7850' && <option value="2">2.4 GHz sweep</option>}<option value="5">{'5 GHz sweep'}</option>{source !== 'esp_sdr' && <option value="6">{'6 GHz sweep'}</option>}</select></Field><button className="primary" disabled={busy || (!session.data?.active && (!choices.find(c => c.id === source)?.available || (source === 'esp_sdr' && !selectedBoards.length)))} onClick={toggle}>{session.data?.active ? 'Stop spectrum' : 'Start spectrum'}</button><button onClick={() => {peak.current = [];}}>Reset peak hold</button></div>
    {source === 'wcn7850' && !none && !inventory.data?.wcn7850?.available && <p className="muted">{inventory.data?.wcn7850?.reason}</p>}
    {source === 'esp_sdr' && <fieldset className="c5-boards"><legend>C5 boards</legend>{inventory.data?.esp_sdr?.boards?.map((b: Data) => <label key={b.serial}><input type="checkbox" disabled={!!session.data?.active || b.busy || !b.compatible} checked={(session.data?.active ? session.data?.boards || [] : selectedBoards).includes(b.serial)} onChange={e => setBoards(e.target.checked ? [...selectedBoards, b.serial] : selectedBoards.filter(id => id !== b.serial))}/>{b.serial}{b.busy ? ' · in use' : !b.compatible ? ' · compatible firmware required' : ''}</label>)}{!inventory.data?.esp_sdr?.present && <p>Connect C5 boards through their native USB data ports.</p>}</fieldset>}
    <canvas ref={canvas} width={960} height={420} aria-label="Spectrum, peak hold and waterfall"/><p className="small muted">FFT: teal · Peak hold: orange · {session.data?.active ? 'Live' : 'Stopped'} · {relative ? 'Relative magnitude' : 'dBm (device scale)'}{(Array.isArray(session.data?.frame?.missing_bins) ? session.data.frame.missing_bins.length : session.data?.frame?.missing_bins) > 0 ? ` · ${Array.isArray(session.data?.frame?.missing_bins) ? session.data?.frame?.missing_bins.length : session.data?.frame?.missing_bins} unmeasured bins` : ''}{session.data?.frame?.saturation ? ' · Analyzer reports saturation' : ''}{source === 'esp_sdr' && session.data?.frame ? ` · ${session.data.frame.board_count} boards · ${(session.data.frame.frame_hz || 0).toFixed(2)} sweeps/sec · gapped snapshots` : ''}</p></Card></>;
}
function RFTests() {
  const inventory = useRemote('/c5', 3000), job = useRemote('/c5/rf', 500);
  const [board, setBoard] = useState(''), [mode, setMode] = useState('single'), [waveform, setWaveform] = useState('PACKET'), [channel, setChannel] = useState(1), [band, setBand] = useState('24'), [speed, setSpeed] = useState('fast');
  const [duration, setDuration] = useState(1000), [on, setOn] = useState(1000), [off, setOff] = useState(1000), [count, setCount] = useState(3), [attenuation, setAttenuation] = useState(20), [busy, setBusy] = useState(false), [error, setError] = useState('');
  const choices: Data[] = (inventory.data?.boards || []).filter((b: Data) => b.rf_approval?.approved), eligible = choices.filter(b => b.generator_supported && !b.busy), active = !!job.data?.active, mine = !!job.data?.mine;
  const [shielded, setShielded] = useState(false), [approved, setApproved] = useState(false);
  useEffect(() => {let current = true; setShielded(false); setApproved(false); if (board) void api('/c5/rf/approval/'+board).then(v => {if (current) setApproved(v.approved === true);}).catch(() => {if (current) setApproved(false);}); return () => {current = false;};}, [board]);
  const budget = rfBudget(mode, duration, band, speed, on, off, count), identifier = job.data?.id;
  useEffect(() => {if (!board && eligible.length) setBoard(eligible[0].serial);}, [board, inventory.data]);
  useEffect(() => {
    if (!active || !mine || !identifier) return;
    const renew = () => api(`/c5/rf/${identifier}/heartbeat`, 'POST').catch(e => setError((e as Error).message));
    void renew(); const timer = setInterval(renew, 2000);
    const stop = () => {void api(`/c5/rf/${identifier}`, 'DELETE').catch(() => {});};
    window.addEventListener('pagehide', stop);
    return () => {clearInterval(timer); window.removeEventListener('pagehide', stop); stop();};
  }, [active, mine, identifier]);
  async function start(event: React.FormEvent) {
    event.preventDefault(); setBusy(true); setError('');
    const request: Data = {board, mode, waveform, shielding_ack: shielded, backoff_qdb: Math.round(attenuation * 4), request_id: crypto.randomUUID()};
    if (mode === 'single') Object.assign(request, {channel, duration_ms: duration});
    else if (mode === 'traverse') Object.assign(request, {band, speed});
    else Object.assign(request, {channel, on_ms: on, off_ms: off, count});
    try {await api('/c5/rf', 'POST', request); await job.refresh();} catch(e) {setError((e as Error).message);} finally {setBusy(false); setShielded(false);}
  }
  async function stop() {setBusy(true); setError(''); try {await api(`/c5/rf/${identifier}`, 'DELETE'); await job.refresh(); await inventory.refresh();} catch(e) {setError((e as Error).message);} finally {setBusy(false);}}
  return <><C5Upgrade api={api} boards={choices}/><Card title="C5 RF tests"><Notice><strong>RF hazard: use only inside a verified RF shielded enclosure / Faraday cage or a properly terminated conducted test setup.</strong> RF output can disrupt networks and trigger DFS channel changes. Device approval does not verify shielding. Each run requires a fresh acknowledgement. Firmware sessions expire after at most 15 minutes.</Notice>
    {!approved && <p>Device access is unavailable for the selected board.</p>}
    <Notice>Finite packet or narrow-tone tests on 2.4 GHz and supported non-DFS 5 GHz channels. Attenuation is relative; output power and packet duty cycle are uncalibrated. The board cannot capture or scan spectrum during its RF test.</Notice>
    <Fail message={error || inventory.error || job.error || job.data?.error}/>
    {!eligible.length && !active && <p className="muted">Connect a C5 with the experimental all-in-one firmware.</p>}
    <p className="small muted"> <a href={API+'/c5/firmware/manifest'}>Firmware details</a> · <a href={API+'/c5/firmware/image'}>Download image</a> · <a href={API+'/c5/firmware/source'}>Download sources</a></p>
    <form onSubmit={start}><fieldset disabled={active || busy} className="rf-settings"><div className="form-grid">
      <Field label="C5 board"><select required value={board} onChange={e => setBoard(e.target.value)}><option value="">Select a board</option>{choices.map(b => <option key={b.serial} value={b.serial} disabled={!b.generator_supported || b.busy}>{b.serial}{b.busy ? ' · in use' : !b.generator_supported ? ' · locked RF firmware required' : ''}</option>)}</select></Field>
      <Field label="Run"><select value={mode} onChange={e => setMode(e.target.value)}><option value="single">Single channel</option><option value="traverse">Traverse band once</option><option value="pulse">Finite pulses</option></select></Field>
      <Field label="Waveform"><select value={waveform} onChange={e => setWaveform(e.target.value)}><option value="PACKET">Packets · 20 MHz configuration</option><option value="CW">Narrow tone</option></select></Field>
      <Field label="Attenuation (dB)"><input required type="number" min="0" max="20" step="0.25" value={attenuation} onChange={e => setAttenuation(Number(e.target.value))}/></Field>
      {mode !== 'traverse' && <Field label="Channel"><select value={channel} onChange={e => setChannel(Number(e.target.value))}>{[...c5Channels['24'], ...c5Channels['5']].map(c => <option key={c} value={c}>{c} · {c < 15 ? '2.4' : '5'} GHz</option>)}</select></Field>}
      {mode === 'single' && <Field label="Burst duration (ms)"><input required type="number" min="1" max="30000" value={duration} onChange={e => setDuration(Number(e.target.value))}/></Field>}
      {mode === 'traverse' && <><Field label="Band"><select value={band} onChange={e => setBand(e.target.value)}><option value="24">2.4 GHz · channels 1–11</option><option value="5">5 GHz · nine non-DFS channels</option></select></Field><Field label="Dwell"><select value={speed} onChange={e => setSpeed(e.target.value)}><option value="fast">Fast · 5 seconds per channel</option><option value="slow">Slow · 30 seconds per channel</option></select></Field></>}
      {mode === 'pulse' && <><Field label="On time (ms)"><input required type="number" min="1" max="30000" value={on} onChange={e => setOn(Number(e.target.value))}/></Field><Field label="Off time (ms)"><input required type="number" min="1" max="30000" value={off} onChange={e => setOff(Number(e.target.value))}/></Field><Field label="Pulse count"><input required type="number" min="1" max="30" value={count} onChange={e => setCount(Number(e.target.value))}/></Field></>}
    </div></fieldset><p className="small muted">Planned run: {(budget/1000).toFixed(1)} seconds. If control disconnects, the eight-second operator lease expires and stops the run.</p>
    <label><input type="checkbox" checked={shielded} disabled={active || busy} onChange={e => setShielded(e.target.checked)}/> I confirm verified RF shielding or a terminated conducted test setup for this run.</label>
    <button className="primary" disabled={!approved || !shielded || active || busy || !eligible.some(b => b.serial === board) || budget > 600000 || budget <= 0}>Start RF test</button></form>
    {active && <div className="actions"><Badge kind="warning">{job.data?.progress?.phase || 'Preparing board'}</Badge><span>{job.data?.board} · channel {job.data?.progress?.channel || '—'} · step {job.data?.progress?.step || 0}/{job.data?.progress?.steps || '—'} · {((job.data?.progress?.remaining_ms || 0)/1000).toFixed(1)} seconds remaining</span><button className="danger" disabled={busy || !mine} onClick={stop}>Stop RF test</button>{!mine && <p>This run is controlled by another authenticated session.</p>}</div>}
    {!active && identifier && <p className="muted">{job.data?.state} · {job.data?.idle_restored ? 'Idle BLE restored' : 'Idle restoration unconfirmed'}{job.data?.stop_reason ? ` · ${job.data.stop_reason}` : ''}</p>}
  </Card></>;
}

function Accounting() {
  const [view, setView] = useState('accounting/sessions'), [error, setError] = useState(''), [data, setData] = useState<Data | null>(null), [sessions, setSessions] = useState<Data[]>([]), [connections, setConnections] = useState<Data[]>([]), [busy, setBusy] = useState(false), [outcome, setOutcome] = useState<unknown>(null);
  const [views, setViews] = useState(true);
  const activeSessions = sessions.filter(s => s.active === true && s.stale !== true);
  const readyConnections = connections.filter(c => c.ready_for_reverse_coa === true);
  useEffect(() => {
    let mounted = true;
    const refresh = async () => {
      try {
        const [sessionRows, peers] = await Promise.all([api('/radius/read/accounting/sessions'), api('/radius/read/radsec/connections')]);
        if (mounted) { setSessions(sessionRows.sessions || []); setConnections(peers.connections || []); setError(''); setViews(true); }
      } catch (e) {
        if (!mounted) return;
        setSessions([]); setConnections([]);
        // Not a fault: the engine is off, or these views were never turned on. Both can be done here.
        if ((e as ApiError).status === 400) setViews(false); else setError((e as Error).message);
      }
    };
    void refresh();
    const timer = setInterval(() => void refresh(), 5000);
    return () => { mounted = false; clearInterval(timer); };
  }, []);
  async function turnOn() {setBusy(true); setError(''); try {
    // The engine reads this setting when it starts.
    const engine = (enabled: boolean) => api('/radius/run', 'POST', {engine: 'cfreeradius', enabled}), active = (await api('/radius')).cfreeradius?.active;
    if (active) await engine(false);
    try {await api('/radius/management-api', 'PUT', {enabled: true});} catch (e) {if (active) await engine(true); throw e;}
    await engine(true);
  } catch(e) {setError((e as Error).message);} finally {setBusy(false);}}
  async function read() {setBusy(true); setError(''); try {setData(await api('/radius/read/' + view));} catch(e) {setError((e as Error).message);} finally {setBusy(false);}}
  async function control(e: React.FormEvent<HTMLFormElement>) {e.preventDefault(); const fields = new FormData(e.currentTarget); setBusy(true); setError(''); try {
    const action = String(fields.get('action')); if (!window.confirm(`Send ${action} to this session on the selected NAS? This can change or disconnect its client connection.`)) return;
    const attribute = String(fields.get('attribute') || ''); const value = String(fields.get('value') || '');
    setOutcome(await api('/radius/sessions/' + encodeURIComponent(String(fields.get('session'))) + '/action', 'POST', {action, connection_token: fields.get('connection'), attrs: action === 'coa' && attribute ? {[attribute]: value} : {}}));
  } catch(e) {setError((e as Error).message);} finally {setBusy(false);}}
  return <><Card title="Accounting and RadSec"><p className="muted">Live CfreeRADIUS sessions and controller-originated RadSec tunnels refresh every five seconds. The console does not set up the RadSec listener on CfreeRADIUS: you add it by hand.</p>
    {!views && <Notice>Live sessions need CfreeRADIUS to be running with its live views turned on. This starts or restarts CfreeRADIUS; clients that are signing in at that moment try again.<br/><button className="primary" disabled={busy} onClick={turnOn}>{busy ? 'Starting…' : 'Turn on live views'}</button></Notice>}
    <p>TLS-ready tunnels: {readyConnections.length} / {connections.length}</p>
    {connections.map(c => <p key={c.connection_token}>{c.peer_ip} · {c.listener_name} · {c.ready_for_reverse_coa ? 'TLS ready for reverse CoA' : c.state_reason || 'Not ready'} · {c.last_status_server_secs_ago == null ? 'application watchdog unobserved' : `last Status-Server ${c.last_status_server_secs_ago}s ago`} · idle {c.last_activity_secs_ago}s / {c.idle_timeout_secs}s</p>)}
    <p>Active clients: {activeSessions.length}</p>
    {activeSessions.map(s => <p key={s.radacctid}>{s.callingstationid} · {s.username} · {s.calledstationid} · session {s.acctsessionid} · row {s.radacctid} · {s.radsec_connection_id ? 'accounting tunnel recorded' : 'route unverified'}</p>)}
    <div className="actions"><Field label="Live view"><select value={view} onChange={e => {setView(e.target.value); setData(null);}}>{[['accounting/sessions', 'Accounting sessions'], ['accounting/events', 'Accounting events'], ['accounting/auth-events', 'Authentication events'], ['radsec/connections', 'RadSec readiness'], ['stats/detail', 'Server statistics'], ['listeners', 'Listeners'], ['parity', 'Engine capabilities']].map(([id, label]) => <option key={id} value={id}>{label}</option>)}</select></Field><button className="primary" disabled={busy || !views} onClick={read}>Read live data</button></div><Fail message={error}/>{data && <Values value={data}/>}</Card>
    <Card title="Reverse CoA and Disconnect"><Notice>Select an active client and a ready controller tunnel. When accounting recorded a TLS connection, the selected tunnel must match it; authentication tunnel affinity is not yet verified. Older sessions need manual route verification. ACK, NAK and sent-with-no-reply remain distinct outcomes.</Notice><form onSubmit={control}><div className="form-grid"><Field label="Active client"><select name="session" required><option value="">Select a client</option>{activeSessions.map(s => <option key={s.radacctid} value={s.radacctid}>{s.callingstationid} · {s.username} · {s.calledstationid}</option>)}</select></Field>
      <Field label="Ready controller tunnel"><select name="connection" required><option value="">Select a ready tunnel</option>{readyConnections.map(c => <option key={c.connection_token} value={c.connection_token}>{c.peer_ip} · {c.listener_name} · {c.connection_token}</option>)}</select></Field><Field label="Action"><select name="action"><option value="disconnect">Disconnect</option><option value="coa">CoA</option></select></Field>
      <Field label="CoA change attribute"><select name="attribute">{['Filter-Id', 'Class', 'Tunnel-Type', 'Tunnel-Medium-Type', 'Tunnel-Private-Group-Id', 'Session-Timeout', 'Idle-Timeout'].map(a => <option key={a}>{a}</option>)}</select></Field><Field label="CoA value"><input name="value" maxLength={253}/></Field></div><button disabled={busy || !readyConnections.length || !activeSessions.length}>Send selected action</button></form>{outcome !== null && <Values value={outcome}/>}</Card></>;
}
const KINDS: Record<string, string> = {capture: 'Packet capture', profiler: 'Profiler', kismet: 'Kismet', scanner: 'Wi-Fi scan', diagnostic: 'Network check', 'lan-speed': 'Speed test', radius: 'RADIUS', spectrum: 'Spectrum', 'rf-test': 'RF test'};
function Results() {
  const [offset, setOffset] = useState(0), [filter, setFilter] = useState(''), [selectedRuns, setRuns] = useState<string[]>([]), [selectedFiles, setFiles] = useState<string[]>([]), [exportError, setExportError] = useState(''), [busy, setBusy] = useState(false);
  const {data, error, refresh} = useRemote('/results?limit=100&offset=' + offset);
  async function remove(file: Data) {
    if (typeof file.size === 'number' && !window.confirm(`Delete ${file.download_name || file.name}? It cannot be brought back.`)) return;
    setBusy(true); setExportError('');
    try {await api('/results/artifacts/' + file.id, 'DELETE'); setFiles(values => values.filter(v => v !== file.id)); await refresh();} catch(e) {setExportError((e as Error).message);} finally {setBusy(false);}
  }
  const toggle = (values: string[], id: string) => values.includes(id) ? values.filter(v => v !== id) : [...values, id];
  async function bundle() {setBusy(true); setExportError(''); try {
    const response = await request('/results/bundle', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({run_ids: selectedRuns, artifact_ids: selectedFiles})});
    const url = URL.createObjectURL(await response.blob()), link = document.createElement('a'); link.href = url; link.download = 'commander-investigation.zip'; link.click(); setTimeout(() => URL.revokeObjectURL(url), 1000);
  } catch(e) {setExportError((e as Error).message);} finally {setBusy(false);}}
  return <><Card title="Investigation history"><div className="actions"><Field label="Filter this page"><input type="search" value={filter} onChange={e => setFilter(e.target.value)} placeholder="Tool, interface or target"/></Field><a href={API + '/results/export'} className="text-link">Export JSON ↓</a>
    <button disabled={busy || (!selectedRuns.length && !selectedFiles.length)} onClick={bundle}>{busy ? 'Building investigation…' : `Download investigation ZIP (${selectedRuns.length + selectedFiles.length} selected)`}</button></div><Fail message={error || exportError}/>
    {waitingBytes(data?.runs) > 0 && <Notice><strong>A capture is waiting to be saved. </strong>The sensor lost its power while it recorded. The card is nearly full, so {bytes(waitingBytes(data?.runs))} are kept but not listed yet. Delete files you do not need below, then restart the sensor.</Notice>}
    {!data?.runs?.length && <p className="muted">Your completed tests and managed tool runs will appear here.</p>}
    {data?.runs?.filter((r: Data) => (KINDS[r.kind] + JSON.stringify(r)).toLowerCase().includes(filter.toLowerCase())).map((r: Data) => <article className="result-row investigation-row" key={r.id}><label className="grant-option"><input type="checkbox" aria-label={'Include ' + r.kind + ' run in investigation'} checked={selectedRuns.includes(r.id)} onChange={() => setRuns(toggle(selectedRuns, r.id))}/></label><div><strong>{KINDS[r.kind] || r.kind}{r.kind === 'diagnostic' && r.metadata.target ? ` · ${r.metadata.target}` : ''}</strong><p className="muted small">{new Date(r.created * 1000).toLocaleString()}{r.metadata.caller ? ' · ' + r.metadata.caller : ''}</p></div><Badge>{runState(r)}</Badge><details><summary>Settings and result</summary><Values value={r.metadata}/></details></article>)}</Card>
    <Card title="Files on this sensor">{!data?.artifacts?.length && <p className="muted">No files yet. A finished capture, scan or report appears here within half a minute. A capture that is stopped before its first packet leaves no file.</p>}{data?.artifacts?.filter((a: Data) => `${a.download_name || ''} ${a.name}`.toLowerCase().includes(filter.toLowerCase())).map((a: Data) => <div className="list-row" key={a.id}><label className="grant-option"><input type="checkbox" aria-label={'Include ' + (a.download_name || a.name)} checked={selectedFiles.includes(a.id)} onChange={() => setFiles(toggle(selectedFiles, a.id))}/></label><div><strong>{a.download_name || a.name}</strong><small>{KINDS[a.kind] || a.kind}{a.created ? ' · ' + new Date(a.created * 1000).toLocaleString() : ''} · {typeof a.size === 'number' ? bytes(a.size) : 'No longer on the sensor'}</small></div><div className="actions">{typeof a.size === 'number' && <a href={API + '/results/artifacts/' + a.id}>Download ↓</a>}<button disabled={busy} aria-label={(typeof a.size === 'number' ? 'Delete ' : 'Remove from list: ') + (a.download_name || a.name)} onClick={() => void remove(a)}>{typeof a.size === 'number' ? 'Delete' : 'Remove from list'}</button></div></div>)}</Card>
    <div className="actions"><button disabled={offset === 0} onClick={() => setOffset(Math.max(0, offset - 100))}>Previous</button><span>Page {offset / 100 + 1}</span><button disabled={offset + 100 >= Math.max(data?.total_runs || 0, data?.total_artifacts || 0)} onClick={() => setOffset(offset + 100)}>Next</button></div></>;
}
function HealthHistory() {
  const {data, error} = useRemote<Data[]>('/health/history', 15000);
  const rows = data || [], start = rows[0]?.created, end = rows[rows.length - 1]?.created;
  const groups: string[] = []; let segment: string[] = [];
  rows.forEach(row => {if (typeof row.cpu_usage_percent !== 'number') {if (segment.length) groups.push(segment.join(' ')); segment = []; return;}
    segment.push(`${5 + (row.created - start) / Math.max(1, end - start) * 490},${95 - Math.max(0, Math.min(100, row.cpu_usage_percent)) * .9}`);});
  if (segment.length) groups.push(segment.join(' '));
  return <Card title="Recent CPU history"><Fail message={error}/><p className="muted">Up to one hour of local samples. Unavailable or stale readings leave a gap. Advanced dashboards can remain off.</p>
    {rows.length > 1 ? <><svg viewBox="0 0 500 105" className="history-chart" role="img" aria-label="CPU use over recent time, from zero to one hundred percent">{[25, 50, 75].map(y => <line key={y} x1="5" x2="495" y1={y} y2={y} stroke="#234158"/>)}{groups.map((points, i) => <polyline key={i} points={points} fill="none" stroke="#53d4cc" strokeWidth="2"/>)}</svg><p className="small muted">{new Date(start * 1000).toLocaleTimeString()} → {new Date(end * 1000).toLocaleTimeString()} · CPU 0–100%</p></> : <Notice>History appears after the sensor has collected at least two samples.</Notice>}</Card>;
}
function Thermal({sample}: {sample?: Data}) {
  if (!sample) return <Notice>The thermal monitor has not provided a sample.</Notice>;
  return <><Badge kind={sample.stale ? 'warning' : 'good'}>{sample.stale ? 'Stale sample' : 'Current sample'}</Badge>
    {sample.sensors?.map((sensor: Data) => <div className="list-row" key={sensor.id}><div><strong>{sensor.label}</strong><small>{sensor.kind}</small></div><span>{sample.stale ? 'Stale' : typeof sensor.temperature_mc === 'number' ? (sensor.temperature_mc / 1000).toFixed(1) + ' °C' : 'Unavailable'}{sensor.alarm ? ' · Alarm' : ''}</span></div>)}
    {sample.fans?.map((fan: Data) => <div className="list-row" key={fan.id}><div><strong>{fan.label}</strong><small>{fan.mode} · PWM {fan.pwm ?? 'unavailable'} · Rotation {fan.rotation_verified ? 'verified' : 'unverified'}</small></div><Badge kind={fan.pwm_fault || fan.temperature_fault ? 'warning' : ''}>{fan.pwm_fault || fan.temperature_fault ? 'Fault reported' : 'No reported faults'}</Badge></div>)}
    <details><summary>Probe details and cooling states</summary><Values value={sample}/></details></>;
}
const NOT_REPORTED = 'Not reported by this drive';
function gb(value?: number | null) {return typeof value !== 'number' ? NOT_REPORTED : (value / 1e9).toFixed(value >= 1e11 ? 0 : 1) + ' GB';}
function StorageHealth({storage}: {storage?: Data | null}) {
  if (!storage) return <Card title="Storage health"><Notice>Storage health has not been sampled yet. It refreshes about once a minute.</Notice></Card>;
  return <Card title="Storage health"><p className="muted">Lifetime writes come from the filesystem since it was created. Daily rates need at least ten minutes of samples; across a reboot they are shown only when the clock was trusted both times. Values a drive does not report are not estimated.</p>
    {storage.drives?.map((d: Data) => <div key={d.name || d.model}>
      <div className="list-row"><div><strong>{d.kind || 'Drive'} · {[d.vendor, d.model].filter(Boolean).join(' ') || NOT_REPORTED}</strong><small>{gb(d.size_bytes)} capacity</small></div></div>
      <div className="list-row"><div><strong>Wear estimate</strong><small>{d.kind === 'eMMC' ? 'eMMC life estimate A / B and pre-EOL' : 'SMART'}</small></div>
        <span>{d.emmc ? `A ${d.emmc.life_time_a_text || NOT_REPORTED} · B ${d.emmc.life_time_b_text || NOT_REPORTED} · Pre-EOL ${d.emmc.pre_eol_text || NOT_REPORTED}`
          : typeof d.smart?.percentage_used === 'number' ? d.smart.percentage_used + '% used'
          : d.smart?.wear_attributes ? d.smart.wear_attributes.map((a: Data) => `${a.name || 'Attribute ' + a.id}: ${a.normalized} (vendor scale)`).join(' · ')
          : d.kind === 'USB' ? NOT_REPORTED + ' (USB drives are not queried)' : NOT_REPORTED}</span></div>
      {'write_speed' in d && (d.kind === 'SD card' || d.write_speed) && <div className="list-row"><div><strong>Write speed</strong><small>{d.label ? 'The card is marked ' + d.label.marks.join(', ') : 'No test: measured while the sensor writes anyway'}</small></div>
        <span>{d.write_speed ? `${d.write_speed.mb_per_second} MB/s over the last ${gb(d.write_speed.measured_mb * 1e6)}` : 'Known after the next update or long capture'}</span>{d.write_speed?.slow && <Badge kind="warning">Slow</Badge>}</div>}
      {d.write_speed?.slow && <Notice><strong>This {d.kind === 'SD card' ? 'card' : 'drive'} is slow. </strong>Long captures can lose packets, and updates take longer. {d.label?.promised_mb_s > d.write_speed.mb_per_second ? 'It does not reach what is printed on it: it may be worn out or a fake. ' : ''}Use a card marked U3 or V30 from a known brand.</Notice>}
      {d.partitions?.map((p: Data) => <div className="list-row" key={p.partition}><div><strong>{p.mount} · {p.partition} · {p.fstype}</strong>
        <small>{typeof p.errors_count === 'number' ? p.errors_count + ' filesystem errors' : 'Filesystem errors ' + NOT_REPORTED.toLowerCase()}{p.remounted_read_only ? ' · Remounted read-only after an error' : p.read_only ? ' · Read-only' : ''}</small></div>
        <span>{typeof p.lifetime_written_bytes === 'number' ? gb(p.lifetime_written_bytes) + ' written' : NOT_REPORTED}{typeof p.daily_written_bytes === 'number' ? ' · ' + gb(p.daily_written_bytes) + '/day' : typeof p.lifetime_written_bytes === 'number' ? ' · Measuring daily rate' : ''}{typeof p.daily_since_last_boot_bytes === 'number' ? ' · ' + gb(p.daily_since_last_boot_bytes) + '/day since last boot' : ''}</span>
        {p.remounted_read_only && <Badge kind="warning">Read-only</Badge>}</div>)}
    </div>)}</Card>;
}
// Grafana + Prometheus are an optional add-on on DATA, never part of the image.
// The card reads these fields unguarded, so a status without them ({}, an
// error or an older shape) hides the card rather than taking down the page.
function addonStatus(value: Data | null) {
  return value && typeof value.version === 'string' && typeof value.bytes === 'number' && typeof value.sha256 === 'string'
    && typeof value.filename === 'string' && typeof value.installed === 'boolean' && typeof value.active === 'boolean' ? value : null;
}
const text = (value: unknown) => typeof value === 'string' ? value : '';
function Dashboards() {
  const addon = useRemote('/monitoring/addon', 5000), d = addonStatus(addon.data);
  const [error, setError] = useState(''), [busy, setBusy] = useState(false), [wipe, setWipe] = useState(false);
  async function run(work: () => Promise<unknown>) {setBusy(true); setError(''); try {await work(); await addon.refresh();} catch(e) {setError((e as Error).message);} finally {setBusy(false);}}
  async function upload(file: File) {
    await run(() => request('/monitoring/addon/upload', {method: 'POST', body: file, headers: {Accept: 'application/json', 'Content-Type': 'application/octet-stream'}}));
  }
  if (!d) return null;
  const progress = d.progress && typeof d.progress === 'object' ? d.progress : null, installing = !!progress && ['starting', 'downloading', 'verifying'].includes(progress.state);
  return <Card title="Advanced dashboards">
    <p className="muted">Grafana and Prometheus are an optional add-on (version {d.version}, {bytes(d.bytes)}). It is kept on the data partition, survives image updates and runs only while enabled. Native device health works without it.</p>
    {d.restore_required === true && <Notice>Dashboards were removed from the base image. Install the add-on to restore them; your dashboard data was kept.</Notice>}
    <Fail message={error || addon.error || (progress?.state === 'failed' && !installing ? text(progress.error) : '')}/>
    {installing && <p className="muted" role="status">{progress.state === 'verifying' ? 'Verifying the add-on…' : `Downloading ${bytes(progress.received)} of ${bytes(progress.total)}`}</p>}
    {!d.installed && <><div className="actions"><button className="primary" disabled={busy || installing} onClick={() => run(() => api('/monitoring/addon/download', 'POST'))}>Install ({bytes(d.bytes)})</button></div>
      <Field label="No Internet on this sensor? Upload the add-on file"><input type="file" accept=".squashfs" disabled={busy || installing} onChange={e => {const file = e.target.files?.[0]; e.target.value = ''; if (file) void upload(file);}}/></Field>
      <small className="muted">File {d.filename}, SHA-256 {d.sha256.slice(0, 16)}…, from the sensor release downloads. Needs {bytes(d.space_required)} free on the data partition; {bytes(d.data_free)} is available.</small></>}
    {d.installed && <div className="actions">
      <button className="primary" disabled={busy} onClick={() => run(() => api('/monitoring/dashboards', 'PUT', {enabled: !d.active}))}>{d.active ? 'Disable dashboards' : 'Enable dashboards'}</button>
      {d.active && <a href="/tools/grafana/">Open Grafana →</a>}
      <button disabled={busy} onClick={() => {if (!wipe || window.confirm('Remove the dashboards and delete all their recorded data? The data cannot be brought back.')) void run(() => api('/monitoring/addon/remove', 'POST', {delete_data: wipe}));}}>Remove add-on</button>
      <label><input type="checkbox" checked={wipe} onChange={e => setWipe(e.target.checked)}/> Also delete dashboard data</label></div>}
  </Card>;
}
// The owner's changes to the root (packages, /etc, added files) are carried
// through every image update, or the update stops and says exactly why.
// wc_userlayer.status always carries a schema, even before the first record;
// without one the card is hidden, and every list it renders is checked first.
const records = (value: unknown): Data[] => Array.isArray(value) ? value.filter(item => item && typeof item === 'object') : [];
function UserLayer({decideAbove}: {decideAbove: boolean}) {
  const layer = useRemote('/system/user-layer', 30000), d = layer.data && typeof layer.data.schema === 'number' ? layer.data : null;
  const [error, setError] = useState(''), [busy, setBusy] = useState(false), [drop, setDrop] = useState<string[]>([]);
  if (!d) return null;
  const user = d.packages?.user, packages = user && typeof user === 'object' ? Object.keys(user) : [];
  const report = d.preflight && typeof d.preflight === 'object' ? d.preflight : null, blocked = report?.state === 'blocked';
  const conflicts = records(report?.conflicts).filter(c => typeof c.id === 'string'), notes = records(report?.notes);
  const dropped: unknown[] = Array.isArray(report?.dropped) ? report.dropped : [], missing = records(d.cache?.missing);
  async function save() {setBusy(true); setError(''); try {await api('/system/user-layer/choices', 'POST', {artifact_sha256: report?.artifact_sha256, drop}); await layer.refresh();} catch(e) {setError((e as Error).message);} finally {setBusy(false);}}
  return <Card title="Your changes across updates">
    <p className="muted">Packages you install, your edits under /etc and files you add are carried into every image update before the new image first starts. If something cannot be carried, the update does not proceed until you decide.</p>
    {text(d.rollback?.message) && <Notice>{d.rollback.message}</Notice>}
    <Fail message={error || layer.error || text(d.error)}/>
    <p>{packages.length ? `${packages.length} installed package${packages.length === 1 ? '' : 's'} carried: ${packages.join(', ')}` : 'No added packages.'}</p>
    {d.cache?.complete === false && <Notice>Not ready to carry: {missing.map(m => `${text(m.package)} (${text(m.reason)})`).join('; ')}</Notice>}
    {blocked && decideAbove && <Notice>Something here cannot come along to version {text(report.version)}. Decide about it under Software at the top of this page.</Notice>}
    {blocked && !decideAbove && <><h3>Update {text(report.version)} is held</h3>{conflicts.map(c => <label className="field" key={c.id}><span>{text(c.reason)}</span>
      <span><input type="checkbox" checked={drop.includes(c.id) || dropped.includes(c.id)} onChange={e => setDrop(e.target.checked ? [...drop, c.id] : drop.filter(x => x !== c.id))}/> Update anyway and drop {text(c.item)}</span></label>)}
      <div className="actions"><button className="primary" disabled={busy || !drop.length} onClick={save}>Save choices</button></div>
      <small className="muted">Then start the update again in the WLAN Commander app. Not choosing keeps the current image.</small></>}
    {notes.length > 0 && <details><summary>Update notes ({notes.length})</summary>{notes.map((n, i) => <p className="muted" key={i}>{text(n.item)}: {text(n.result)}</p>)}</details>}
  </Card>;
}
function Device({cap, health}: {cap: Data | null; health: Data | null}) {
  const c5 = useRemote('/c5', 5000);
  const [error, setError] = useState(''), [busy, setBusy] = useState(false), apps = useRemote<Data[]>('/apps');
  const cockpit = apps.data?.find(a => a.id === 'cockpit');
  const installButton = on('install_button'), SoftwareCard = installButton ? Software : SoftwareReport;
  async function administration() {setBusy(true); setError(''); try {await api('/apps/cockpit', 'PUT', {enabled: !cockpit?.active}); await apps.refresh();} catch(e) {setError((e as Error).message);} finally {setBusy(false);}}
  return <><SoftwareCard api={api} release={health?.release} hostname={health?.hostname}/><DeviceAccess api={api}/><C5Upgrade api={api} boards={c5.data?.boards || []}/>{on('wifi_page') && <WifiLink api={api}/>}<Card title="Keyboard and pointing devices"><a className="text-link" href="#/bluetooth">Bluetooth · pair or manage input devices →</a></Card><div className="metrics"><Metric label="System RAM" value={health ? bytes(health.memory?.MemTotal) : '—'} note="RAM usable by Linux; hardware reserves some memory"/><Metric label="Available memory" value={health ? bytes(health.memory?.MemAvailable) : '—'} note="Current available RAM"/><Metric label="Storage free" value={health ? bytes(health.disk?.free) : '—'} note="Captures, results and your settings"/><Metric label="CPU use" value={!health ? '—' : health?.thermal_monitor?.stale ? 'Stale' : typeof health?.thermal_monitor?.cpu_usage_percent === 'number' ? health.thermal_monitor.cpu_usage_percent.toFixed(1) + '%' : 'Unavailable'} note="From the sensor thermal monitor"/></div>
    <div className="grid"><Card title="Hardware and interfaces"><p className="muted">{[health?.hostname, cap ? boardName(cap.board) : 'Checking radios…'].filter(Boolean).join(' · ')}</p>{cap && !cap.radios?.length && <p>No Wi-Fi radio was found. Fit a supported Wi-Fi card or connect a USB adapter, then restart the sensor.</p>}{cap?.radios?.map((r: Data) => <div className="list-row" key={r.resource}><div><strong>{r.interfaces.join(', ') || r.resource}{r.driver ? ' · ' + r.driver : ''}</strong><small>{radioUses(r.modes)}</small></div><Badge>{r.verified ? 'Verified' : 'Unverified'}</Badge></div>)}</Card>
      <Card title="Temperature, cooling and power"><p className="muted">Telemetry comes from installed device probes. Unsupported readings are unavailable, not zero.</p><Thermal sample={health?.thermal_monitor}/></Card></div>
    <StorageHealth storage={health?.storage}/>
    <WiredPortCard api={api} health={health} optional/>
    <Card title="Memory and tool use"><p className="muted">Available memory includes cache Linux can reclaim; it is more useful than free memory alone. A 1 GB device has less headroom for concurrent tools. Use Grafana, Kismet and other heavier tools on demand; 2 GB or more is recommended for running several together. This is guidance, not a guarantee for every workload.</p></Card><HealthHistory/><Dashboards/><UserLayer decideAbove={installButton}/>
    {cockpit?.installed && <Card title="Advanced system administration"><Notice>Cockpit uses a separate system login. Privileged operations can change the sensor outside Commander’s managed radio and update workflows. Use Commander for ordinary tools and signed image updates.</Notice><div className="actions"><button disabled={busy || !cockpit?.installed} onClick={administration}>{cockpit?.active ? 'Disable Cockpit' : 'Enable Cockpit'}</button>{cockpit?.launch_url && <a href={cockpit.launch_url}>Open Cockpit →</a>}</div></Card>}
    <Card title="Tool credits and support"><p className="muted">WLAN Commander integrates work by the WLAN Pi community and other upstream projects. Bundled WLAN Pi tools retain their authorship and have limited Commander support.</p><AppLinks section="device"/><a href="https://wlancommander.com" target="_blank" rel="noopener noreferrer">Guides and supported hardware ↗</a><p className="small"><a href="/legacy">Previous console</a></p></Card></>;
}
function Console({signOut}: {signOut: () => void}) {
  const [route, setRoute] = useState(location.hash.slice(2).split('/')[0] || (panelMode ? 'touch' : 'dashboard')), [authError, setAuthError] = useState('');
  async function logout() {setAuthError(''); try {await api('/auth/session', 'DELETE'); csrf = null; signOut();} catch(e) {setAuthError('Sign out could not reach the sensor: ' + (e as Error).message);}}
  const cap = useRemote('/capabilities'), health = useRemote('/console'), features = useRemote('/features', 10000, true);
  const navigation = visiblePages(NAV, features.error ? [] : features.data?.enabled || []);
  useEffect(() => {const changed = () => {void features.refresh();}; window.addEventListener('wc-features-changed', changed); return () => window.removeEventListener('wc-features-changed', changed);}, [features.refresh]);
  useEffect(() => {const change = () => setRoute(location.hash.slice(2).split('/')[0] || (panelMode ? 'touch' : 'dashboard')); window.addEventListener('hashchange', change); return () => window.removeEventListener('hashchange', change);}, []);
  const page = route === 'bluetooth' ? ['bluetooth','Bluetooth','Keyboards, mice and touchpads'] : route === 'connection' && on('wifi_page') ? ['connection','Wi-Fi connection','The network you reach this sensor on'] : route === 'wired' ? ['wired','Wired','10G / Port health'] : route === 'touch' && panelMode ? ['touch','Touch tools',''] : route === 'services' ? ['services','Services',''] : navigation.find(p => p[0] === route) || NAV[0], active = page[0];
  // A new page starts at its top, with its place in the phone's menu in view and its name on the browser tab.
  const hostname = health.data?.hostname;
  useEffect(() => {window.scrollTo(0, 0); document.querySelector('.sidebar nav a.active')?.scrollIntoView({block: 'nearest', inline: 'center'});}, [active]);
  useEffect(() => {document.title = [page[1], hostname || 'WLAN Commander Sensor'].join(' · ');}, [active, hostname]);
  if (active === 'touch') return <><Fail message={authError || cap.error || health.error}/><PanelHome cap={cap.data} health={health.data} api={api}/></>;
  return <div className="shell"><button className="skip-link" onClick={() => document.getElementById('main')?.focus()}>Skip to the page</button><aside className="sidebar"><Brand/><p className="eyebrow sidebar-label">SENSOR CONSOLE</p><nav aria-label="Main navigation">{navigation.map(([id, label]) => <a href={'#/' + id} className={id === active ? 'active' : ''} aria-current={id === active ? 'page' : undefined} key={id}><Icon name={id}/>{label}</a>)}</nav>
    <div className="sidebar-footer"><a href="/guide/usb-setup">Setup guide ↗</a><a href="https://wlancommander.com/guides/" target="_blank" rel="noopener noreferrer">Help and guides ↗</a><button onClick={logout}>Sign out</button></div></aside>
    <main className="main" id="main" tabIndex={-1}>{panelMode && <PanelMenu active={active} pages={[...navigation,['wired','Wired'],['bluetooth','Bluetooth']]}/>}<header className="top"><div><p className="eyebrow">{health.data?.hostname || 'WLAN COMMANDER SENSOR'}</p><h1>{page[1]}</h1><p className="muted">{page[2]}</p></div><div className="top-actions"><Badge kind={health.error || cap.error ? 'warning' : health.data ? 'good' : ''}>{health.error || cap.error ? 'Connection interrupted' : health.data ? 'Sensor connected' : 'Connecting…'}</Badge><button onClick={logout}>Sign out</button></div></header>
    {on('wifi_page') && <WifiChange api={api}/>}<Fail message={authError || cap.error || health.error}/><StorageNotice health={health.data} stale={!!health.error || !health.data}/><MemoryNotice health={health.data} stale={!!health.error || !health.data}/>{!!cap.data?.jobs?.length && <div className="job-bar" role="status"><strong>Active on this sensor</strong>{cap.data.jobs.map((j: Data, i: number) => <span key={i}>{jobText(j, cap.data?.radios)}</span>)}</div>}
    {active === 'dashboard' && <Dashboard cap={cap.data} health={health.data}/>}{active === 'wifi' && <Wifi cap={cap.data} refresh={cap.refresh}/>}{active === 'capture' && <Wifi cap={cap.data} refresh={cap.refresh} capture/>}{active === 'rf-test' && <RFTests/>}{active === 'network' && <Network/>}{active === 'services' && <Servers/>}{active === 'spectrum' && <Spectrum/>}{active === 'radius' && <RadiusToolkit api={api} request={request} accounting={<Accounting/>}/>}{active === 'results' && <Results/>}{active === 'device' && <><Device cap={cap.data} health={health.data}/><ClockSettings api={api}/><DisplaySettings api={api}/></>}
    {active === 'wired' && <WiredPortCard api={api} health={health.data}/>}
    {active === 'bluetooth' && <Bluetooth api={api}/>}
    {active === 'connection' && <WifiConnection api={api}/>}
    {active === 'integrations' && <Integrations api={api} cap={cap.data}/>}{active === 'security' && <><DevicePassword api={api}/><Security api={api}/></>}
    <footer className="footer">WLAN Commander Sensor · Local tools, shared controls, your data.</footer></main></div>;
}
function App() {
  const [initialCode, setInitialCode] = useState(() => takeSetupCode(window.location, window.history));
  const [mode, setMode] = useState<'loading' | 'setup' | 'login' | 'console' | 'offline'>('loading'), [notice, setNotice] = useState('');
  const shown = useRef(mode), ended = useRef(false); shown.current = mode;
  const check = useCallback(async (why = '') => {
    try {
      if ((await api('/setup/state')).setup_required) {setNotice(why); setMode('setup'); return;}
      setInitialCode(null);
      try {signedIn(await api('/auth/session')); setNotice(''); setMode('console');} catch {setNotice(why || signInText()); setMode('login');}
    } catch {setMode('offline');}
  }, []);
  useEffect(() => {const expired = (event: Event) => {if (shown.current !== 'console') return; csrf = null; ended.current = true; setNotice((event as CustomEvent<string>).detail || signInText() || 'You were signed out: the sensor restarted, or this session ended. Sign in to carry on.'); setMode('login');};
    // The restart into a new version ends every session, and brings the program of that version.
    const away = () => {if (shown.current === 'console') {ended.current = true; setMode('offline');}};
    window.addEventListener('wc-session-expired', expired); window.addEventListener('wc-sensor-restarting', away); void check();
    return () => {window.removeEventListener('wc-session-expired', expired); window.removeEventListener('wc-sensor-restarting', away);};}, [check]);
  // A sensor that is starting, or back in reach, opens by itself.
  useEffect(() => {if (mode !== 'offline') return; const timer = setInterval(() => void check(), 5000); return () => clearInterval(timer);}, [mode, check]);
  if (mode === 'loading') return <main className="auth"><p>Connecting to your sensor…</p></main>;
  const restart = mode === 'offline' ? restartExpected() : null;
  if (restart) return <main className="auth"><section className="auth-panel"><Brand/><RestartWait restart={restart}/><button onClick={() => void check()}>Try now</button></section></main>;
  if (mode === 'offline') return <main className="auth"><section className="auth-panel"><Brand/><h1>Waiting for the sensor</h1><p role="status">It does not answer. If it was just switched on, give it a minute or two: this page opens by itself. Otherwise check its power and your USB or network connection.</p><button onClick={() => void check()}>Try now</button></section></main>;
  return mode === 'console' ? <Console signOut={() => {setNotice(''); setMode('login');}}/> : <Auth key={mode} setup={mode === 'setup'} initialCode={initialCode} notice={notice} recheck={why => void check(why)} complete={async () => {
    // The sensor may have been updated while this page was open: carry on with the page it serves now, at the same place.
    if (restartExpected()) location.hash = '/device';      // where it says how the update ended
    if (ended.current || await outdated()) location.reload(); else {setInitialCode(null); setNotice(''); setMode('console');}
  }}/>;
}
createRoot(document.getElementById('root')!).render(<App/>);
