/** Updates in words for the owner: the updater's own state (wc-update), what is prepared, and the
 *  step a browser started (GET /system/update, wc_updates.py). No text of a helper reaches the page. */
type Data = Record<string, any>;
export type UpdateText = {title: string; text: string; warning?: boolean};
export type Step = 'check' | 'prepare' | 'install';
const AGAIN = 'The sensor tries again by itself.';
const PREPARE = 'writes it beside the running version. That takes 5 to 20 minutes, and nothing restarts. Captures and scans have to wait while it is written.';
const CARD = 'Save your captures, then write the new image to the card. The guide is on wlancommander.com.';

const FAILED: Record<string, UpdateText> = {
  catalogue_unreachable: {title: 'Could not check for updates', text: `The sensor could not reach the list of updates. It needs Internet access for that; everything else works without. ${AGAIN}`},
  catalogue_invalid: {title: 'Could not check for updates', text: `The list of updates did not arrive in a usable form. A network that asks you to sign in first can cause this. ${AGAIN}`},
  download_failed: {title: 'The download stopped', text: `The connection was lost while the update was being downloaded. What arrived is kept. ${AGAIN}`},
  short_download: {title: 'The download stopped', text: `Only part of the update arrived, and that part is kept. ${AGAIN}`},
  not_the_update: {title: 'The download was not the update', text: `Something on this network answered in place of the update server; a sign-in page for guests does that. ${AGAIN}`},
  no_space: {title: 'Not enough free storage for the update', text: 'It needs about 3 GB for a short time. Download the files you want to keep under Results, delete them there, then prepare the update again.'},
  busy: {title: 'Another update step is still running', text: 'It was started in the WLAN Commander app or in another browser. Wait for it to finish; this page shows how far it is.'},
  still_arriving: {title: 'The app is sending this update', text: 'The WLAN Commander app sends this version to the sensor, or stopped doing so less than an hour ago. Finish the update in the app, or prepare it here in an hour.'},
  safety_check_failed: {title: 'The sensor cannot restart for the update now', text: 'Nothing was changed. Do this first, then try again.', warning: true},
  jobs_running: {title: 'Something is still running on this sensor', text: 'Stop it first, then try again. Nothing was changed.', warning: true},
  held: {title: 'Something of yours cannot come along', text: 'Nothing was changed. Decide below what the update may leave behind.', warning: true},
  staged_changed: {title: 'The prepared update is not complete any more', text: 'Something changed or deleted it after it was written beside the running version, which is not affected. Prepare it again.', warning: true},
  restart_required: {title: 'Restart the sensor once first', text: 'The last update is not quite finished without it. Then prepare this one again; the download is kept.', warning: true},
  other_version: {title: 'Another version was prepared in the meantime', text: 'Nothing was installed. This page shows the version that is ready now.'},
  interrupted: {title: 'The last step stopped before it was finished', text: 'The running version is unchanged. Start the step again.'},
  staged_discarded: {title: 'The update has to be prepared again', text: 'The sensor was restarted before the update was installed, and that discards it. The download is still here.'},
  no_restart: {title: 'The sensor did not restart', text: 'Switch it off and on again. It then starts the new version and checks it, or stays on this one.', warning: true},
  data_read_only: {title: 'The sensor cannot write to its card', text: 'Restart the sensor, then prepare the update again. If this stays, the card is failing: save your files and write the image to a new card.', warning: true},
  version_mismatch: {title: 'The published update is not what its description says', text: 'Nothing was installed, and trying again does not help. Wait for the next version, or tell WLAN Commander support.', warning: true},
  key_too_old: {title: 'This update cannot be checked by this version', text: `It is signed in a way that this version does not know yet, and trying again does not help. ${CARD}`, warning: true},
};
FAILED.io_error = FAILED.data_read_only;
FAILED.not_started = FAILED.no_answer = FAILED.interrupted;
FAILED.image_cannot_verify = FAILED.verifier_missing = FAILED.no_openssl = FAILED.key_too_old;
const NOT_GENUINE: UpdateText = {title: 'The update was refused', text: 'Its signature or content did not match the published version, so nothing was installed. Prepare it again to download a fresh copy.', warning: true};
for (const kind of ['hash_mismatch', 'signature_invalid', 'signature_missing', 'signature_unevidenced', 'chain_invalid', 'no_published_hash', 'verify_timeout']) FAILED[kind] = NOT_GENUINE;
/** The updater also holds an update for reasons of its own, with nothing for the owner to decide (wc_storage_boot). */
const failure = (kind: string, value: Data | null | undefined): UpdateText | undefined => kind === 'held' && !value?.held?.conflicts?.length ? undefined : FAILED[kind];
/** What is prepared cannot be started, and only preparing it once more helps. */
const SPOILED = ['staged_changed', 'not_flashed', 'tryboot_failed'];
/** Preparing it once more gives the same answer. */
const POINTLESS = ['key_too_old', 'image_cannot_verify', 'verifier_missing', 'no_openssl', 'no_restart', 'version_mismatch'];

