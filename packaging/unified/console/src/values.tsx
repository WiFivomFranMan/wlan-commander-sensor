import React from 'react';

const TIMES = new Set(['created', 'created_at', 'finished', 'started', 'updated', 'expires', 'last_used', 'valid_from', 'received_at']);
/** 'exit_code' becomes 'Exit code'. */
export function label(key: string) {
  const words = key.replace(/^WC_/, '').replace(/[_-]+/g, ' ').replace(/\b(id|ip|dns|mac|ssid|ap|nas|tls|eap|cpu|pwm|usb|url|sha256|vlan)\b/gi, w => w.toUpperCase()).trim();
  const lower = key.startsWith('WC_') ? words.toLowerCase() : words;
  return lower.charAt(0).toUpperCase() + lower.slice(1);
}
const STATES: Record<string, string> = {waiting_for_time: 'waiting for the date and time', not_configured: 'not set up', cancel_requested: 'stopping'};
/** An internal state name as words. */
export const words = (state: unknown) => typeof state === 'string' ? STATES[state] || state.replace(/_/g, ' ') : '';
const simple = (value: unknown) => value === null || typeof value !== 'object';
function plain(value: unknown, name = ''): string {
  if (value === null || value === undefined || value === '') return '—';
  if (typeof value === 'boolean') return value ? 'Yes' : 'No';
  if (typeof value === 'number' && TIMES.has(name) && value > 1e9) return new Date(value * (value > 1e12 ? 1 : 1000)).toLocaleString();
  return name === 'state' ? words(value) : String(value);
}
/** A reply of the sensor as labelled lines. Owners never have to read JSON. */
export function Values({value, name = ''}: {value: unknown; name?: string}): React.ReactElement {
  if (typeof value === 'string' && value.includes('\n')) return <pre className="output">{value.trimEnd()}</pre>;
  if (simple(value)) return <span>{plain(value, name)}</span>;
  if (Array.isArray(value)) {
    if (!value.length) return <span>None</span>;
    if (value.every(simple)) return <span>{value.map(v => plain(v, name)).join(', ')}</span>;
    return <ol className="values-list">{value.map((item, i) => <li key={i}><Values value={item} name={name}/></li>)}</ol>;
  }
  const entries = Object.entries(value as Record<string, unknown>).filter(([, v]) => v !== undefined);
  if (!entries.length) return <span>None</span>;
  return <dl className="values">{entries.map(([key, item]) => <div key={key} className={simple(item) && !(typeof item === 'string' && item.includes('\n')) ? '' : 'values-block'}><dt>{label(key)}</dt><dd><Values value={item} name={key}/></dd></div>)}</dl>;
}
