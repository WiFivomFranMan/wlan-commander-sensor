import React, {useCallback, useEffect, useRef, useState} from 'react';
import {missed, sentence} from './problems';
import {passwordProblem} from './setup';
import {label} from './values';
import {checking, checkProblem, expectRestart, LINES, nextStep, outcome, reasons, Restart, restartExpected, returnedText, situation, Step, underWay, waitingText} from './updates';

type Data = Record<string, any>;
type Call = (path: string, method?: string, body?: unknown) => Promise<any>;

/** The version, and the whole way of an update: look, prepare, ask, restart, and how it ended. */
export function Software({api, release, hostname}: {api: Call; release?: Data | null; hostname?: string}) {
  const [update, setUpdate] = useState<Data | null>(null), [error, setError] = useState(''), [sending, setSending] = useState(false);
  const [asking, setAsking] = useState(''), [kept, setKept] = useState(''), [behind, setBehind] = useState<string[] | null>(null);
  const ticket = useRef(0), misses = useRef(0), question = useRef<HTMLHeadingElement>(null);
  const received = useCallback((value: Data) => {
    const restarts = value.reason_kind !== 'no_restart' && (value.state === 'installing' || value.trial), known = restartExpected();
    if (restarts && !known) expectRestart({version: String(value.state === 'installing' ? value.latest : value.installed), from: value.state === 'installing' ? value.installed || '' : '', at: Date.now(), host: hostname});
    // The way back can wait for hours, so its restart counts from the last time the sensor was seen.
    // While it waits for something of the owner's to stop, no restart is due yet either.
    if (value.trial && value.going_back) expectRestart({from: '', host: hostname, ...known, version: String(value.going_back), at: Date.now(), back: true, seen: value.jobs?.length ? Date.now() : undefined});
    const now = restartExpected();
    if (checking(value, now)) expectRestart({...now!, seen: Date.now()});
    const end = outcome(value, known);
    if (end) {expectRestart(null); if (end === 'kept') setKept(value.installed);}
    setUpdate(value);
  }, [hostname]);
  const fast = underWay(update) || update?.state === 'downloading';
  useEffect(() => {
    let live = true;
    const read = () => {const mine = ticket.current; return api('/system/update').then(v => {if (live && mine === ticket.current) {misses.current = 0; received(v); setError('');}}).catch(e => {if (live && mine === ticket.current && missed(misses, e)) setError(e.message);});};
    void read(); const timer = setInterval(read, fast ? 3000 : 15000);
    return () => {live = false; clearInterval(timer);};
  }, [api, fast, received]);
  async function send(step: Step | 'preflight', version?: string, before?: () => Promise<unknown>) {
    ticket.current++; setSending(true); setError(''); setKept('');
    if (step === 'install') expectRestart({version: version!, from: update?.installed || '', at: Date.now(), host: hostname});
    try {await before?.(); received(await api('/system/update/' + step, 'POST', version ? {version} : {}));}
    // Refused, so nothing restarts. Without any answer nobody knows, and the page finds out.
    catch (e) {if (step === 'install' && (e as {status?: number}).status) expectRestart(null); setError((e as Error).message);}
    finally {ticket.current++; setSending(false);}
  }
  async function follow(line: string) {
    ticket.current++; setSending(true); setError(''); setKept(''); setAsking('');
    try {received(await api('/system/update/line', 'POST', {line}));}
    catch (e) {setError((e as Error).message);}
    finally {ticket.current++; setSending(false);}
  }
  const now = situation(update), next = nextStep(update), step = update?.step, held = underWay(update) || next?.step !== 'prepare' ? null : update?.held;
  const checked = step?.name === 'preflight' && !step.running && !step.kind && !!asking && step.version === asking && update?.prepared === asking && !underWay(update);
  const found = now.problem ? reasons(step?.checks, step?.kind === 'jobs_running' ? update?.jobs : []) : [], conflicts: Data[] = held?.conflicts || [], left = behind || held?.dropped || [];
  useEffect(() => {if (checked) question.current?.focus();}, [checked]);
  useEffect(() => {setBehind(null);}, [held?.artifact_sha256]);
  function press() {
    if (!next) return;
    if (next.step === 'install') {setAsking(update!.prepared); void send('preflight', update!.prepared);} else {setAsking(''); void send(next.step, next.version);}
  }
  const finished = kept && kept === update?.installed, returned = !underWay(update) && update?.reason_kind !== 'trial_returned' ? returnedText(update?.last_update) : '';
  return <section className="card software"><h2>Software</h2>
    <p><strong>Version {release?.WC_VERSION || update?.installed || 'unknown'}</strong>{release?.WC_CHANNEL ? ` · ${release.WC_CHANNEL}` : ''}</p>
    {error && <p className="error" role="alert">{error}</p>}
    {update && !checked && <div role="status" className={now.warning && !finished ? 'notice' : undefined}>{finished ? <p><strong>The update is finished</strong><br/>This sensor now runs version {kept}, and the new version passed its checks.</p> : <p><strong>{now.title}</strong><br/>{now.text}</p>}
      {update.state === 'downloading' && update.progress?.total > 0 && <progress aria-label="Download" max={update.progress.total} value={update.progress.done}/>}
      {!!found.length && <ul>{found.map(one => <li key={one.what}><strong>{one.what}</strong> {one.todo}</li>)}</ul>}</div>}
    {returned && <p className="notice">{returned}</p>}
    {checkProblem(update) && <p className="muted">{checkProblem(update)}</p>}
    {!!conflicts.length && <fieldset><legend>What version {held.version} cannot take along</legend>
      {conflicts.map(c => <p key={c.id}><label><input type="checkbox" checked={left.includes(c.id)} disabled={sending} onChange={e => setBehind(e.target.checked ? [...left, c.id] : left.filter((x: string) => x !== c.id))}/> Leave {c.item} behind</label><br/><small className="muted">{sentence(String(c.reason || '')).replace(/\.?$/, '.')}{c.choices?.includes('upload') ? ' The upload is under Dashboards on this page.' : ''}</small></p>)}
      <p className="small muted">What you leave behind stays in the version you run now and is not in the new one. Nothing changes until you install. If you removed or repaired it yourself, prepare the update again.</p>
      <div className="actions"><button className="primary" disabled={sending || conflicts.some(c => !left.includes(c.id))} onClick={() => void send('prepare', undefined, () => api('/system/user-layer/choices', 'POST', {artifact_sha256: held.artifact_sha256, drop: left}))}>Prepare {held.version} without {conflicts.length === 1 ? 'it' : 'them'}</button></div></fieldset>}
    {checked && <div className="notice" role="group" aria-labelledby="install-question"><h3 id="install-question" tabIndex={-1} ref={question}>Install version {asking} and restart now?</h3>
      <ul><li>The sensor restarts and then checks the new version. You can use it again after 2 to 5 minutes, and you sign in again.</li><li>Stop captures, scans and tests first. Whatever this sensor serves, such as a hotspot, RADIUS or iperf3, is away for that time.</li>
        <li>Leave it switched on, with its power connected.</li><li>Your files, settings and captures stay. If the new version does not start or fails a check, the sensor goes back to version {update?.installed} by itself.</li></ul>
      <div className="actions"><button className="primary" disabled={sending} onClick={() => {void send('install', asking); setAsking('');}}>Restart and install {asking}</button><button disabled={sending} onClick={() => setAsking('')}>Not now</button></div></div>}
    {next && !checked && <div className="actions"><button className={next.step === 'check' || conflicts.length ? undefined : 'primary'} disabled={sending} onClick={press}>{sending ? 'One moment…' : next.label}</button>
      {next.step !== 'check' && <button disabled={sending} onClick={() => {setAsking(''); void send('check');}}>Check for updates</button>}</div>}
    {next?.step === 'prepare' && !!update?.jobs?.length && <p className="small muted">Running now: {update.jobs.join(', ')}. Stop it before you prepare the update.</p>}
    {update?.checked_at_ms ? <p className="small muted">{update.state === 'failed' && update.origin === 'check' ? 'Last tried' : 'Last checked'} {new Date(update.checked_at_ms).toLocaleString()}</p> : null}
    {update?.line && !checked && <LineChoice line={update.line} disabled={sending || underWay(update)} choose={line => void follow(line)}/>}
    {release && <details><summary>About this software</summary>{Object.entries(release).map(([key, value]) => <div className="list-row" key={key}><span>{label(key)}</span><small>{String(value)}</small></div>)}</details>}
  </section>;
}

