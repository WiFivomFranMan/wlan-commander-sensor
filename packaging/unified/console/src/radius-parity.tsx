import {Values, words} from './values';
import React, {useEffect, useMemo, useRef, useState} from 'react';

type Data = Record<string, any>;
type Api = (path:string, method?:string, body?:unknown)=>Promise<any>;
type Act = (fn:()=>Promise<unknown>, message?:string)=>Promise<void>;
const fields = (value:FormDataEntryValue|null)=>String(value||'').split(/[,\n]/).map(s=>s.trim()).filter(Boolean);
function Field({label,children}:{label:string;children:React.ReactNode}) {
  return <label className="field"><span>{label}</span>{React.isValidElement(children)?React.cloneElement(children as React.ReactElement<any>,{'aria-label':label}):children}</label>;
}
function Card({title,children}:{title:string;children:React.ReactNode}) {return <section className="card"><h2>{title}</h2>{children}</section>;}

export const RUNS:Record<string,string>={'radius-probe':'Password probe','radius-live':'Live test','radius-analyze':'Capture analysis','radius-metering':'Removed test'};
export function SecretInput(props:React.InputHTMLAttributes<HTMLInputElement>) {
  const [show,setShow]=useState(false);
  return <div className="radius-secret"><input {...props} type={show?'text':'password'} data-wc-secret="true"/>
    <button type="button" aria-label={(show?'Hide ':'Show ')+(props['aria-label']||'password')} aria-pressed={show} onClick={()=>setShow(!show)}>{show?'Hide':'Show'}</button></div>;
}

const pendingInputs=new Map<string,string>();
export async function queuePrivate(api:Api, submit:(body:Data)=>Promise<any>, body:Data, privateValue:Data) {
  const value=Object.fromEntries(Object.entries(privateValue).filter(([,v])=>v!==undefined&&v!==''));
  if(!Object.keys(value).length)return submit(body);
  const digest=await crypto.subtle.digest('SHA-256',new TextEncoder().encode(JSON.stringify([body,value])));
  const key=Array.from(new Uint8Array(digest),b=>b.toString(16).padStart(2,'0')).join('');
  let identifier=pendingInputs.get(key);
  if(!identifier){identifier=(await api('/radius/inputs','POST',value)).id;if(pendingInputs.size>=32)pendingInputs.delete(pendingInputs.keys().next().value!);pendingInputs.set(key,identifier!);}
  try {const result=await submit({...body,input_id:identifier});pendingInputs.delete(key);return result;}
  catch(error) {if(String(error).includes('Private input unavailable'))pendingInputs.delete(key);throw error;}
}

export function AnalysisSecrets({onChange}:{onChange:(value:Data)=>void}) {
  const [secret,setSecret]=useState(''),[keylog,setKeylog]=useState(''),[error,setError]=useState('');
  useEffect(()=>onChange({shared_secret:secret,tls_keylog:keylog}),[secret,keylog]);
  return <details><summary>Packet verification and RadSec decryption</summary>
    <p>Optional inputs are private to this run and removed after processing. Without TLS keys encrypted contents remain inconclusive.</p>
    <Field label="Capture shared secret"><SecretInput value={secret} onChange={e=>setSecret(e.target.value)} maxLength={128} autoComplete="off"/></Field>
    <Field label="TLS key log file"><input type="file" accept=".log,.keys,.txt" onChange={async e=>{const file=e.target.files?.[0];if(!file)return;if(file.size>1024*1024){setError('Key log exceeds 1 MiB');return;}setKeylog(await file.text());setError('');}}/></Field>
    {keylog&&<p>Key log loaded <button type="button" onClick={()=>setKeylog('')}>Remove keys</button></p>}{error&&<p role="alert">{error}</p>}
  </details>;
}

