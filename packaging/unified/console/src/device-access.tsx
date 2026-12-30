import React, {useState} from 'react';

export function visiblePages(pages: string[][], enabled: string[] = []) {
  return pages.filter(([id]) => id !== 'rf-test' || enabled.includes('rf-tests'));
}

export function DeviceAccess({api}: {api: (path: string, method?: string, body?: unknown) => Promise<any>}) {
  const [code, setCode] = useState(''), [busy, setBusy] = useState(false), [message, setMessage] = useState(''), [error, setError] = useState('');
  async function install(event: React.FormEvent) {
    event.preventDefault(); setBusy(true); setMessage(''); setError('');
    try {
      await api('/features/grants', 'POST', {code}); setCode(''); setMessage('Device access enabled. Your available tools will refresh.');
      window.dispatchEvent(new Event('wc-features-changed'));
    } catch(e) {setError((e as Error).message);} finally {setBusy(false);}
  }
  return <section className="card"><details><summary>Device access</summary><p>Install a device access code supplied by your administrator.</p>
    <form onSubmit={install}><label className="field"><span>Device access code</span><textarea required minLength={140} maxLength={140} autoComplete="off" value={code} onChange={e => setCode(e.target.value.trim())}/></label><button disabled={busy}>{busy ? 'Installing…' : 'Install access code'}</button></form>
    {message && <p role="status">{message}</p>}{error && <p className="error" role="alert">{error}</p>}
  </details></section>;
}