/** Stable or Beta. Choosing installs nothing. */
export function LineChoice({line, disabled, choose}: {line: string; disabled: boolean; choose: (line: string) => void}) {
  return <fieldset><legend>Which versions this sensor gets</legend>
    {LINES.map(one => <p key={one.line}><label><input type="radio" name="update-line" checked={line === one.line} disabled={disabled} onChange={() => choose(one.line)}/> {one.name}</label><br/><small className="muted">{one.text}</small></p>)}
    <p className="small muted">Choosing installs nothing. From Beta back to Stable, this sensor keeps its version until a newer stable one is out.</p></fieldset>;
}

/** In place of every page while the sensor restarts into a new version. The page behind it asks again every few seconds. */
export function RestartWait({restart}: {restart: Restart}) {
  const [now, setNow] = useState(Date.now());
  useEffect(() => {const timer = setInterval(() => setNow(Date.now()), 5000); return () => clearInterval(timer);}, []);
  const wait = waitingText(restart, now), named = restart.host ? `https://${restart.host.toLowerCase()}.local/` : '';
  return <><h1>{wait.title}</h1><p role="status">{wait.text}</p>{wait.late && <p className="muted">Is it on, but this page does not notice? Its address may have changed, or the browser wants you to accept its certificate again. Open it in a new tab: <a href="/" target="_blank" rel="noopener">this address</a>{named && !named.includes(location.hostname) ? <> or <a href={named} target="_blank" rel="noopener">{named}</a></> : ''}. The sensor’s screen and your router show its address too.</p>}</>;
}

