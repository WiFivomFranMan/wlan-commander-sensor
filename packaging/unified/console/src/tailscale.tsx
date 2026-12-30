import React, {useEffect, useState} from 'react';

type Call = (path: string, method?: string, body?: unknown) => Promise<any>;
type Settings = {control_url: string; hostname: string; accept_routes: boolean; advertise_routes: string[];
  advertise_exit_node: boolean; exit_node: string; exit_node_allow_lan_access: boolean; ssh: boolean; accept_dns: boolean;
  advertise_tags: string[]; managed_by_owner: boolean; version_policy: string; auth_key_set?: boolean};
type Upgrade = {state: string; from_version?: string; to_version?: string; version?: string; error?: string; detail?: string};
type Status = {available: boolean; enabled: boolean; state: string; addresses: string[];
  dns_name?: string; login_url?: string; adoption_required?: boolean; enrolled?: boolean;
  managed_by_owner?: boolean; control_url?: string | null; settings_applied?: boolean | null; settings_error?: string | null;
  adoption?: {reason: string; control_url?: string; differences?: string[]} | null; settings?: Settings;
  version?: {policy: string; installed?: string | null; held?: boolean; image?: string | null; pinned?: string | null};
  upgrade?: Upgrade | null};

const DEFAULT_CONTROL = 'https://controlplane.tailscale.com';
const RUNNING = ['starting', 'preparing', 'downloading', 'installing', 'checking', 'reverting'];
const list = (value: string) => value.split(',').map(v => v.trim()).filter(Boolean);
const Field = ({label, children}: {label: string; children: React.ReactNode}) => <label className="field"><span>{label}</span>{children}</label>;
const Check = ({label, checked, disabled, onChange}: {label: string; checked: boolean; disabled?: boolean; onChange: (v: boolean) => void}) =>
  <label className="grant-option"><input type="checkbox" checked={checked} disabled={disabled} onChange={e => onChange(e.target.checked)}/>{label}</label>;

type Form = Omit<Settings, 'advertise_routes' | 'advertise_tags' | 'auth_key_set'> & {auth_key_set?: never} & {routes: string; tags: string; auth_key: string; clear_auth_key: boolean};
// auth_key_set only says that a key is saved. The sensor refuses a form that sends it back, so it must not be in one.
const form = ({auth_key_set: _, advertise_routes, advertise_tags, ...s}: Settings): Form => ({...s, routes: advertise_routes.join(', '), tags: advertise_tags.join(', '),
  control_url: s.control_url === DEFAULT_CONTROL ? '' : s.control_url, auth_key: '', clear_auth_key: false});

