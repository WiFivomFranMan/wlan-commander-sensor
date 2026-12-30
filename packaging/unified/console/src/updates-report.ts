/** The Software card without the Install button (wc_parts.py): the words of 2.1.62, unchanged but for naming the
 *  stable line. Installing starts in the WLAN Commander app; this page only tells what is going on. */
type Data = Record<string, any>;
export type UpdateText = {title: string; text: string; warning?: boolean};
const APP = 'Install it from the WLAN Commander app: open this sensor there and choose its update.';
const AGAIN = 'The sensor tries again by itself.';

const FAILED: Record<string, UpdateText> = {
  catalogue_unreachable: {title: 'Could not check for updates', text: `The sensor could not reach the list of updates. It needs Internet access for that; everything else works without. ${AGAIN}`},
  catalogue_invalid: {title: 'Could not check for updates', text: `The list of updates did not arrive in a usable form. A network that asks you to sign in first can cause this. ${AGAIN}`},
  download_failed: {title: 'The download stopped', text: `The connection was lost while the update was being downloaded. ${AGAIN}`},
  short_download: {title: 'The download stopped', text: `Only part of the update arrived. ${AGAIN}`},
  not_the_update: {title: 'The download was not the update', text: `Something on this network answered in place of the update server; a sign-in page for guests does that. ${AGAIN}`},
  no_space: {title: 'Not enough free storage for the update', text: 'Download the files you want to keep under Results, delete them there, then start the update again.'},
  busy: {title: 'Another update step is still running', text: 'Wait for it to finish, then look again.'},
  safety_check_failed: {title: 'The update did not start', text: 'The sensor checks power, storage and running jobs first, and one of those was not right. Stop captures and scans, connect the normal power supply, then start the update again.', warning: true},
};
const NOT_GENUINE: UpdateText = {title: 'The update was refused', text: 'Its signature or content did not match the published version, so nothing was installed. Start the update again to download a fresh copy.', warning: true};
for (const kind of ['hash_mismatch', 'signature_invalid', 'signature_missing', 'signature_unevidenced', 'chain_invalid', 'no_published_hash', 'verify_timeout']) FAILED[kind] = NOT_GENUINE;

export function updateText(value: Data | null | undefined): UpdateText {
  const state = value?.state, installed = value?.installed || 'this version', latest = value?.latest || 'A newer version';
  const done = value?.progress?.total > 0 ? ` ${Math.min(100, Math.floor(100 * value!.progress.done / value!.progress.total))}% so far.` : '';
  // Updaters up to 2.1.61 called this a refused downgrade, although nobody asked for one.
  if (value?.latest && (value.comparison === 'newer' || (state === 'downgrade_refused' && value.origin === 'check')))
    return {title: 'Up to date', text: `This sensor runs ${installed}, which is newer than the newest ${value.line === 'stable' ? 'stable' : 'published'} version, ${latest}. There is nothing to do.`};
  switch (state) {
    case 'up_to_date': return {title: 'Up to date', text: `${installed} is the newest published version.`};
    case 'update_available': return {title: `Version ${latest} is available`, text: APP};
    case 'downloading': return {title: `Downloading version ${latest}`, text: `You can keep using the sensor.${done}`};
    case 'downloaded': return {title: `Version ${latest} is downloaded`, text: APP};
    case 'verifying': return {title: `Checking version ${latest}`, text: 'The sensor checks that the download is genuine. Leave it switched on.'};
    case 'staging': return {title: `Preparing version ${latest}`, text: 'The update is being written beside the running version. Leave the sensor switched on; you can keep using it.'};
    case 'ready': return {title: `Version ${latest} is ready to install`, text: 'Installing restarts the sensor and takes a few minutes. Start it from the WLAN Commander app when no capture is running.'};
    case 'installing': return {title: `Installing version ${latest}`, text: 'The sensor restarts now. Leave it switched on. This page comes back by itself.'};
    case 'confirming': return {title: `Checking version ${latest} after the restart`, text: 'Leave the sensor switched on for a few minutes. If a check fails, it goes back to the previous version by itself.'};
    case 'committed': return {title: 'The update is finished', text: `This sensor now runs ${installed}.`};
    case 'reflash_required': return {title: `Version ${latest} needs the card to be written again`, text: 'This card was made before updates over the network were possible. Save your captures, then write the new image to the card. The guide is on wlancommander.com.', warning: true};
    case 'prerequisite_required':
      if (value?.reason_kind === 'trial_in_progress') return {title: 'The last update is still being checked', text: 'Wait a few minutes. The next update can start after that.'};
      return {title: `Version ${latest} cannot be installed from ${installed}`, text: 'The step is too large for an update over the network. Save your captures, then write the new image to the card. The guide is on wlancommander.com.', warning: true};
    case 'downgrade_refused': return {title: 'An older version was not installed', text: `The chosen version is older than ${installed}, so nothing was changed.`};
    case 'failed': return FAILED[value?.reason_kind] || (value?.origin === 'check' ? FAILED.catalogue_unreachable
      : {title: 'The update did not finish', text: `This sensor still runs ${installed}. Start the update again from the WLAN Commander app.`, warning: true});
    default: return {title: 'Not checked yet', text: 'The sensor looks for updates by itself a few minutes after it starts, and every six hours, when it has Internet access.'};
  }
}

/** An update that did not stay, in one sentence, without the updater's own check names. */
export function returnedText(last: Data | null | undefined): string {
  if (!last?.version) return '';
  return `The update to ${last.version} was not kept: the new version did not start, or did not pass its checks. The sensor went back to ${last.from_version || 'the previous version'} and nothing was lost. You can start the update again; if it happens twice, keep this version and tell WLAN Commander support.`;
}
