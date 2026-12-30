/** The sensor's own identifiers in words for the owner: boards, radios, running jobs, states. */

type Data = Record<string, any>;
const BOARDS: Record<string, string> = {'raspberry-pi-4': 'Raspberry Pi 4', 'raspberry-pi-5': 'Raspberry Pi 5', 'raspberry-pi-cm4': 'Raspberry Pi CM4', 'nanopi-zero2': 'NanoPi Zero2',
  'wlanpi-go': 'WLAN Pi Go', 'wlanpi-pro': 'WLAN Pi Pro', 'radxa-cubie-a7s': 'Radxa Cubie A7S', 'radxa-cubie-a7z': 'Radxa Cubie A7Z', 'radxa-dragon-q8b': 'Radxa Dragon Q8B'};
const USES: [string, string][] = [['monitor', 'capture'], ['managed', 'join a network'], ['AP', 'open a test network']];

export const boardName = (id?: string | null) => !id || id === 'unknown' ? 'Unknown board' : BOARDS[id] || id;

/** What a radio can do, from the modes its driver lists. */
export function radioUses(modes: string[] = []) {
  const can = USES.filter(([mode]) => modes.includes(mode)).map(([, use]) => use);
  return can.length ? 'Can ' + (can.length > 1 ? can.slice(0, -1).join(', ') + ' and ' : '') + can[can.length - 1] : 'No known use';
}

/** The radios for a tool: the ones its run uses first, then the free ones, then the busy ones. Whether a radio is in use
 *  is read from the jobs: while a tool runs, its own free_radios is empty, because it runs once at a time. */
export function radioChoices(radios: Data[], tool: Data, jobs: Data[] = []) {
  const holds = (job: Data, r: Data) => job.resources?.includes(r.resource), own = jobs.filter(job => job.resources?.includes('tool-' + tool.id));
  const rank = (r: Data) => own.some(job => holds(job, r)) ? 0 : jobs.some(job => holds(job, r) || job.resources?.includes('maintenance')) ? 2 : 1;
  return radios.filter(r => tool.radios.includes(r.resource)).map((r, i) => ({r, i})).sort((a, b) => rank(a.r) - rank(b.r) || a.i - b.i)
    .flatMap(({r}) => (r.interfaces as string[]).map(name => ({name, radio: r, label: [name, r.driver, rank(r) === 2 && 'in use'].filter(Boolean).join(' · ')})));
}

/** A running job: who runs it, and on which radio. The sensor's internal reservations stay out. */
export function jobText(job: Data, radios: Data[] = []) {
  const on = radios.filter(r => job.resources?.includes(r.resource)).map(r => r.interfaces[0] || r.resource);
  return [job.owner, ...on].filter(Boolean).join(' · ');
}

/** A run's state. A capture that lost its power was saved at the next start and says so. */
export const runState = (run: Data) => run.metadata?.result?.cut_off ? 'Ended by a power loss' : stateText(run.state);
/** Bytes of cut-off captures that wait because the card is nearly full; 0 when nothing waits. */
export const waitingBytes = (runs: Data[] = []) => runs.reduce((sum, run) => sum + (Number(run.metadata?.result?.waiting_bytes) || 0), 0);

/** 'waiting_for_time' becomes 'Waiting for time'. */
export const stateText = (state?: string | null) => state ? state.charAt(0).toUpperCase() + state.slice(1).replace(/_/g, ' ') : '';