export function PacketWorkbench({api,submit,act,busy,engine}:{api:Api;submit:(body:Data)=>Promise<any>;act:Act;busy:boolean;engine:string}) {
  return <Card title="Remote RADIUS packet workbench"><p>Send one packet to your selected lab server. The shared secret and packet attributes are private inputs and are excluded from saved job settings.</p>
    <form onSubmit={e=>{e.preventDefault();const form=e.currentTarget,f=new FormData(form);void act(async()=>{await queuePrivate(api,submit,{kind:'radius-probe',engine,seconds:20,target:f.get('target'),target_port:Number(f.get('port')),packet_type:f.get('type')}, {shared_secret:f.get('secret'),attributes:f.get('attributes')});form.reset();},'Packet probe queued');}}>
      <div className="form-grid"><Field label="Remote RADIUS server"><input name="target" required maxLength={253}/></Field><Field label="Remote RADIUS port"><input name="port" type="number" min={1} max={65535} defaultValue={1812} required/></Field>
        <Field label="Packet type"><select name="type" onChange={e=>{const port=e.currentTarget.form!.elements.namedItem('port') as HTMLInputElement;port.value=String(({auth:1812,acct:1813,status:1812,coa:3799,disconnect:3799} as Record<string,number>)[e.target.value]);}}><option value="auth">Authentication</option><option value="acct">Accounting</option><option value="status">Status-Server</option><option value="coa">CoA</option><option value="disconnect">Disconnect</option></select></Field>
        <Field label="Remote shared secret"><SecretInput name="secret" required maxLength={128} autoComplete="off"/></Field></div>
      <Field label="RADIUS attributes · one per line"><textarea name="attributes" rows={7} maxLength={65536} required defaultValue={'User-Name = "lab-user"\nUser-Password = "replace-me"\nMessage-Authenticator = 0x00'}/></Field>
      <button disabled={busy}>Send test packet</button>
    </form></Card>;
}

export function Progress({jobs,api,act,busy}:{jobs:Data[];api:Api;act:Act;busy:boolean}) {
  return <>{jobs.filter(j=>j.spec?.kind?.startsWith('radius-')).map(j=><article key={j.id} className="list-row">
    <div><strong>{RUNS[j.spec.kind]||j.spec.kind} · {words(j.state)}</strong><small>{j.progress?.phase}</small>{j.progress?.history?.length>0&&<details><summary>Run phases</summary><ol>{j.progress.history.map((p:Data,i:number)=><li key={i}>{p.phase} · {new Date(p.time*1000).toLocaleTimeString()}</li>)}</ol></details>}{j.progress?.total_bytes>0&&<><progress aria-label="Transfer progress" max={j.progress.total_bytes} value={j.progress.bytes||0}/><small>{(j.progress.bytes||0).toLocaleString()} / {j.progress.total_bytes.toLocaleString()} bytes · {j.progress.direction} · {j.progress.percent}%</small></>}
      {(j.result?.output||j.result?.error)&&<pre className="output">{j.result.output||j.result.error}</pre>}</div>
    {!['completed','failed','cancelled','interrupted'].includes(j.state)&&<button disabled={busy||j.state==='cancel_requested'} onClick={()=>act(()=>api('/integrations/jobs/'+j.id,'DELETE'),'Stop requested')}>Stop test</button>}
    <a href={'#/radius/reports/'+j.id}>View result →</a></article>)}</>;
}

