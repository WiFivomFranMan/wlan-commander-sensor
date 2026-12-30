import React, {useEffect, useState} from 'react';
import {boardVersion} from './c5-version';
type Data = Record<string, any>;
type Api = (path: string, method?: string, body?: unknown) => Promise<any>;

export function C5Upgrade({api, boards = []}: {api: Api; boards?: Data[]}) {
  const [data, setData] = useState<Data | null>(null), [error, setError] = useState('');
  const [board, setBoard] = useState(''), [confirmed, setConfirmed] = useState(false), [olderToo, setOlderToo] = useState(false), [busy, setBusy] = useState(false);
  useEffect(() => {
    let current = true, loading = false;
    const refresh = async () => {if (loading) return; loading = true; try {const result = await api('/c5/upgrades'); if (current) {setData(result); setError('');}} catch(e) {if (current) setError((e as Error).message);} finally {loading = false;}};
    void refresh(); const timer = setInterval(refresh, 2000);
    return () => {current = false; clearInterval(timer);};
  }, [api]);
  useEffect(() => {if (!board && boards.length) setBoard(boards[0].serial);}, [board, boards]);
  useEffect(() => {setConfirmed(false); setOlderToo(false);}, [board]);
  const active = data?.jobs?.find((j: Data) => j.active), latest = data?.jobs?.find((j: Data) => j.board === board);
  const backup = data?.jobs?.find((j: Data) => j.id === latest?.restore_from) || data?.jobs?.find((j: Data) => j.board === board && j.backup_verified);
  const selected = boards.find(b => b.serial === board), available = !!selected && !selected.busy;
  const ours = data?.firmware?.version, version = boardVersion(selected, ours, latest), newer = version?.newer;
  async function start(restore = false) {
    setBusy(true); setError('');
    try {
      const value = await api(restore ? `/c5/upgrades/${backup.id}/restore` : '/c5/upgrades', 'POST', {
        board, confirm_board: board, request_id: crypto.randomUUID(), expected_sha256: restore ? backup.backup_sha256 : data?.firmware?.app_sha256,
        ...(!restore && newer && olderToo ? {replace_newer: newer} : {})});
      setData(old => ({...old, jobs: [value, ...(old?.jobs || []).filter((j: Data) => j.id !== value.id)]}));
      setConfirmed(false); setOlderToo(false);
    } catch(e) {setError((e as Error).message);} finally {setBusy(false);}
  }
  return <section className="card c5-upgrade"><h2>ESP32 firmware</h2>
    {active && <div role="status" aria-live="polite"><strong>{active.board}</strong><p>{active.phase}</p><progress max="100" value={active.percent}/><p className="small muted">{active.percent}% · The sensor carries on if you close this page.</p></div>}
    {latest && !latest.active && <div role="status"><strong>{latest.phase}</strong>{latest.error && <p className="error" role="alert">{latest.error}</p>}<p>{latest.touched === false ? 'The board was not touched.' : latest.bootloader_ready ? 'Board remains in download mode; you can retry the update.' : latest.idle_restored ? 'Board returned to idle mode.' : 'Board restart has not been confirmed.'}</p></div>}
    <p>Update an ESP32-C5 board that is plugged into this sensor’s USB port. The sensor does the work.</p>
    <p className="muted">It checks the board, saves two complete backups, then writes the new firmware and checks it. Keep the sensor and the board powered. You can leave this page once the job starts.</p>
    {(error || data?.error) && <p className="error" role="alert">{error || data?.error}</p>}
    {!boards.length && !active && <p>Connect an ESP32-C5 through its native USB data port.</p>}
    <label className="field"><span>Board to update</span><select value={board} disabled={!!active || busy} onChange={e => setBoard(e.target.value)}>
      <option value="">Select a board</option>{boards.map(b => <option key={b.serial} value={b.serial}>{b.serial}{b.busy ? ' · in use' : ''}{b.info?.firmware ? ' · '+b.info.firmware : ''}</option>)}
    </select></label>
    {!data?.error && <p className="small muted">On this sensor: {data?.firmware ? `all-in-one firmware ${ours || ''}`.trim() : 'Checking firmware…'} · Includes scanning and spectrum tools.</p>}
    {version && !active && <p className={newer ? 'notice' : undefined}>{version.text}</p>}
    {newer && !active && <label className="grant-option"><input type="checkbox" checked={olderToo} disabled={busy} onChange={e => setOlderToo(e.target.checked)}/> Put the older version {ours} on it anyway.</label>}
    <label className="grant-option"><input type="checkbox" checked={confirmed} disabled={!!active || busy} onChange={e => setConfirmed(e.target.checked)}/> I want to change firmware on {board || 'the selected board'} and will keep power connected.</label>
    <div className="actions"><button className="primary" disabled={!data?.ready || !available || !confirmed || (!!newer && !olderToo) || !!active || busy} onClick={() => void start()}>{busy ? 'Starting…' : newer ? 'Back up and write the older version' : 'Back up and update ESP32'}</button></div>
    {backup?.backup_verified && <div className="actions"><a href={`/api/v2/commander/c5/upgrades/${backup.id}/backup`}>Download original backup · 8 MiB</a><button disabled={!data?.ready || !available || !confirmed || !!active || busy} onClick={() => void start(true)}>Restore saved backup</button></div>}
    {backup?.backup_verified && <p className="small muted">{backup.created ? `Saved ${new Date(backup.created * 1000).toLocaleString()}` : 'Saved earlier'}{backup.board_version ? `, with version ${backup.board_version}` : ''}. Restoring puts back everything the board had then.</p>}
    <p className="small muted">Qualified for native USB ESP32-C5 revision 1.0 with 8 MiB flash. Secure boot or flash encryption configurations are refused. <a href="/api/v2/commander/c5/updater-source">USB JTAG programmer source</a> · <a href="/api/v2/commander/c5/updater-serial-source">Serial programmer source</a></p>
  </section>;
}
