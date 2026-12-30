import React, {useCallback, useEffect, useRef, useState} from 'react';
import {beforeJoin, betterWay, CABLES, changeText, channelRules, joinable, joinProblem, LONGEST, needsNetwork, networkLine, signalText, way} from './wifi-text';

type Data = Record<string, any>;
type Call = (path: string, method?: string, body?: unknown) => Promise<any>;
const ROOT = '/device/wifi', CHANGED = 'wc-wifi-changed', RECENT = 600;

/** The sensor's Wi-Fi state, read again after `pace(state)` seconds; 0 stops. A change made here is seen at once. */
function useWifi(api: Call, pace: (value: Data | null) => number) {
  const [data, setData] = useState<Data | null>(null), [error, setError] = useState('');
  const [turn, setTurn] = useState(0), rhythm = useRef(pace), last = useRef<Data | null>(null);
  rhythm.current = pace;
  useEffect(() => {
    let live = true, timer: ReturnType<typeof setTimeout>;
    async function read() {
      try {const value = await api(ROOT); if (!live) return; last.current = value; setData(value); setError('');}
      catch (e) {if (!live) return; setError((e as Error).message);}
      const seconds = rhythm.current(last.current);
      if (seconds) timer = setTimeout(read, seconds * 1000);
    }
    void read();
    return () => {live = false; clearTimeout(timer);};
  }, [api, turn]);
  useEffect(() => {const again = () => setTurn(n => n + 1); window.addEventListener(CHANGED, again); return () => window.removeEventListener(CHANGED, again);}, []);
  return {data, error};
}
const tell = () => window.dispatchEvent(new Event(CHANGED));

/** On every page: a change of network under way, and the answer that makes the sensor keep it. */
export function WifiChange({api}: {api: Call}) {
  const {data, error} = useWifi(api, value => value?.change?.under_way ? 2 : value?.supported ? 15 : value ? 0 : 30);
  const [closed, setClosed] = useState(''), [failure, setFailure] = useState(''), answered = useRef('');
  const change = data?.change;
  const answer = useCallback(async (id: string, action: 'keep' | 'back') => {
    setFailure('');
    try {await api(`${ROOT}/${action}`, 'POST', {change: id});} catch (e) {answered.current = ''; setFailure((e as Error).message);}
    tell();
  }, [api]);
  useEffect(() => {
    // This page is signed in and has just heard from the sensor on its new network: that is the proof it waits for.
    if (error || change?.state !== 'joined' || change.confirm !== 'auto' || answered.current === change.id) return;
    answered.current = change.id; void answer(change.id, 'keep');
  }, [change, error, answer]);
  if (!data?.supported) return null;
  const finished = change && !change.under_way;
  const told = finished && (closed === change.id || change.ended_seconds > RECENT) ? null : changeText(change, !error, data.address);
  if (!told) return needsNetwork(data) && location.hash !== '#/connection'
    ? <p className="notice">This sensor is not on a Wi-Fi network yet. <a href="#/connection">Choose one →</a></p> : null;
  return <section className={'notice wifi-change ' + (error && change.under_way ? 'away' : told.tone)} role={told.tone === 'bad' ? 'alert' : 'status'}>
    <strong>{told.title}</strong><p>{told.text}</p>
    {told.steps && <ol>{told.steps.map(step => <li key={step}>{step}</li>)}</ol>}
    {failure && <p>{failure}</p>}
    <div className="actions">
      {told.tone === 'ask' && <button className="primary" onClick={() => void answer(change.id, 'keep')}>Keep this network</button>}
      {change.under_way && !error && change.state !== 'returning' && <button onClick={() => void answer(change.id, 'back')}>{change.previous ? 'Go back now' : 'Stop'}</button>}
      {finished && <button onClick={() => setClosed(change.id)}>OK</button>}</div>
  </section>;
}

/** On the Device page, for a sensor that is managed over Wi-Fi. */
export function WifiLink({api}: {api: Call}) {
  const {data} = useWifi(api, () => 0);
  if (!data?.supported) return null;
  return <section className="card"><h2>Wi-Fi connection</h2><p className="muted">{data.link?.state === 'connected' ? `This sensor is on “${data.link.name}”.` : 'This sensor is not connected to a Wi-Fi network.'}</p>
    <a className="text-link" href="#/connection">See or change the network →</a></section>;
}