export function NativeReport({native,api,reportId}:{native:Data;api:Api;reportId:string}) {
  const [filter,setFilter]=useState('problems'),[search,setSearch]=useState(''),[packet,setPacket]=useState(''),[error,setError]=useState(''),[sort,setSort]=useState('result');
  const rules=useMemo(()=>native.rules.filter((r:Data)=>(filter==='all'||filter==='problems'&&r.result!=='PASS'||r.result===filter)&&
    JSON.stringify([r.id,r.title,r.detail,r.checked,r.actual,r.expected]).toLowerCase().includes(search.toLowerCase())).sort((a:Data,b:Data)=>{
      const rank:Record<string,number>={FAIL:0,WARN:1,NOT_EVALUATED:2,PASS:3};
      return sort==='result'?(rank[a.result]??9)-(rank[b.result]??9):String(a[sort]||'').localeCompare(String(b[sort]||''));
    }),[native,filter,search,sort]);
  async function frame(n:number) {setError('');try{setPacket((await api('/radius/reports/'+reportId+'/frames/'+n)).output);}catch(e){setError((e as Error).message);}}
  return <section aria-label="Native protocol diagnostics"><h3>Protocol diagnostics · {native.verdict.replaceAll('_',' ')}</h3>
    <p>{native.summary.radius_packets} RADIUS packets · {native.summary.sessions} native sessions · {native.summary.rules_total} rules · radcheck {native.generator.plugin}</p>
    <p className="muted">Native protocol findings use capture-aware rules. Supplemental laboratory checks below have separate expectations.</p>
    <details><summary>Capture quality, profile and protocol diagnostics</summary>
      <h4>Capture quality</h4><Values value={native.capture_quality}/>
      <h4>Capture profile</h4><Values value={native.capture_profile}/>
      <h4>Native sessions</h4>{native.sessions?.map((s:Data,i:number)=><details key={i}><summary>{s.key||'Unkeyed session'} · {s.confidence}</summary><p>{s.subscriber||'Subscriber unavailable'} · {s.records} accounting records · keyed on {s.keyed_on}</p><div className="actions">{!!s.first_frame&&<button onClick={()=>void frame(s.first_frame)}>First frame {s.first_frame}</button>}{!!s.last_frame&&<button onClick={()=>void frame(s.last_frame)}>Last frame {s.last_frame}</button>}</div></details>)}
      <h4>Protocol diagnostics</h4><Values value={native.protocol_diagnostics}/>
      <small>Rulepack: {native.generator.rulepack.id} {native.generator.rulepack.version} · {native.generator.rulepack.spec} · Wireshark {native.generator.wireshark}</small>
    </details>
    <div className="form-grid"><Field label="Native finding search"><input type="search" value={search} onChange={e=>setSearch(e.target.value)}/></Field>
      <Field label="Native outcome filter"><select value={filter} onChange={e=>setFilter(e.target.value)}><option value="problems">Warnings, failures and inconclusive</option><option value="all">All findings</option><option value="FAIL">Failures</option><option value="WARN">Warnings</option><option value="NOT_EVALUATED">Not evaluated</option><option value="PASS">Passed</option></select></Field></div>
    <Field label="Sort native findings"><select value={sort} onChange={e=>setSort(e.target.value)}><option value="result">Failures first</option><option value="id">Rule ID</option><option value="title">Title</option><option value="severity">Severity</option></select></Field>
    {rules.map((r:Data)=><article className={'radius-finding radius-'+r.result.toLowerCase()} key={r.id}>
      <span className="badge">{r.result.replaceAll('_',' ')}</span><strong>{r.id} · {r.title}</strong><small>{r.requirement} · {r.severity} · {r.tier}</small>
      <p>{r.detail}</p><dl><dt>Checked</dt><dd>{r.checked}</dd><dt>Expected</dt><dd>{r.expected}</dd><dt>Observed</dt><dd>{r.actual}</dd></dl>
      {r.remediation&&<p>{r.remediation}</p>}
      <div className="actions">{r.frames?.map((n:number)=><button key={n} type="button" onClick={()=>void frame(n)}>Frame {n}</button>)}</div>
      {!!r.frames?.length&&<small>Wireshark filter: {r.frames.map((n:number)=>'frame.number == '+n).join(' || ')}</small>}
      {!!r.frames?.length&&(r.frames_truncated||r.evidence_sample)&&<small>Evidence frames are sampled; see exported report for scope.</small>}
      <small>{r.citations?.map((c:any)=>typeof c==='string'?c:JSON.stringify(c)).join('; ')}</small>
    </article>)}
    {error&&<p role="alert">{error}</p>}{packet&&<details open><summary>Original capture frame · TLS payload requires the original decryption keys in Wireshark</summary><pre className="output">{packet}</pre></details>}
  </section>;
}