export function updateText(value: Data | null | undefined): UpdateText {
  const state = value?.state, installed = value?.installed || 'this version', latest = value?.latest || 'A newer version';
  const done = value?.progress?.total > 0 ? ` ${Math.min(100, Math.floor(100 * value!.progress.done / value!.progress.total))}% so far.` : '';
  // Updaters up to 2.1.61 called this a refused downgrade, although nobody asked for one.
  if (value?.latest && (value.comparison === 'newer' || (state === 'downgrade_refused' && value.origin === 'check')))
    return {title: 'Up to date', text: `This sensor runs ${installed}, which is newer than the newest ${value.line === 'stable' ? 'stable' : 'published'} version, ${latest}. There is nothing to do.`};
  switch (state) {
    case 'up_to_date': return {title: 'Up to date', text: `${installed} is the newest published version.`};
    case 'update_available': return {title: `Version ${latest} is available`, text: `Preparing downloads it, about 1 GB, checks that it is genuine and ${PREPARE}`};
    case 'downloading': return {title: `Downloading version ${latest}`, text: `You can keep using the sensor.${done}`};
    case 'downloaded': return {title: `Version ${latest} is downloaded`, text: `Preparing checks that it is genuine and ${PREPARE}`};
    case 'verifying': return {title: `Checking version ${latest}`, text: 'The sensor checks that the download is genuine. Leave it switched on. You can close this page.'};
    case 'staging': return {title: `Preparing version ${latest}`, text: 'The update is being written beside the running version, which takes 5 to 20 minutes. Leave the sensor switched on. Captures and scans can start again when this is done. You can close this page.'};
    case 'ready': return value?.tier === 'package' ? {title: `Version ${latest} is ready`, text: 'The WLAN Commander app sent it. Go on there.'}
      : {title: `Version ${value?.prepared || latest} is ready to install`, text: 'The running version is unchanged. Installing restarts the sensor, and you are asked first. If the sensor is switched off or restarted before that, the update has to be prepared again.'};
    case 'installing': return value?.reason_kind === 'keeping_apps' ? {title: 'Keeping what you installed', text: 'The sensor restarts twice for this update, so that your own software comes along. Leave it switched on.'}
      : {title: `Installing version ${latest}`, text: 'The sensor looks at its power and at what is running once more, which takes up to a minute. Then it restarts. Leave it switched on. This page comes back by itself.'};
    case 'confirming': return {title: `Checking version ${latest} after the restart`, text: 'The sensor runs the new version and checks it. Leave it switched on for a few minutes. If a check fails, it goes back to the previous version by itself.'};
    case 'committed': return {title: 'The update is finished', text: `This sensor now runs ${installed}.`};
    case 'reflash_required': return {title: `Version ${latest} needs the card to be written again`, text: `This card was made before updates over the network were possible. ${CARD}`, warning: true};
    case 'prerequisite_required':
      if (value?.reason_kind === 'trial_in_progress') return {title: 'The last update is still being checked', text: 'Wait a few minutes. The next update can start after that.'};
      return {title: `Version ${latest} cannot be installed from ${installed}`, text: `The step is too large for an update over the network. ${CARD}`, warning: true};
    case 'downgrade_refused': return {title: 'An older version was not installed', text: `The chosen version is older than ${installed}, so nothing was changed.`};
    case 'failed':
      if (value?.reason_kind === 'trial_returned' && value.last_update?.version) return {title: 'The sensor went back to the version before', text: returnedText(value.last_update), warning: true};
      return failure(value?.reason_kind, value) || (value?.origin === 'check' ? FAILED.catalogue_unreachable
        : {title: 'The update did not finish', text: `This sensor still runs ${installed}, and nothing was lost. Prepare the update again. If it happens twice, tell WLAN Commander support.`, warning: true});
    case 'idle': if (value?.reason_kind === 'staged_discarded') return FAILED.staged_discarded; // falls through
    default: return {title: 'Not checked yet', text: 'The sensor looks for updates by itself a few minutes after it starts, and every six hours, when it has Internet access.'};
  }
}

