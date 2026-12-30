import {Tailscale} from './tailscale';
import React, {useEffect, useState} from 'react';
import {Values, words} from './values';
import {worthRetrying} from './problems';
import {ClockSettings} from './clock';

type Data = Record<string, any>;
type Call = (path: string, method?: string, body?: unknown) => Promise<any>;
const permissions = [['health:read', 'Health and capabilities'], ['results:read', 'Investigation metadata'],
  ['artifacts:read', 'Download raw artifacts'], ['scan:run', 'Wi-Fi scans'], ['capture:run', 'Packet captures'], ['network:run', 'Ping, trace and DNS'], ['radius:read', 'RADIUS status and findings'], ['radius:write', 'RADIUS users, configuration and certificates'], ['radius:control', 'RADIUS service and session control'], ['radius:test', 'Run RADIUS diagnostics'], ['radius:secrets', 'Export RADIUS identities and enrollment profiles']];
const Panel = ({title, children}: {title: string; children: React.ReactNode}) => <section className="card"><h2>{title}</h2>{children}</section>;
const Field = ({label, children}: {label: string; children: React.ReactNode}) => <label className="field"><span>{label}</span>{children}</label>;
const Fail = ({message}: {message: string}) => message ? <p role="alert" className="error">{message}</p> : null;
const split = (value: FormDataEntryValue | null) => String(value || '').split(',').map(v => v.trim()).filter(Boolean);