export function CertificateDetails({cert}:{cert:Data}) {
  return <details><summary>Inspect certificate</summary><dl>
    {[['Subject',cert.subject],['Issuer',cert.issuer],['Key',[cert.key_algorithm,cert.key_bits].filter(Boolean).join(' ')],['Signature',cert.signature_algorithm],
      ['DNS SANs',cert.dns_names?.join(', ')],['IP SANs',cert.ip_addresses?.join(', ')],['EKU',cert.extended_key_usage?.join(', ')],
      ['CA',cert.is_ca?'Yes':'No'],['Self-issued',cert.self_issued?'Yes':'No'],['In use by',cert.in_use_by?.join(', ')||'No active managed consumer'],
      ['Valid from',cert.not_before],['Valid until',cert.not_after],['SHA-256',cert.fingerprint_sha256]].map(([k,v])=><React.Fragment key={k}><dt>{k}</dt><dd>{v||'—'}</dd></React.Fragment>)}
    </dl>{cert.issues?.map((i:Data)=><p key={i.issue}>{i.issue}: {i.remediation}</p>)}{cert.pem&&<pre className="output">{cert.pem}</pre>}</details>;
}

export function SystemDiagnostics({api}:{api:Api}) {
  const [section,setSection]=useState('processes'),[data,setData]=useState<Data|null>(null),[error,setError]=useState(''),[poll,setPoll]=useState(false),[search,setSearch]=useState('');
  async function refresh(){try{setData(await api('/radius/system/'+section));setError('');}catch(e){setError((e as Error).message);}}
  useEffect(()=>{setData(null);setError('');if(!poll)return;void refresh();const timer=setInterval(()=>void refresh(),5000);return()=>clearInterval(timer);},[section,poll]);
  const raw=data?.output??(data?JSON.stringify(data,null,2):'');
  return <Card title="System diagnostics"><p>Read-only device inspection. Radio role changes use managed tools and their resource reservations. <a href="/api/v2/commander/radius/source">Download toolkit source and licenses</a></p>
    <Field label="Diagnostic view"><select value={section} onChange={e=>setSection(e.target.value)}>{['processes','processes-memory','addresses','routes','neighbors','dns','firewall','users','dmesg','interfaces','packages','licenses'].map(s=><option key={s}>{s}</option>)}</select></Field>
    <div className="actions"><button type="button" onClick={()=>void refresh()}>Read diagnostics</button><label><input type="checkbox" checked={poll} onChange={e=>setPoll(e.target.checked)}/> Refresh every 5 seconds</label></div>
    <Field label="Diagnostic text filter"><input type="search" value={search} onChange={e=>setSearch(e.target.value)}/></Field>
    {error&&<p role="alert">{error}</p>}{data&&<pre className="output">{raw.split('\n').filter((s:string)=>s.toLowerCase().includes(search.toLowerCase())).join('\n')}</pre>}
  </Card>;
}