/** The two lines of versions, in words for the choice on the card. */
export const LINES: {line: 'stable' | 'beta'; name: string; text: string}[] = [
  {line: 'stable', name: 'Stable', text: 'Tested versions. They get repairs, and something new a few times a year.'},
  {line: 'beta', name: 'Beta', text: 'The newest features first. A beta can have faults that a stable version does not.'},
];

/** An update that did not stay: the updater's own sentence, which is written for the owner, and what to do. */
export function returnedText(last: Data | null | undefined): string {
  if (!last?.version) return '';
  const what = typeof last.message === 'string' && last.message ? last.message
    : `The update to ${last.version} was not kept: the new version did not start, or did not pass its checks. The sensor went back to ${last.from_version || 'the previous version'} and nothing was lost.`;
  return `${what} You can prepare the update again; if it happens twice, keep this version and tell WLAN Commander support.`;
}

/** Somebody works on an update now: this browser, another one, the app, or the sensor after its restart. */
export function underWay(value: Data | null | undefined): boolean {
  return !!value && (!!value.step?.running || !!value.working || !!value.trial || ['verifying', 'staging', 'installing', 'confirming'].includes(value.state));
}

/** The way back waits for whatever holds a radio or a port (wc_userlayer), and wc-trial-guard ends that wait. */
function waits(value: Data): string {
  const jobs = (Array.isArray(value.jobs) ? value.jobs : []).filter(job => typeof job === 'string');
  return jobs.length ? ` It waits for what is running now: ${jobs.join(', ')}. Stop that, and the sensor restarts within two minutes. Otherwise it restarts 6 hours after its last start.` : '';
}

/** What the card says now. `problem`: the last step was refused, and the checks behind it are worth a list. */
export function situation(value: Data | null | undefined): UpdateText & {problem?: boolean} {
  const step = value?.step, state = value?.state, version = value?.prepared || value?.latest || 'the new version';
  if (value?.reason_kind === 'no_restart') return FAILED.no_restart;
  if (value?.trial && value.going_back) return {title: `Version ${value.going_back} did not pass its checks`, warning: true, text: `The sensor restarts into the version before by itself, and this page then says what was wrong.${waits(value) || ' Leave it switched on for a few minutes.'}`};
  if (value?.trial && value.reason_kind === 'keeping_apps') {const now = updateText(value); return {...now, text: now.text + waits(value)};}
  if (value?.trial && state !== 'installing') return updateText({...value, state: 'confirming', latest: state === 'confirming' ? value.latest : value.installed});
  if (step?.running) {
    if (step.name === 'check') return {title: 'Looking for updates', text: 'This takes a few seconds.'};
    if (step.name === 'preflight') return {title: `Checking whether ${version} can be installed now`, text: 'The sensor looks at its power, at what is running and at the prepared update. This takes up to a minute.'};
    if (step.name === 'install') return updateText({...value, state: 'installing', latest: step.version || version});
    return ['downloading', 'verifying', 'staging'].includes(state) ? updateText(value) : {title: 'Preparing the update', text: 'The sensor looks for the newest version first. You can close this page.'};
  }
  if (underWay(value)) return updateText(value);
  const about = step?.name === 'prepare' ? !value?.prepared || value.prepared !== value.latest && state !== 'ready' : step?.name !== 'check' && !!step?.version && step.version === value?.prepared;
  if (step?.kind && about) return {...(failure(step.kind, value) || updateText({...value, state: 'failed', origin: 'install', reason_kind: step.kind})), problem: true};
  // Prepared, and only the last check or an earlier try went wrong: it can still be installed.
  if (value?.prepared && !['update_available', 'downloading', 'downloaded', 'ready'].includes(state)) return updateText({...value, state: 'ready', latest: value.prepared, tier: 'image'});
  return updateText(value);
}

