import React, {useEffect, useState} from 'react';
import {LineChoice} from './software';
import {underWay} from './updates';
import {returnedText, updateText} from './updates-report';
import {label} from './values';

type Data = Record<string, any>;
type Call = (path: string, method?: string, body?: unknown) => Promise<any>;

/** The version and how an update stands: the card of 2.1.62, with the choice of Stable or Beta. */
export function SoftwareReport({api, release}: {api: Call; release?: Data | null; hostname?: string}) {
  const [update, setUpdate] = useState<Data | null>(null), [error, setError] = useState(''), [sending, setSending] = useState(false);
  useEffect(() => {
    let live = true;
    const read = () => api('/system/update').then(v => {if (live) {setUpdate(v); setError('');}}).catch(e => {if (live) setError(e.message);});
    void read(); const timer = setInterval(read, 15000);
    return () => {live = false; clearInterval(timer);};
  }, [api]);
  async function follow(line: string) {
    setSending(true); setError('');
    try {setUpdate(await api('/system/update/line', 'POST', {line}));}
    catch (e) {setError((e as Error).message);}
    finally {setSending(false);}
  }
  const now = updateText(update), returned = returnedText(update?.last_update);
  return <section className="card"><h2>Software</h2>
    <p><strong>Version {release?.WC_VERSION || update?.installed || 'unknown'}</strong>{release?.WC_CHANNEL ? ` · ${release.WC_CHANNEL}` : ''}</p>
    {error ? <p className="error" role="alert">{error}</p> : update && <div role="status" className={now.warning ? 'notice' : undefined}><p><strong>{now.title}</strong><br/>{now.text}</p></div>}
    {returned && <p className="notice">{returned}</p>}
    {update?.checked_at_ms ? <p className="small muted">{update.state === 'failed' && update.origin === 'check' ? 'Last tried' : 'Last checked'} {new Date(update.checked_at_ms).toLocaleString()}</p> : null}
    {update?.line && <LineChoice line={update.line} disabled={sending || underWay(update)} choose={line => void follow(line)}/>}
    {release && <details><summary>About this software</summary>{Object.entries(release).map(([key, value]) => <div className="list-row" key={key}><span>{label(key)}</span><small>{String(value)}</small></div>)}</details>}
  </section>;
}