function Now({data, forget, busy}: {data: Data; forget: () => void; busy: boolean}) {
  const link = data.link, connected = link?.state === 'connected', cable = CABLES.includes(data.arrived);
  return <section className="card"><h2>Now</h2>
    <div className="list-row"><div><strong>{connected ? link.name : data.saved ? data.saved.name : 'No Wi-Fi network'}</strong>
      <small>{connected ? [link.protection || 'Open: no password', signalText(link.signal_dbm), `${link.band} GHz`].filter(Boolean).join(' · ')
        : !data.radio ? 'The sensor’s own Wi-Fi radio does not answer. If this stays, restart the sensor.'
        : data.saved ? 'Saved, but not connected. The sensor keeps looking for it.' : 'Choose one below.'}</small></div>
      {connected && <span className="badge good">Connected</span>}</div>
    {(data.connections || []).map((c: Data) => <div className="list-row" key={c.kind}><span>Address on {way(c.kind)}</span><small>{c.address}{c.kind === data.arrived ? ' · you are using this one' : ''}</small></div>)}
    <div className="list-row"><span>Name on every network</span><small>{data.address}</small></div>
    {data.saved && <><div className="actions"><button disabled={busy || !cable} onClick={() => {if (window.confirm(`Forget “${data.saved.name}”? The sensor leaves it, and its password is deleted.`)) forget();}}>Forget this network</button></div>
      {!cable && <small className="muted">You are using this network now. Join another one below, or connect the USB cable to forget it.</small>}</>}
  </section>;
}

function JoinForm({api, data, network, done}: {api: Call; data: Data; network: Data | null; done: () => void}) {
  const [name, setName] = useState(''), [password, setPassword] = useState(''), [visible, setVisible] = useState(false), [busy, setBusy] = useState(false), [error, setError] = useState('');
  const form = useRef<HTMLFormElement>(null), title = network ? network.name : name.trim() ? name : 'the network', open = network?.kind === 'open';
  useEffect(() => {form.current?.scrollIntoView({block: 'nearest'}); form.current?.querySelector('input')?.focus({preventScroll: true});}, []);
  async function join(event: React.FormEvent) {
    event.preventDefault();
    const problem = joinProblem(network ? null : name, password) || (network && !open && !password ? 'Type the password of this network.' : '');
    if (problem) {setError(problem); return;}
    setBusy(true); setError('');
    try {await api(`${ROOT}/join`, 'POST', {...(network ? {network: network.id} : {name}), ...(password ? {password} : {})}); setPassword(''); tell(); window.scrollTo(0, 0); done();}
    catch (e) {setError((e as Error).message); setBusy(false);}
  }
  const better = betterWay(data);
  return <form className="wifi-join" ref={form} onSubmit={join}><h3>{network ? `Join “${network.name}”` : 'Join a hidden network'}</h3>
    {!network && <label className="field"><span>Name, exactly as it is written: capital letters and spaces count</span><input value={name} onChange={e => setName(e.target.value)} autoComplete="off" autoCapitalize="none" spellCheck={false}/></label>}
    {!open && <div className="actions"><label className="field"><span>Password{network ? '' : ' (leave empty for an open network)'}</span><input type={visible ? 'text' : 'password'} data-wc-secret="true" value={password} onChange={e => setPassword(e.target.value)} autoComplete="off" autoCapitalize="none" spellCheck={false}/></label>
      <button type="button" aria-label={visible ? 'Hide' : 'Show'} onClick={() => setVisible(!visible)}>{visible ? 'Hide' : 'Show'}</button></div>}
    {(open || (!network && !password)) && network?.protection !== 'Encrypted' && <p className="notice"><strong>An open network protects nothing. </strong>Everybody near it can join and can try to open this sensor. What you do in this console stays encrypted, and your sensor password still protects it. Other traffic of the sensor can be read by others. Better: a network with a password.</p>}
    {better && <p className="notice"><strong>There is an easier way. </strong>{better.before} <a href={better.url}>{better.url}</a> {better.after}</p>}
    {!!data.jobs?.length && data.link?.state === 'connected' && <p className="notice"><strong>In use now: </strong>{data.jobs.join(', ')}. A capture or scan that somebody runs or watches over this Wi-Fi network stops when the sensor leaves it. Finish it first.</p>}
    <h4>What happens when you press Join</h4><ol>{beforeJoin(data, title).map(line => <li key={line}>{line}</li>)}</ol>
    {error && <p className="error" role="alert">{error}</p>}
    <div className="actions"><button className="primary" disabled={busy}>{busy ? 'Starting…' : 'Join'}</button><button type="button" disabled={busy} onClick={done}>Cancel</button></div></form>;
}