/** A check that this browser asked for and that failed, when the card itself talks about something else. */
export function checkProblem(value: Data | null | undefined): string {
  const step = value?.step;
  if (step?.name !== 'check' || step.running || !step.kind || (value?.checked_at_ms || 0) > (step.started_at_ms || 0) + 90000) return '';
  const words = FAILED[step.kind] || FAILED.catalogue_unreachable;
  return situation(value).title === words.title ? '' : `${words.title}. ${words.text}`;
}

/** The one step that brings the owner further, or null while there is nothing to press. */
export function nextStep(value: Data | null | undefined): {step: Step; label: string; version?: string} | null {
  if (!value || underWay(value)) return null;
  const state = value.state, newer = value.latest && value.latest !== value.installed ? value.latest : '';
  if (value.reason_kind === 'no_restart') return null;
  if (value.prepared && !(['update_available', 'downloading', 'downloaded'].includes(state) && value.latest !== value.prepared)) {
    // With the version named, preparing throws that one away first. Without, there would be nothing to do for it.
    if (value.step?.version === value.prepared && SPOILED.includes(value.step?.kind)) return {step: 'prepare', label: `Prepare ${value.prepared} again`, version: value.prepared};
    return {step: 'install', label: `Install ${value.prepared}…`};
  }
  const pointless = POINTLESS.includes(value.reason_kind) || POINTLESS.includes(value.step?.kind);
  if (['update_available', 'downloading'].includes(state) && !pointless) return {step: 'prepare', label: `Download and prepare ${newer || 'the update'}`};
  if (state === 'downloaded' && !pointless) return {step: 'prepare', label: `Prepare ${newer || 'the update'}`};
  if (state === 'idle' && value.reason_kind === 'staged_discarded') return {step: 'prepare', label: 'Prepare the update again'};
  if (state === 'failed' && !pointless && (newer || value.origin !== 'check')) return {step: 'prepare', label: `Prepare ${newer || 'the update'} again`};
  return {step: 'check', label: 'Check for updates'};
}