export function EngineLogs({api,engine,act,busy}:{api:Api;engine:string;act:Act;busy:boolean}) {
  const [logs,setLogs]=useState(''),[auto,setAuto]=useState(false),[scroll,setScroll]=useState(true),[filter,setFilter]=useState('all'),[search,setSearch]=useState(''),[error,setError]=useState('');
  const ref=useRef<HTMLPreElement>(null);
  async function read(){try{setLogs((await api('/radius/'+engine+'/logs')).output);setError('');}catch(e){setError((e as Error).message);}}
  useEffect(()=>{setLogs('');setError('');if(!auto)return;void read();const timer=setInterval(()=>void read(),3000);return()=>clearInterval(timer);},[engine,auto]);
  useEffect(()=>{if(scroll&&ref.current)ref.current.scrollTop=ref.current.scrollHeight;},[logs,scroll]);
  const categories:Record<string,RegExp>={auth:/auth|access|eap|accept|reject/i,accounting:/acct|accounting|interim|stop|start/i,tls:/tls|ssl|certificate/i,error:/error|fail|invalid|reject/i};
  return <Card title="Engine logs"><div className="actions"><button disabled={busy} onClick={()=>void read()}>Read recent logs</button><button onClick={()=>setLogs('')}>Clear view</button>
    <label><input type="checkbox" checked={auto} onChange={e=>setAuto(e.target.checked)}/> Live refresh</label><label><input type="checkbox" checked={scroll} onChange={e=>setScroll(e.target.checked)}/> Auto-scroll</label></div>
    <div className="form-grid"><Field label="Log category"><select value={filter} onChange={e=>setFilter(e.target.value)}>{['all','auth','accounting','tls','error'].map(s=><option key={s}>{s}</option>)}</select></Field><Field label="Search engine logs"><input type="search" value={search} onChange={e=>setSearch(e.target.value)}/></Field></div>
    {engine==='freeradius'&&<form onSubmit={e=>{e.preventDefault();const f=new FormData(e.currentTarget);void act(()=>api('/radius/'+engine+'/restart','POST',{debug_level:Number(f.get('debug'))}),'Debug level saved; engine restarted');}}>
      <Field label="FreeRADIUS debug level"><select name="debug"><option value={0}>Off</option><option value={1}>Normal · -x</option><option value={2}>Verbose · -xx</option></select></Field><button disabled={busy}>Apply debug level and restart</button></form>}
    {error&&<p role="alert">{error}</p>}<pre ref={ref} className="output">{logs.split('\n').filter(s=>(filter==='all'||categories[filter].test(s))&&s.toLowerCase().includes(search.toLowerCase())).join('\n')}</pre>
  </Card>;
}

export function Catalog({api,busy,act}:{api:Api;busy:boolean;act:Act}) {
  const [catalog,setCatalog]=useState<Data|null>(null),[category,setCategory]=useState('all'),[query,setQuery]=useState('');
  const rows=[...(catalog?.native_rules||[]).map((r:Data)=>({...r,name:r.title,category:r.tier,description:r.requirement})),...(catalog?.tests||[])];
  return <Card title="Protocol test catalog"><button disabled={busy} onClick={()=>act(async()=>setCatalog(await api('/radius/tests')),'Catalog loaded')}>Browse tests</button>
    {catalog&&<><p>Native: {catalog.native_rules?.length||0} rules · {catalog.native_available?'Engine available':'Matching native engine required'}. Supplemental: {catalog.tests.length} laboratory/custom checks.</p>
      <div className="form-grid"><Field label="Catalog category"><select value={category} onChange={e=>setCategory(e.target.value)}><option value="all">All categories</option>{[...new Set(rows.map((r:Data)=>String(r.category)))].map(c=><option key={c}>{c}</option>)}</select></Field><Field label="Catalog search"><input type="search" value={query} onChange={e=>setQuery(e.target.value)}/></Field></div>
      {rows.filter((r:Data)=>(category==='all'||r.category===category)&&JSON.stringify(r).toLowerCase().includes(query.toLowerCase())).map((r:Data)=><details key={r.id}><summary>{r.id} · {r.name}</summary><p>{r.description}</p><small>{r.category} · {r.severity} · {r.references?.join('; ')}</small></details>)}</>}
  </Card>;
}

export function AuthoringHelp() {
  return <details><summary>Custom test authoring reference</summary><p>Custom YAML uses the supplemental Rust scope/assertion API. Native radcheck YAML is compiled separately and uses a different schema.</p>
    <p>Categories: auth, acct, openroaming, radsec. Severities: required, recommended, optional. A test can use rules or a bounded Rhai script.</p>
    <pre className="output">{'id: custom.nas-present\nname: NAS identifier present\ncategory: auth\nseverity: recommended\nrules:\n  scope: access_requests\n  assertions:\n    - attribute_present: NAS-Identifier\n'}</pre>
    <p>Scopes: <code>all, accounting_requests, acct_start, acct_stop, acct_interim, access_requests, access_accepts, access_rejects, auth_packets.</code></p><p>Assertions: <code>attribute_present, attribute_absent, attribute_equals, attribute_matches, attribute_min, attribute_max, attribute_consistent, attribute_echoed, count_min, count_max.</code></p><p>Rhai session: <code>session_id, user_name, nas_identifier, acct_requests(), acct_starts(), acct_stops(), acct_interims(), access_requests(), access_accepts(). Packet: code, timestamp, has_attr(name), string_attr(name), u32_attr(name). Return pass(), fail(reason), or skip(reason).</code></p><pre className="output">{'id: custom.user-required\nname: User present\ncategory: auth\nseverity: required\nscript: |\n  for p in session.access_requests() {\n    if !p.has_attr("User-Name") { return fail("Missing User-Name"); }\n  }\n  pass()\n'}</pre><p>Use validation before saving. Native reports retain capture-quality and frame evidence independently of custom lab expectations.</p>
  </details>;
}