export function WifiConnection({api}: {api: Call}) {
  const {data, error} = useWifi(api, value => value?.supported === false ? 0 : value?.change?.under_way ? 2 : 5);
  const [found, setFound] = useState<Data | null>(null), [looking, setLooking] = useState(false), [failure, setFailure] = useState(''), [chosen, setChosen] = useState<Data | null>(null), [typing, setTyping] = useState(false), [busy, setBusy] = useState(false);
  const alive = useRef(true), asked = useRef(false), changing = !!data?.change?.under_way;
  const scan = useCallback(async () => {
    setLooking(true); setFailure('');
    try {const value = await api(`${ROOT}/scan`, 'POST'); if (alive.current) setFound(value);} catch (e) {if (alive.current) setFailure((e as Error).message);}
    finally {if (alive.current) setLooking(false);}
  }, [api]);
  useEffect(() => {alive.current = true; return () => {alive.current = false;};}, []);
  useEffect(() => {if (data?.radio && !changing && !asked.current) {asked.current = true; void scan();}}, [data?.radio, changing, scan]);
  async function forget() {
    setBusy(true); setFailure('');
    try {await api(`${ROOT}/network`, 'DELETE'); tell();} catch (e) {setFailure((e as Error).message);} finally {setBusy(false);}
  }
  if (!data) return <section className="card"><h2>Wi-Fi connection</h2>{error ? <p className="error" role="alert">{error}</p> : <p className="muted">Asking the sensor…</p>}</section>;
  if (!data.supported) return <section className="card"><h2>Wi-Fi connection</h2><p>You reach this sensor over a cable: Ethernet or USB. Its Wi-Fi radios are for measuring, so none of them is used for the connection to you.</p>
    {(data.connections || []).map((c: Data) => <div className="list-row" key={c.kind}><span>Address on {way(c.kind)}</span><small>{c.address}</small></div>)}</section>;
  const close = () => {setChosen(null); setTyping(false);};
  const networks: Data[] = found?.networks || [];
  return <>{error && !changing && <p className="error" role="alert">{error}</p>}{!(error && changing) && <Now data={data} forget={() => void forget()} busy={busy || changing}/>}
    <section className="card"><h2>Change the network</h2>{failure && <p className="error" role="alert">{failure}</p>}
      {changing ? <p className="muted">The sensor is changing its network. You see how it goes at the top of this page.</p>
        : chosen || typing ? <JoinForm key={chosen?.id || 'hidden'} api={api} data={data} network={chosen} done={close}/> : <>
          <div className="actions"><button disabled={looking || !data.radio} onClick={() => void scan()}>{looking ? 'Looking for networks…' : 'Look again'}</button><button disabled={!data.radio} onClick={() => setTyping(true)}>Hidden network…</button></div>
          {networks.map(n => <div className="list-row" key={n.id + n.kind}><div><strong>{n.name}</strong><small>{networkLine(n)}</small></div>
            {n.connected && <span className="badge good">Connected</span>}{joinable(n) && <button aria-label={`Choose ${n.name}`} onClick={() => setChosen(n)}>Choose</button>}</div>)}
          {found && !looking && !networks.length && <p className="muted">No network with a name is in range.</p>}
          <p className="small muted">{found?.hidden ? `${found.hidden === 1 ? 'One network in range does' : `${found.hidden} networks in range do`} not show a name; use “Hidden network…” to join ${found.hidden === 1 ? 'it' : 'one'}. ` : ''}Only networks that the sensor’s own radio can use are listed. {channelRules(data.country)}</p></>}
    </section>
    <section className="card"><h2>If you cannot find the sensor any more</h2><ol>
      <li>Wait {LONGEST}. A change that did not work is undone by itself.</li>
      <li>Connect your phone or computer to the same Wi-Fi network as the sensor, then open {data.address}. No answer? Look for the name in your router’s list of devices, and open the address shown there with https:// in front.</li>
      <li>Connect the sensor’s USB port to a computer or phone and open https://198.18.42.1/. That works without any network.</li>
      <li>Switch the sensor off and put its card in a computer. On the drive CONFIGFS, save a text file named wc-wifi.txt with these three lines, then start the sensor with the card in it:<pre className="output">{'WLAN Commander Wi-Fi\nSSID: name of the network\nPassphrase: its password'}</pre>For an open network, leave out the last line.</li></ol></section></>;
}