export function DevicePassword({api}: {api: Call}) {
  const [error, setError] = useState(''), [busy, setBusy] = useState(false);
  async function change(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault(); setError('');
    const fields = new FormData(event.currentTarget), password = String(fields.get('new_password') || '');
    const problem = passwordProblem(password, String(fields.get('confirm') || ''));
    if (problem) {setError(problem); return;}
    setBusy(true);
    try {
      await api('/auth/password', 'POST', {current_password: fields.get('current_password'), new_password: password});
      window.dispatchEvent(new CustomEvent('wc-session-expired', {detail: 'The password was changed. Sign in with the new one; the WLAN Commander app needs it too.'}));
    } catch (e) {setError((e as Error).message); setBusy(false);}
  }
  return <section className="card"><h2>Device password</h2><p className="muted">One password protects this console, SSH and the WLAN Commander app’s connection. Changing it signs out every browser and app.</p>
    {error && <p className="error" role="alert">{error}</p>}
    <form onSubmit={change}><input type="hidden" name="username" value="wlanpi" autoComplete="username"/><div className="form-grid">
      <label className="field"><span>Current password</span><input type="password" name="current_password" data-wc-secret="true" required maxLength={128} autoComplete="current-password"/></label>
      <label className="field"><span>New password · 8 characters minimum</span><input type="password" name="new_password" data-wc-secret="true" required maxLength={128} autoComplete="new-password"/></label>
      <label className="field"><span>Confirm new password</span><input type="password" name="confirm" data-wc-secret="true" required maxLength={128} autoComplete="new-password"/></label></div>
      <button disabled={busy}>{busy ? 'Changing…' : 'Change password'}</button></form>
  </section>;
}
