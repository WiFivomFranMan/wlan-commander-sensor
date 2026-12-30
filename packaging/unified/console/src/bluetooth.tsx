import React, {useEffect, useRef, useState} from 'react';
type Data = Record<string, any>;
type Call = (path: string, method?: string, body?: unknown) => Promise<any>;
const ROOT='/device/bluetooth';
function named(d: Data) {return !!d.name && String(d.name).replace(/[:\s-]/g,'').toUpperCase()!==String(d.address).replace(/:/g,'').toUpperCase();}
function inputHint(d: Data) {return d.input || String(d.icon || '').startsWith('input-');}
function nearbyOrder(a: Data,b: Data) {return Number(inputHint(b))-Number(inputHint(a)) || Number(named(b))-Number(named(a)) || (b.rssi ?? -999)-(a.rssi ?? -999) || String(a.name).localeCompare(String(b.name));}


export function Bluetooth({api}: {api: Call}) {
  const [data,setData]=useState<Data | null>(null),[error,setError]=useState(''),[busy,setBusy]=useState(false),[adapter,setAdapter]=useState(''),[code,setCode]=useState(''),[forget,setForget]=useState(''),[showUnnamed,setShowUnnamed]=useState(false);
  const alive=useRef(false),inFlight=useRef(false),generation=useRef(0),promptRef=useRef('');
  const promptElement=useRef<HTMLDivElement>(null),failureElement=useRef<HTMLDivElement>(null);
  useEffect(()=>{if(data?.operation?.state==='failed')failureElement.current?.scrollIntoView({block:'start',behavior:'auto'});},[data?.operation?.state,data?.operation?.message]);
  useEffect(()=>{if(data?.prompt?.id)promptElement.current?.scrollIntoView({block:'start',behavior:'auto'});},[data?.prompt?.id]);
  function apply(value: Data) {
    if (!alive.current) return;
    setData(value);
    if ((value.prompt?.id || '') !== promptRef.current) {promptRef.current=value.prompt?.id || '';setCode('');}
  }
  useEffect(()=>{
    alive.current=true;
    async function poll(){if(inFlight.current)return;inFlight.current=true;const ticket=generation.current;
      try{const value=await api(ROOT);if(ticket===generation.current){apply(value);setError('');}}
      catch(e){if(alive.current&&ticket===generation.current)setError((e as Error).message);}
      finally{inFlight.current=false;}}
    void poll();const timer=setInterval(poll,2000);
    return()=>{alive.current=false;generation.current++;clearInterval(timer);void api(ROOT+'/pairing','DELETE').catch(()=>{});};
  },[api]);
  async function action(path: string,body?: unknown,method='POST') {
    setBusy(true);setError('');generation.current++;
    try{const value=await api(ROOT+path,method,body);if(value.adapters)apply(value);else apply(await api(ROOT));}
    catch(e){if(alive.current)setError((e as Error).message);}
    finally{if(alive.current)setBusy(false);}
  }
  const adapters: Data[]=data?.adapters || [],selected=adapters.some(a=>a.id===adapter)?adapter:adapters.find(a=>a.powered)?.id || adapters[0]?.id || '';
  const active=!!data?.window?.active,mine=!!data?.window?.mine,prompt=data?.prompt;
  const connecting=data?.operation?.state==='connecting',disabled=busy||connecting||active;
  const paired: Data[]=data?.devices?.filter((d: Data)=>d.paired) || [],allNearby: Data[]=(data?.devices?.filter((d: Data)=>!d.paired) || []).sort(nearbyOrder),unnamed=allNearby.filter(d=>!named(d)),nearby=allNearby.filter(d=>showUnnamed || named(d) || inputHint(d));
  return <section className="card bluetooth"><h2>Bluetooth keyboard &amp; touchpad</h2>
    <p>Put your input device in pairing mode, then scan and select it. Saved devices can reconnect after restart. Once input is ready, tap a text field to type; a connected touchpad moves the pointer.</p>
    {error&&<p className="error" role="alert">{error}</p>}
    {data?.operation?.state==='failed'&&<div ref={failureElement} className="bluetooth-prompt error" role="alert"><h3>Keyboard pairing failed</h3><p>{data.operation.message}</p></div>}
    {!data&&<p>Checking Bluetooth…</p>}{data&&!data.available&&<p>No Bluetooth adapter is available on this sensor.</p>}
    {!!adapters.length&&<><label className="field"><span>Bluetooth adapter</span><select value={selected} disabled={busy||active||connecting} onChange={e=>setAdapter(e.target.value)}>{adapters.map(a=><option key={a.id} value={a.id}>{a.name} · {a.id}{a.powered?'':' · powered off'}</option>)}</select></label>
    <div className="actions"><button className="primary" disabled={disabled||!adapters.find(a=>a.id===selected)?.powered} onClick={()=>void action('/scan',{adapter:selected})}>Scan for devices</button>
      {mine&&<button disabled={busy} onClick={()=>void action('/pairing',undefined,'DELETE')}>Cancel pairing / scan</button>}</div></>}
    {active&&<p role="status">{mine?`${data?.window?.scanning?'Scanning':'Pairing'} · ${data?.window?.remaining}s remaining`:'Pairing is open in another browser.'}</p>}
    {prompt&&<div ref={promptElement} className="bluetooth-prompt" role="region" aria-label="Bluetooth pairing confirmation"><h3>Pairing: {data?.devices?.find((d: Data)=>d.id===prompt.device)?.name || 'Selected device'}</h3>
      {['display','confirm'].includes(prompt.kind)&&<p className="bluetooth-code" aria-label="Pairing code">{prompt.code}</p>}
      {prompt.kind==='display'&&<p>Type this code on the Bluetooth keyboard and press Enter.{prompt.entered>0?` ${prompt.entered} digits entered.`:''}</p>}
      {prompt.kind==='confirm'&&<p>Confirm that the device shows the same code.</p>}
      {prompt.kind==='authorize'&&<p>This device does not provide a code. Allow pairing with the device you selected?</p>}
      {prompt.kind==='pin'&&<p>If the device specifies a PIN such as 0000 or 1234, enter it here. For a keyboard that asks you to choose a PIN, enter your chosen PIN here, allow pairing, then type the same PIN on the Bluetooth keyboard and press Enter.</p>}
      {prompt.kind==='passkey'&&<p>Enter the six-digit code shown by the device here, including any leading zeros.</p>}
      {['pin','passkey'].includes(prompt.kind)&&<label className="field"><span>{prompt.kind==='passkey'?'Six-digit code shown by the device':'Device pairing PIN'}</span><input value={code} inputMode={prompt.kind==='passkey'?'numeric':'text'} autoComplete="off" maxLength={prompt.kind==='passkey'?6:16} onChange={e=>setCode(e.target.value)}/></label>}
      {prompt.kind!=='display'&&<div className="actions"><button className="primary" disabled={busy||(['pin','passkey'].includes(prompt.kind)&&!code)} onClick={()=>void action('/answer',{prompt:prompt.id,accept:true,code:code||null})}>{prompt.kind==='confirm'?'Codes match':'Allow pairing'}</button><button disabled={busy} onClick={()=>void action('/answer',{prompt:prompt.id,accept:false})}>Reject</button></div>}
    </div>}
    {data?.operation&&data.operation.state!=='failed'&&<p role="status">{data.operation.message}</p>}
    <h3>Saved input devices</h3>{!paired.length&&<p>No keyboards or pointing devices are paired yet.</p>}
    {paired.map(d=><article className="bluetooth-device" key={d.id}><strong>{d.name}</strong><small>{d.address} · {d.connected?'Input ready':d.link_connected?'Bluetooth link active · input not ready':'Disconnected'}{d.trusted?' · Remembered':''}</small>
      <div className="actions"><button disabled={disabled} onClick={()=>void action(d.connected?'/disconnect':'/connect',{device:d.id})}>{d.connected?'Disconnect':'Reconnect'}</button><button disabled={disabled} onClick={()=>setForget(d.id)}>Forget…</button></div>
      {forget===d.id&&<div className="bluetooth-prompt"><p>Remove this pairing? To use it again, pair the device again.</p><div className="actions"><button disabled={disabled} onClick={()=>{setForget('');void action('/forget',{device:d.id});}}>Forget device</button><button onClick={()=>setForget('')}>Keep device</button></div></div>}</article>)}
    {mine&&<><h3>Nearby devices</h3><p className="small muted">Keyboards and named devices appear first. A name or icon helps you find your device; input support is verified after pairing.</p>{unnamed.length>0&&<label className="grant-option"><input type="checkbox" checked={showUnnamed} onChange={e=>setShowUnnamed(e.target.checked)}/> Show unnamed devices ({unnamed.length})</label>}{!nearby.length&&<p>Waiting for a named keyboard or pointing device… You can also show unnamed devices.</p>}{nearby.map(d=><article className="bluetooth-device" key={d.id}><strong>{named(d)?d.name:inputHint(d)?'Unnamed input device':'Unnamed Bluetooth device'}</strong><small>{d.address} · {d.input?'Input device':inputHint(d)?'Keyboard / pointer advertised; verifying after pairing':'Type checked after pairing'}{typeof d.rssi==='number'?` · Signal ${d.rssi} dBm`:''}</small><button disabled={busy||!data?.window?.scanning} onClick={()=>void action('/pair',{device:d.id})}>Pair</button></article>)}</>}
    <p className="small muted">Scanning and pairing close after two minutes, when you leave this page, or when you sign out. Pairing codes appear only in the browser that started pairing. USB receiver devices do not need this setup.</p>
  </section>;
}