export function Integrations({api, cap}: {api: Call; cap: Data | null}) {
  const [credentials, setCredentials] = useState<Data[]>([]), [jobs, setJobs] = useState<Data[]>([]), [audit, setAudit] = useState<Data[]>([]);
  const [mqtt, setMqtt] = useState<Data | null>(null), [secret, setSecret] = useState(''), [error, setError] = useState(''), [busy, setBusy] = useState(false);
  const [scopes, setScopes] = useState(['health:read', 'results:read']);
  async function refresh() {
    const [keys, runs, broker, trail] = await Promise.all([api('/integrations/credentials'), api('/integrations/jobs'), api('/integrations/mqtt'), api('/integrations/audit')]);
    setCredentials(keys); setJobs(runs); setMqtt(broker); setAudit(trail);
  }
  useEffect(() => {let live = true; const read = () => {if (live) refresh().catch(e => {if (live) setError(e.message);});}; read();
    const timer = setInterval(read, 10000); return () => {live = false; clearInterval(timer);};}, []);
  async function action(fn: () => Promise<unknown>) {setBusy(true); setError(''); try {await fn(); await refresh();} catch(e) {setError((e as Error).message);} finally {setBusy(false);}}
  async function create(e: React.FormEvent<HTMLFormElement>) {e.preventDefault(); const form = e.currentTarget, f = new FormData(form);
    setSecret(''); await action(async () => {const value = await api('/integrations/credentials', 'POST', {name: f.get('name'), scopes,
      interfaces: f.getAll('interface'), networks: split(f.get('networks')), days: Number(f.get('days')), max_seconds: Number(f.get('seconds'))});
      setSecret(value.secret); form.reset();});}
  async function configure(e: React.FormEvent<HTMLFormElement>) {e.preventDefault(); const form = e.currentTarget, f = new FormData(form);
    await action(async () => {await api('/integrations/mqtt', 'PUT', {enabled: f.get('enabled') === 'on', host: f.get('host'), port: Number(f.get('port')),
      username: f.get('username'), password: f.get('password') || null, ca_pem: f.get('ca') || null,
      client_cert_pem: f.get('cert') || null, client_key_pem: f.get('key') || null}); form.reset();});}
  return <><Tailscale api={api}/><Fail message={error}/><Panel title="Connect scripts and local AI agents"><p className="muted">Create a separate credential for each integration. Your administrator password stays in the console. Agents use the same resource ownership and station protections as your browser.</p>
    <form onSubmit={create}><div className="form-grid"><Field label="Integration name"><input name="name" required maxLength={64} placeholder="Lab agent"/></Field>
      <Field label="Expires after · days"><input name="days" type="number" defaultValue={90} min={1} max={365} required/></Field>
      <Field label="Maximum test duration · seconds"><input name="seconds" type="number" defaultValue={900} min={1} max={900} required/></Field></div>
      <fieldset><legend>Permissions</legend>{permissions.map(([id, label]) => <label className="grant-option" key={id}><input type="checkbox" checked={scopes.includes(id)} onChange={e => setScopes(e.target.checked ? [...scopes, id] : scopes.filter(s => s !== id))}/>{label}</label>)}</fieldset>
      {scopes.some(s => ['scan:run', 'capture:run'].includes(s)) && <fieldset><legend>Granted radio interfaces</legend>{[...new Set<string>((cap?.radios || []).flatMap((r: Data) => r.interfaces))].map(name => <label className="grant-option" key={name}><input name="interface" type="checkbox" value={name}/>{name}</label>)}</fieldset>}
      {scopes.includes('network:run') && <Field label="Granted target networks · comma-separated CIDRs"><input name="networks" required placeholder="192.0.2.0/24, 2001:db8::/64"/></Field>}
      <button className="primary" disabled={busy || !scopes.length}>Create integration credential</button></form>
    {secret && <div className="link-box"><p>Save this credential now. It is shown once.</p><code className="integration-secret">{secret}</code><div className="actions"><button onClick={() => navigator.clipboard.writeText(secret).catch(() => setError('Copy unavailable; select and save the credential.'))}>Copy credential</button><button onClick={() => setSecret('')}>Dismiss</button></div></div>}
    {credentials.map(key => <div className="list-row" key={key.id}><div><strong>{key.name}</strong><small>{key.grants.scopes.join(', ')} · {key.revoked ? 'Revoked' : `Expires ${new Date(key.expires * 1000).toLocaleDateString()}`}<br/>Last used: {key.last_used ? new Date(key.last_used * 1000).toLocaleString() : 'Never'}</small></div><button disabled={busy || !!key.revoked} onClick={() => action(() => api('/integrations/credentials/' + key.id, 'DELETE'))}>Revoke</button></div>)}</Panel>
    <Panel title="API and MCP setup"><p>Use HTTPS with your trusted CA bundle, or verify the sensor’s certificate fingerprint through its setup screen or physical setup card. Certificate trust is configured under <a href="#/security">Security</a>.</p>
      <p><a href="/api/v2/commander/openapi.json" target="_blank" rel="noopener noreferrer">Open authenticated OpenAPI schema ↗</a></p>
      <pre className="output">{`curl --cacert lab-ca.pem '${location.origin}/api/v2/commander/console' \\\n  -H "Authorization: Bearer $WC_SENSOR_TOKEN"`}</pre>
      <p className="muted">The local stdio adapter is distributed in the sensor source under <code>tools/sensor-mcp</code>. Put the credential in a protected file and configure <code>WC_SENSOR_CONFIG</code> with the sensor URL, <code>token_file</code>, and <code>ca_file</code> or <code>fingerprint_sha256</code>. A local adapter requires a machine that can reach this LAN.</p></Panel>
    <Panel title="MQTT telemetry"><p className="muted">Publish health every 30 seconds and job transitions to your TLS broker. This sensor receives no MQTT commands. Packet contents and observed client identities stay off the telemetry stream.</p>
      {mqtt && <><p><strong>{words(mqtt.publisher?.state)}</strong> · {mqtt.queue?.events || 0} queued events · {Math.ceil((mqtt.queue?.bytes || 0) / 1024)} KiB buffered</p><p>Topic: <code>{mqtt.topic}</code></p>
      <form key={JSON.stringify([mqtt.enabled, mqtt.host, mqtt.port, mqtt.username])} onSubmit={configure}><label><input name="enabled" type="checkbox" defaultChecked={!!mqtt.enabled}/> Enable publishing</label><div className="form-grid">
        <Field label="TLS broker hostname"><input name="host" defaultValue={mqtt.host || ''} maxLength={253}/></Field><Field label="Port"><input name="port" type="number" defaultValue={mqtt.port || 8883} min={1} max={65535} required/></Field>
        <Field label="Username"><input name="username" defaultValue={mqtt.username || ''} maxLength={128} autoComplete="off"/></Field><Field label={mqtt.password_set ? 'Password · blank preserves saved value' : 'Password'}><input name="password" type="password" maxLength={512} autoComplete="new-password"/></Field></div>
        <details><summary>Private CA and client certificate</summary><Field label="Broker CA bundle · PEM"><textarea name="ca" rows={4} maxLength={65536} placeholder="Blank preserves existing trust; initially uses system public roots"/></Field>
          <Field label="Client certificate chain · PEM"><textarea name="cert" rows={4} maxLength={65536}/></Field><Field label="Separate client private key · PEM"><textarea name="key" rows={4} maxLength={65536}/></Field>
          <p className="small muted">Blank fields preserve saved material. To remove saved material, use the authenticated API with empty strings. Configure broker permissions for this sensor’s topic prefix.</p></details>
        <button disabled={busy} className="primary">Save publisher settings</button></form></>}</Panel>
    <Panel title="Automated jobs">{!jobs.length && <p className="muted">API and MCP tests appear here with their caller and limits.</p>}{jobs.map(job => <article className="result-row" key={job.id}><div><strong>{job.spec.kind}</strong><small>{job.principal} · {job.spec.interface || job.spec.target} · {job.spec.seconds}s maximum</small></div><span className="badge">{words(job.state)}</span><details><summary>Job details</summary><Values value={job}/></details>
      {!['completed', 'failed', 'cancelled', 'interrupted'].includes(job.state) && <button disabled={busy || job.state === 'cancel_requested'} onClick={() => action(() => api('/integrations/jobs/' + job.id, 'DELETE'))}>Stop</button>}</article>)}</Panel>
    <Panel title="Recent integration audit"><p className="muted">Local audit history excludes credentials and packet contents.</p>{audit.slice(0, 20).map(row => <div className="list-row" key={row.sequence}><span>{row.action}<small>{row.principal} · {new Date(row.created * 1000).toLocaleString()}</small></span><span>{row.outcome}</span></div>)}</Panel></>;
}