/** What the updater found in the way, in plain words with what to do. Its check names are stable; its details are for logs. */
export function reasons(checks: unknown, jobs: unknown): {what: string; todo: string}[] {
  const found = (Array.isArray(checks) ? checks : []).map((check: Data) => {
    const detail = String(check?.detail || '');
    switch (check?.name) {
      case 'no capture or scan running': {
        const tools = [...new Set([...detail.matchAll(/(?:^|; )([\w.-]+(?: scan)?) \(pid/g)].map(m => m[1]))], monitors = [...detail.matchAll(/monitor interface ([\w.-]+) is up/g)].map(m => m[1]);
        return tools.length ? {what: `A capture or scan is running (${tools.join(', ')}).`, todo: 'Stop it where it was started: under Capture or Wi-Fi here, or in the WLAN Commander app.'}
          : {what: `A Wi-Fi radio is still listening${monitors.length ? ` (${monitors.join(', ')})` : ''}.`, todo: 'Stop the scan or capture in the WLAN Commander app and disconnect the app. If nothing uses the radio, restart the sensor and prepare the update again.'};
      }
      case 'no app session attached': return {what: 'The WLAN Commander app is connected to this sensor.', todo: 'Disconnect it in the app, or close the app.'};
      case 'power': return /lost power/i.test(detail) ? {what: 'This sensor lost its power or crashed just before its last start, so it does not rely on its power supply yet.', todo: 'Restart the sensor once with its normal power supply connected, then prepare the update again.'}
        : /USB host/i.test(detail) ? {what: 'The sensor gets its power from a phone or computer, which may not last through an update.', todo: 'Connect its own power supply. If it was off for a moment, prepare the update again.'}
        : /battery/i.test(detail) ? {what: 'The battery is too low for an update.', todo: 'Connect a power supply, or charge it above 40%.'}
        : {what: 'The sensor cannot tell that its power supply is connected.', todo: 'Connect its normal power supply.'};
      case 'staged image': case 'staged artifact present': case 'staged sha256 recorded': case 'staged sha256 unchanged': case 'staged signature still verifies':
        return {what: 'The prepared update is not complete any more.', todo: 'Prepare it again.'};
      default: return {what: 'One of the sensor’s own checks failed.', todo: 'Restart the sensor, then prepare the update again.'};
    }
  });
  for (const job of Array.isArray(jobs) ? jobs : []) if (typeof job === 'string') found.push({what: `${job} is running.`, todo: 'Stop it first.'});
  return found.filter((one, i) => found.findIndex(other => other.what === one.what) === i);
}

// --------------------------------------------------------------------------
// The restart: the sensor is away, every session ends, and this page has to carry on.
// Kept in the browser, for all of its tabs. After two hours nobody is waiting any more.

/** `back`: the new version gave up, and the next restart goes to the one before.
 *  `seen`: when the sensor last answered while no restart was due: the new version under its checks, or
 *  on its way back and still waiting for something to stop. */
export type Restart = {version: string; from: string; at: number; host?: string; back?: boolean; seen?: number};
const KEY = 'wc-update-restart', PATIENCE = 2 * 3600e3;
export function restartExpected(now = Date.now()): Restart | null {
  try {
    const value = JSON.parse(localStorage.getItem(KEY) || 'null');
    return value && typeof value.version === 'string' && typeof value.at === 'number' && now - value.at < PATIENCE && value.at - now < PATIENCE ? {from: '', ...value} : null;
  } catch {return null;}
}
export function expectRestart(value: Restart | null) {
  try {if (value) localStorage.setItem(KEY, JSON.stringify(value)); else localStorage.removeItem(KEY);} catch {/* private window: the page only says less */}
}

/** The sensor has restarted into the new version and checks it. One update restarts a second time, and that one is due. */
export function checking(value: Data, restart: Restart | null): boolean {
  return !!restart && !!value.trial && !value.going_back && value.reason_kind !== 'keeping_apps' && value.installed === restart.version;
}

/** While there is no answer. The times: a restart and its checks take 2 to 5 minutes; a version that hangs is given up after 45. */
export function waitingText(restart: Restart, now = Date.now()): UpdateText & {late: boolean} {
  const minutes = (now - restart.at) / 60000, before = restart.from ? `version ${restart.from}` : 'the previous version';
  if (restart.back && minutes < 10) return {late: false, title: `The sensor goes back to ${before}`, text: 'That takes 2 to 5 minutes. Leave it switched on. This page carries on by itself; you sign in again then.'};
  if (restart.back) return {late: true, title: 'The sensor has not come back', text: `Switch it off and on again. It then starts ${before}, with your files and settings.`};
  if (restart.seen && now - restart.seen < 6 * 60000) return {late: false, title: `Version ${restart.version} is still being checked`, text: `The sensor does not answer for the moment; it is busy. Leave it switched on. This page carries on by itself. If a check fails, the sensor goes back to ${before}.`};
  if (minutes < 6) return {late: false, title: `The sensor restarts into version ${restart.version}`, text: 'That takes 2 to 5 minutes. Leave it switched on. This page carries on by itself; you sign in again then.'};
  if (minutes < 55) return {late: true, title: 'This takes longer than usual', text: `If version ${restart.version} does not start properly, the sensor goes back to ${before} by itself. That can take up to 50 minutes in all. Leave it switched on.`};
  return {late: true, title: 'The sensor has not come back', text: `Switch it off and on again. It then starts ${before}, with your files and settings.`};
}
/** Whether the sensor serves another program than this tab runs: the tab was open over an update. */
export async function outdated(): Promise<boolean> {
  const mine = document.querySelector('script[type=module][src]')?.getAttribute('src');
  try {return !!mine && !(await (await fetch('/', {cache: 'no-store'})).text()).includes(mine);} catch {return false;}
}
/** On the sign-in page after it. */
export function signInText(): string {
  const restart = restartExpected();
  return restart ? `The sensor restarted for the update to ${restart.version}. Sign in to see whether the new version was kept.` : '';
}
/** How the restart ended, once the sensor knows; null while it does not. */
export function outcome(value: Data | null | undefined, restart: Restart | null): 'kept' | 'over' | null {
  if (!restart || !value || underWay(value)) return null;
  return value.installed === restart.version && value.last_update?.version !== restart.version ? 'kept' : 'over';
}