export function RunDefaults({api,act,busy}:{api:Api;act:Act;busy:boolean}) {
  const [value,setValue]=useState<Data|null>(null),[error,setError]=useState('');
  useEffect(()=>{void api('/radius/preferences').then(setValue).catch(e=>setError(e.message));},[api]);
  return <Card title="Test defaults"><p>Save interface and duration choices for this sensor. Test credentials remain in managed users or private per-run inputs.</p>{error&&<p role="alert">{error}</p>}
    {value&&<form onSubmit={e=>{e.preventDefault();const f=new FormData(e.currentTarget);void act(()=>api('/radius/preferences','PUT',{capture_interface:f.get('capture'),wifi_interface:f.get('wifi'),seconds:Number(f.get('seconds')),categories:value.categories}),'Test defaults saved');}}>
      <Field label="Default capture interface"><input name="capture" defaultValue={value.capture_interface} maxLength={15}/></Field>
      <Field label="Default Wi-Fi interface"><input name="wifi" defaultValue={value.wifi_interface} maxLength={15}/></Field>
      <Field label="Default duration · seconds"><input name="seconds" type="number" defaultValue={value.seconds} min={1} max={86400}/></Field><button disabled={busy}>Save test defaults</button>
    </form>}
  </Card>;
}

export function LabDashboard({api,jobs}:{api:Api;jobs:Data[]}) {
  const [state,setState]=useState<Data|null>(null),[error,setError]=useState('');
  useEffect(()=>{let alive=true;const refresh=async()=>{try{const [device,capabilities]=await Promise.all([api('/console'),api('/capabilities')]);if(alive){setState({device,capabilities});setError('');}}catch(e){if(alive)setError((e as Error).message);}};void refresh();const timer=setInterval(()=>void refresh(),5000);return()=>{alive=false;clearInterval(timer);};},[api]);
  return <Card title="RADIUS lab dashboard"><ol className="radius-topology"><li>Station / supplicant</li><li>AP or NAS</li><li>RADIUS engine</li><li>Capture and diagnostics</li></ol>
    <p>Verify the selected radio, NAS trust and capture path before starting a test.</p>{error&&<p role="alert">{error}</p>}
    <p>Device time: {state?.device?.clock?.certificate_ready?'Ready for certificates':state?.device?.clock?.reason||'Not verified'}</p>
    {state?.capabilities?.radios?.map((r:Data)=><div className="list-row" key={r.resource}><strong>{r.resource}{r.driver ? ' · '+r.driver : ''}</strong><span>{r.interfaces?.join(', ')} · {r.modes?.join(', ')}</span></div>)}
    <h3>Latest tests</h3>{jobs.filter(j=>j.spec?.kind?.startsWith('radius-')).slice(0,3).map(j=><p key={j.id}><a href={'#/radius/reports/'+j.id}>{RUNS[j.spec.kind]||j.spec.kind}</a> · {words(j.state)}{j.spec.interface?` · ${j.spec.interface}`:''}{j.spec.ssid?` · ${j.spec.ssid}`:''}</p>)}
    <div className="actions"><a href="#/radius/tests">Configure a test</a><a href="#/radius/advanced">Logs and system diagnostics</a><a href="#/device">Device health</a></div>
  </Card>;
}