export function Security({api}: {api: Call}) {
  const [certificate, setCertificate] = useState<Data | null>(null), [names, setNames] = useState(''), [request, setRequest] = useState(''), [error, setError] = useState(''), [busy, setBusy] = useState(false);
  async function refresh() {const value = await api('/security/certificate'); setCertificate(value);}
  useEffect(() => {let again: ReturnType<typeof setTimeout> | undefined, live = true;
    const read = () => refresh().then(() => {if (live) setError('');}).catch(e => {if (!live) return; setError(e.message); if (worthRetrying(e)) again = setTimeout(read, 5000);});
    read(); return () => {live = false; clearTimeout(again);};}, []);
  async function action(fn: () => Promise<unknown>) {setBusy(true); setError(''); try {await fn(); await refresh();} catch(e) {setError((e as Error).message);} finally {setBusy(false);}}
  return <><ClockSettings api={api}/><Fail message={error}/><Panel title="Sensor HTTPS identity">{certificate ? certificate.unavailable ? <p>Certificate information is unavailable.</p> : <><p><strong>{certificate.names?.join(', ')}</strong></p><p>Issuer: {certificate.issuer}<br/>Expires: {new Date(certificate.expires * 1000).toLocaleString()} {certificate.expired ? '· Expired' : ''}</p><Field label="Certificate SHA-256 fingerprint"><code className="integration-secret">{certificate.fingerprint_sha256}</code></Field><p className="muted">{certificate.self_signed ? 'Self-signed identity. Verify this fingerprint through a trusted physical setup path before using it.' : 'CA-issued identity. Clients must trust its CA and connect through a matching DNS name.'}</p></> : <p>Reading certificate…</p>}
    <p className="muted">Private keys are generated and stored on this sensor. CA signing keys belong on a separate issuing system. Installing a CA certificate on the sensor does not install trust on your computer.</p></Panel>
    <Panel title="Request and install a CA certificate"><Field label="DNS names · comma-separated"><input value={names} onChange={e => setNames(e.target.value)} placeholder="sensor.lab.example.com"/></Field>
      <button disabled={busy || !names} onClick={() => action(async () => {const value = await api('/security/csr', 'POST', {names: names.split(',').map(v => v.trim())}); setRequest(value.csr_pem);})}>Generate certificate request</button>
      {request && <Field label="CSR · send this public request to your CA"><textarea readOnly rows={8} value={request}/></Field>}
      <form onSubmit={e => {e.preventDefault(); const form = e.currentTarget, f = new FormData(form); action(async () => {await api('/security/certificate', 'PUT', {chain_pem: f.get('chain'), ca_pem: f.get('ca')}); form.reset();});}}>
        <Field label="Signed certificate chain · PEM"><textarea name="chain" required rows={5} maxLength={65536}/></Field><Field label="Verified issuing CA trust bundle · PEM"><textarea name="ca" required rows={5} maxLength={65536}/></Field>
        <p className="small muted">Connect through one of the new certificate’s DNS names after activation. Fingerprint-pinned clients require explicit verification of the replacement certificate.</p><button disabled={busy}>Validate and install certificate</button></form></Panel>
    <Panel title="Automatic renewal through your CA"><p>Configure an HTTPS ACME directory and its verified trust bundle. Your CA must resolve the configured sensor names and reach its HTTP-01 challenge on port 80. Other HTTP requests redirect to HTTPS.</p>
      <p>Renewal: <strong>{words(certificate?.renewal?.state) || 'Checking'}</strong>{certificate?.renewal?.error ? ` · ${certificate.renewal.error}` : ''}</p>
      <form key={JSON.stringify(certificate?.acme || {})} onSubmit={e => {e.preventDefault(); const f = new FormData(e.currentTarget); action(() => api('/security/acme', 'PUT', {enabled: f.get('enabled') === 'on', directory_url: f.get('url'), names: split(f.get('names')), ca_pem: f.get('ca')}));}}>
        <label><input name="enabled" type="checkbox" defaultChecked={!!certificate?.acme?.enabled}/> Enable ACME renewal</label><Field label="HTTPS ACME directory URL"><input name="url" type="url" defaultValue={certificate?.acme?.directory_url || ''}/></Field>
        <Field label="Sensor DNS names · comma-separated"><input name="names" defaultValue={certificate?.acme?.names?.join(', ') || ''}/></Field><Field label="Verified CA trust bundle · PEM"><textarea name="ca" rows={5} maxLength={65536}/></Field><button disabled={busy}>Save renewal settings</button></form></Panel></>;
}