export function Tailscale({api}: {api: Call}) {
  const [value, setValue] = useState<Status | null>(null), [error, setError] = useState(''), [busy, setBusy] = useState(false);
  const [draft, setDraft] = useState<Form | null>(null), [target, setTarget] = useState('');
  useEffect(() => {
    let live = true;
    const refresh = async () => {try {const next = await api('/integrations/tailscale'); if (live) setValue(next);}
      catch (e) {if (live) {setValue(null); setError((e as Error).message);}}};
    void refresh(); const timer = window.setInterval(refresh, 5000);
    return () => {live = false; window.clearInterval(timer);};
  }, [api]);
  // The form follows the saved settings until the owner edits it; a poll never discards typing.
  useEffect(() => {if (value?.settings && !draft) setDraft(form(value.settings));}, [value, draft]);
  async function run(fn: () => Promise<Status>) {
    setBusy(true); setError('');
    try {const next = await fn(); if (next && 'available' in next) setValue(next); return true;}
    catch (e) {setError((e as Error).message); return false;} finally {setBusy(false);}
  }
  const action = (action: string, mode?: string) => run(() => api('/integrations/tailscale', 'POST', mode ? {action, mode} : {action}));
  async function save(apply: boolean) {
    if (!draft) return;
    const {routes, tags, auth_key, clear_auth_key, ...rest} = draft;
    const body = {...rest, control_url: draft.control_url.trim() || DEFAULT_CONTROL, advertise_routes: list(routes),
      advertise_tags: list(tags), ...(auth_key ? {auth_key} : {}), ...(clear_auth_key ? {clear_auth_key: true} : {})};
    const saved = await run(() => api('/integrations/tailscale/settings', 'PUT', body));
    if (!saved) return;
    setDraft(null);
    if (apply) await action('connect');
  }
  async function upgrade() {
    await run(async () => {await api('/integrations/tailscale/upgrade', 'POST', target.trim() ? {to: target.trim()} : {});
      return api('/integrations/tailscale');});
  }
  const names: Record<string, string> = {disabled: 'Disabled', connected: 'Connected', needs_login: 'Sign in required',
    needs_approval: 'Waiting for tailnet administrator approval', connecting: 'Connecting', disconnected: 'Disconnected',
    unavailable: 'Service unavailable', unsupported: 'Not included in this image'};
  const managed = !!value?.managed_by_owner, set = (change: Partial<Form>) => setDraft(d => d && {...d, ...change});
  const headline = !value ? 'Reading status…' : managed && value.state === 'unavailable' ? 'Managed by you · status unavailable'
    : (names[value.state] || 'Status unavailable') + (managed ? ' · managed by you' : '');
  const version = value?.version, job = value?.upgrade, running = !!job && RUNNING.includes(job.state);
  const own = value?.control_url && value.control_url !== DEFAULT_CONTROL;
  // Saving applies at once only where Connect would: never while managed or awaiting the owner's adoption choice.
  const applies = !!value && !managed && value.enabled && !value.adoption;
  return <section className="card tailscale" id="tailscale"><h2>Remote access · Tailscale</h2>
    <p>Connect this sensor to your own tailnet: Tailscale's service, or a control server you run yourself such as Headscale. You still sign in to WLAN Commander to use its tools.</p>
    {error && <p className="error" role="alert">{error}</p>}
    <p><strong>{headline}</strong></p>
    {value?.addresses?.length ? <p className="wrap">{value.dns_name}<br/>{value.addresses.join(' · ')}</p> : null}
    {own ? <p className="muted wrap">Control server: {value?.control_url}</p> : null}
    {value?.settings_error && <p className="notice">{value.settings_error}</p>}
    {value?.available && <>
      {value.adoption ? <div className="notice" role="region" aria-label="Existing Tailscale enrollment">
        <p>{value.adoption.reason === 'legacy_state' ? 'A manual Tailscale enrollment was found. Its original state is retained whichever you choose.'
          : `This sensor's Tailscale was set up outside the console${value.adoption.control_url ? ` (control server ${value.adoption.control_url})` : ''}. The console will not change it until you choose.`}</p>
        <div className="actions"><button disabled={busy} onClick={() => void action('adopt', 'manage_myself')}>Keep managing it yourself</button>
          <button disabled={busy} onClick={() => void action('adopt', 'commander')}>Let Commander manage it</button></div>
      </div> : !managed && <>
        <div className="actions"><button className="primary" disabled={busy || (value.state === 'connected' && value.settings_applied !== false)} onClick={() => void action('connect')}>{value.state === 'connected' ? 'Apply settings' : 'Connect Tailscale'}</button>
          <button disabled={busy || !value.enabled} onClick={() => void action('disconnect')}>Disconnect</button>
          <button disabled={busy || (!value.enabled && !value.enrolled)} onClick={() => {
            if (window.confirm('Sign this sensor out of Tailscale? Remote access will end and you will need to sign in again.')) void action('logout');
          }}>Sign out</button></div>
        {value.settings_applied === false && value.state !== 'disabled' && <p className="muted">Saved settings differ from what Tailscale is using. Apply them to change it.</p>}
      </>}
      {value.login_url && <p className="wrap"><a href={value.login_url} target="_blank" rel="noopener noreferrer">Sign in{own ? ' with your control server' : ' to Tailscale'} ↗</a></p>}
      {managed && <p className="muted">Managed by you: the console shows status only and never connects, disconnects, signs out or changes this service. Turn off "Managed by me" below to hand it back.</p>}

      {draft && <form onSubmit={e => {e.preventDefault(); void save(applies);}} aria-label="Tailscale settings">
        <h3>Settings</h3>
        <div className="form-grid">
          <Field label="Control server"><input name="control_url" type="url" inputMode="url" value={draft.control_url} placeholder="Tailscale (default) or https://headscale.example.com" onChange={e => set({control_url: e.target.value})}/></Field>
          <Field label={'Auth key' + (value.settings?.auth_key_set ? ' · saved' : ' · optional')}><input name="auth_key" type="password" data-wc-secret="true" autoComplete="off" value={draft.auth_key} placeholder={value.settings?.auth_key_set ? 'Saved; type to replace' : 'Or sign in with the link instead'} onChange={e => set({auth_key: e.target.value, clear_auth_key: false})}/></Field>
          <Field label="Name on the tailnet"><input name="hostname" value={draft.hostname} placeholder="The sensor's hostname" maxLength={63} onChange={e => set({hostname: e.target.value})}/></Field>
          <Field label="Advertise subnets · comma-separated"><input name="advertise_routes" value={draft.routes} placeholder="192.168.1.0/24" onChange={e => set({routes: e.target.value})}/></Field>
          <Field label="Tags · comma-separated"><input name="advertise_tags" value={draft.tags} placeholder="tag:sensors" onChange={e => set({tags: e.target.value})}/></Field>
          <Field label="Use exit node · IP or name"><input name="exit_node" value={draft.exit_node} placeholder="None" onChange={e => set({exit_node: e.target.value})}/></Field>
        </div>
        <fieldset><legend>Options</legend>
          <Check label="Accept subnet routes from the tailnet" checked={draft.accept_routes} onChange={v => set({accept_routes: v})}/>
          <Check label="Offer this sensor as an exit node" checked={draft.advertise_exit_node} onChange={v => set({advertise_exit_node: v})}/>
          <Check label="Keep LAN access while using an exit node" checked={draft.exit_node_allow_lan_access} disabled={!draft.exit_node} onChange={v => set({exit_node_allow_lan_access: v})}/>
          <Check label="Tailscale SSH" checked={draft.ssh} onChange={v => set({ssh: v})}/>
          <Check label="Use tailnet DNS (changes the sensor's resolver)" checked={draft.accept_dns} onChange={v => set({accept_dns: v})}/>
          {value.settings?.auth_key_set && <Check label="Delete the saved auth key" checked={draft.clear_auth_key} onChange={v => set({clear_auth_key: v, auth_key: ''})}/>}
          <Check label="Managed by me (the console stops changing Tailscale)" checked={draft.managed_by_owner} onChange={v => set({managed_by_owner: v})}/>
        </fieldset>
        <p className="muted">The defaults reach this sensor only: no tailnet DNS, routes, exit node or Tailscale SSH. Moving to another control server signs the sensor in again there.</p>
        <div className="actions"><button className="primary" type="submit" disabled={busy}>{applies ? 'Save and apply' : 'Save settings'}</button>
          <button type="button" disabled={busy || !value.settings} onClick={() => value.settings && setDraft(form(value.settings))}>Undo changes</button></div>
      </form>}

      {version && <div aria-label="Tailscale version"><h3>Version</h3>
        <p className="wrap">Installed {version.installed || 'none'}{version.held ? ' · held' : ''} · this image ships {version.image || 'unknown'}</p>
        <div className="form-grid">
          <Field label="Image updates"><select name="version_policy" value={version.policy.startsWith('pinned:') ? 'pinned' : version.policy} disabled={busy || !draft}
            onChange={e => {const choice = e.target.value === 'pinned' ? 'pinned:' + (version.installed || '') : e.target.value;
              void run(() => api('/integrations/tailscale/settings', 'PUT', {version_policy: choice})).then(ok => ok && setDraft(null));}}>
            <option value="image">Use the image's version (tested with it)</option>
            <option value="vendor-latest">Keep mine: latest from Tailscale</option>
            <option value="pinned">Keep mine: pinned to {version.pinned || version.installed || 'this version'}</option>
          </select></Field>
          {version.policy !== 'image' && <Field label={version.policy.startsWith('pinned:') ? 'Version to install' : 'Version · blank for the latest'}><input name="upgrade_to" value={target} placeholder={version.policy.startsWith('pinned:') ? '1.106.0' : 'Latest'} onChange={e => setTarget(e.target.value)}/></Field>}
        </div>
        {version.policy !== 'image' && <div className="actions"><button disabled={busy || running || version.held} onClick={() => void upgrade()}>Upgrade Tailscale</button></div>}
        <p className="muted">{version.policy === 'image' ? 'Image updates install the version tested with the image. Choose "Keep mine" to upgrade Tailscale yourself.'
          : 'An upgrade keeps the current package on the sensor and reinstalls it if Tailscale does not come back on the same control server.'}{version.held ? ' Held packages are never changed from here.' : ''}</p>
        {job && <p className={job.state === 'revert_failed' || job.state === 'failed' ? 'error' : job.state === 'reverted' ? 'notice' : 'muted'} role="status">
          {running ? `Upgrade: ${job.state}…` : job.error || job.detail || job.state}</p>}
      </div>}
      <p className="muted">Requires Internet access on the sensor. Enrollment and these settings survive reboot and signed image updates.</p>
    </>}
  </section>;
}
