import React, {useEffect, useState} from 'react';
import './panel.css';
import {WiredTouchTile} from './wired';
import {worthRetrying} from './problems';
declare global {interface Window {__WC_PANEL?: boolean}}
export const panelMode = window.__WC_PANEL === true || new URLSearchParams(location.search).get('panel') === '1';
if (panelMode) document.documentElement.dataset.wcPanel = 'true';
type Data = Record<string, any>;
type Call = (path: string, method?: string, body?: unknown) => Promise<any>;
const tiles = [['wifi','Wi-Fi','Scan / profiler'],['capture','Capture','Record traffic'],['network','Network tests','Ping / DNS / trace'],['services','Services','iPerf3 / xfr'],['results','Results','Saved work'],['device','Device','Bluetooth / settings']];
export function PanelHome({cap, health, api}: {cap: Data | null; health: Data | null; api?: Call}) {
  return <section className="panel-home"><header><strong>WLAN Commander</strong><a href="#/dashboard">Full Console</a></header>
    <nav aria-label="Touch tools">{tiles.map(([route,title,note]) => <a key={route} href={'#/'+route}><strong>{title}</strong><small>{note}</small></a>)}</nav>
    <WiredTouchTile api={api} health={health}/>
    <p role="status">{cap ? `${cap.radios?.length || 0} radios · ${cap.jobs?.length || 0} active jobs` : 'Checking sensor…'}{health?.hostname ? ` · ${health.hostname}` : ''}</p></section>;
}
export function PanelMenu({active, pages}: {active: string; pages: string[][]}) {
  return <div className="panel-page-menu"><label>Page <select aria-label="Console page" value={active} onChange={e => {location.hash='/'+e.target.value;}}>
    <option value="touch">Touch tools</option>{pages.map(([id,label]) => <option value={id} key={id}>{label}</option>)}<option value="services">Services</option>
    </select></label></div>;
}
export function DisplaySettings({api}: {api: Call}) {
  const [data,setData]=useState<Data | null>(null),[error,setError]=useState(''),[busy,setBusy]=useState(false);
  useEffect(()=>{let again: ReturnType<typeof setTimeout> | undefined,live=true;
    const read=()=>api('/device/display').then(v=>{if(live){setData(v);setError('');}}).catch(e=>{if(!live)return;setError(e.message);if(worthRetrying(e))again=setTimeout(read,5000);});
    void read();return()=>{live=false;clearTimeout(again);};},[api]);
  async function save(enabled: boolean, orientation: number, refresh_hz = data?.refresh_hz ?? 30, brightness = data?.brightness) {
    setBusy(true);setError('');try {setData(await api('/device/display','PUT',{enabled,profile:data?.profile || 'cuqi-mhs35',orientation,refresh_hz,...(brightness == null ? {} : {brightness})}));}catch(e){setError((e as Error).message);}finally{setBusy(false);}
  }
  if (data && !data.supported && !data.enabled) return null;    // nothing to set on a board without this panel
  return <section className="card"><h2>Touch display</h2><p>{data?.profile === 'gl-be10000-st7789p3-cst3530' ? 'Built-in Slate 7 Pro touchscreen.' : 'Enable only for the supported CUQI/MHS35 SPI panel attached to this Pi 5.'}</p>
    {error && <p className="error" role="alert">{error}</p>}{data && <>
    {!data.supported && <p>This board does not support this display profile.</p>}
    <label className="field"><span>Case orientation</span><select disabled={busy || !data.supported} value={data.orientation} onChange={e=>void save(data.enabled,Number(e.target.value))}><option value={0}>Standard</option><option value={180}>Flip 180°</option></select></label>
    <label className="field"><span>Refresh schedule</span><select disabled={busy || !data.supported} value={data.refresh_hz ?? 30} onChange={e=>void save(data.enabled,data.orientation,Number(e.target.value))}>{(data.refresh_options || [30,60]).map((rate: number) => <option key={rate} value={rate}>{rate} Hz{rate === 60 ? ' · experimental' : ''}</option>)}</select></label>
    {data.brightness != null && <label className="field"><span>Brightness</span><select disabled={busy || !data.supported} value={data.brightness} onChange={e=>void save(data.enabled,data.orientation,data.refresh_hz,Number(e.target.value))}>{[...new Set([30,60,95,120,data.brightness])].sort((a,b)=>a-b).map(level=><option key={level} value={level}>{Math.round(level/120*100)}%</option>)}</select></label>}
    <p>The SPI transfer rate limits visible frame rate. Check colors and touch response after changing the schedule.</p>
    <div className="actions"><button disabled={busy || !data.supported} onClick={()=>void save(!data.enabled,data.orientation)}>{data.enabled?'Disable touchscreen':'Enable touchscreen'}</button>
      <button disabled={busy || !data.enabled} onClick={async()=>{setBusy(true);try{await api('/device/display/calibration','DELETE');setData(await api('/device/display'));}catch(e){setError((e as Error).message);}finally{setBusy(false);}}}>Recalibrate on next boot</button></div>
    {data.reboot_required && <p role="status">Restart the sensor to apply this change.</p>}
    <p>{data.calibrated?'Touch calibration saved.':'The screen will guide you through calibration.'}</p></>}
  </section>;
}
let finishEditing: (()=>void) | null = null;
if (panelMode) {
  document.addEventListener('focusin', event => {
    const input=event.target;
    if (!(input instanceof HTMLInputElement || input instanceof HTMLTextAreaElement) || ['checkbox','radio','range','file','submit','button','hidden'].includes(input.type)) return;
    const field=input.closest<HTMLElement>('.field');
    if (!field || field.classList.contains('panel-active-field')) return;
    finishEditing?.();
    const original=input.value;
    field.classList.add('panel-active-field');document.documentElement.dataset.wcEditing='true';
    const actions=document.createElement('div');actions.className='panel-edit-actions';
    const done=document.createElement('button'),cancel=document.createElement('button');
    done.type=cancel.type='button';done.textContent='Done';cancel.textContent='Cancel';
    function cleanup(){field!.classList.remove('panel-active-field');delete document.documentElement.dataset.wcEditing;actions.remove();finishEditing=null;}
    done.addEventListener('click',()=>{input.blur();cleanup();});
    cancel.addEventListener('click',()=>{const proto=input instanceof HTMLTextAreaElement?HTMLTextAreaElement.prototype:HTMLInputElement.prototype;Object.getOwnPropertyDescriptor(proto,'value')?.set?.call(input,original);input.dispatchEvent(new Event('input',{bubbles:true}));input.blur();cleanup();});
    actions.append(done,cancel);field.append(actions);finishEditing=cleanup;
    requestAnimationFrame(()=>field.scrollIntoView({block:'start'}));
  });
  document.addEventListener('focusout',()=>setTimeout(()=>{if (!document.activeElement?.closest('.panel-active-field')) finishEditing?.();},0));
  window.addEventListener('hashchange',()=>finishEditing?.());
}
