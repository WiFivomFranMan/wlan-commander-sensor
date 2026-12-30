import assert from 'node:assert/strict';
import test from 'node:test';
import {checking, checkProblem, expectRestart, nextStep, outcome, reasons, restartExpected, returnedText, signInText, situation, underWay, updateText, waitingText} from '../src/updates.ts';
import {checkText} from '../src/checks.ts';

const all = [undefined, null, {}, ...['idle', 'up_to_date', 'update_available', 'downloading', 'downloaded', 'verifying', 'staging', 'ready', 'installing',
  'confirming', 'committed', 'reflash_required', 'prerequisite_required', 'downgrade_refused', 'failed', 'a_new_state'].map(state => ({state, installed: '2.1.62', latest: '2.1.63'}))];
test('a sensor that is ahead of the published version is up to date, not refused', () => {
  for (const value of [{state: 'up_to_date', comparison: 'newer', reason_kind: 'newer_than_published'}, {state: 'downgrade_refused', origin: 'check', comparison: 'newer'}, {state: 'downgrade_refused', origin: 'check'}]) {
    const now = updateText({...value, installed: '2.1.62', latest: '2.1.60'});
    assert.equal(now.title, 'Up to date'); assert.match(now.text, /2\.1\.62, which is newer than the newest published version, 2\.1\.60\. There is nothing to do/); assert.ok(!now.warning);
  }
  assert.match(updateText({state: 'downgrade_refused', origin: 'install', installed: '2.1.62', latest: '2.1.60'}).title, /older version was not installed/);
});
test('no Internet is not a fault and says that the sensor tries again', () => {
  const now = updateText({state: 'failed', origin: 'check', reason_kind: 'catalogue_unreachable', installed: '2.1.62'});
  assert.match(now.text, /needs Internet access/); assert.match(now.text, /tries again by itself/); assert.ok(!now.warning);
});
test('every state and every failure has whole sentences without the updater’s own words', () => {
  const kinds = ['catalogue_unreachable', 'catalogue_invalid', 'download_failed', 'short_download', 'not_the_update', 'no_space', 'busy', 'safety_check_failed', 'hash_mismatch',
    'signature_invalid', 'trial_returned', 'io_error', 'check_failed', 'something_new', 'still_arriving', 'jobs_running', 'held', 'other_version', 'interrupted', 'no_restart', 'no_answer',
    'not_started', 'key_too_old', 'version_mismatch', 'data_read_only', 'staged_changed', 'restart_required', null].flatMap(reason_kind => ['check', 'install'].map(origin => ({state: 'failed', origin, reason_kind, installed: '2.1.62', latest: '2.1.63'})));
  for (const value of [...all, ...kinds]) {
    const {title, text} = updateText(value);
    assert.match(title, /^[A-Z][^_]+$/); assert.match(text, /^[^_]+\.$/);
    assert.doesNotMatch(title + text, /undefined|null|NaN|catalogue|tryboot|artifact|slot|partition/i, title + text);
  }
});
test('progress and an update that was not kept are told in numbers and versions', () => {
  assert.match(updateText({state: 'downloading', latest: '2.1.63', progress: {done: 50, total: 200}}).text, /25% so far/);
  assert.match(returnedText({version: '2.1.63', from_version: '2.1.62'}), /update to 2\.1\.63 was not kept.*back to 2\.1\.62/);
  assert.match(returnedText({version: '2.1.63', message: 'The update was not kept: the touchscreen does not start.'}), /the touchscreen does not start\. You can prepare/);
  assert.equal(returnedText(null), ''); assert.equal(returnedText({}), '');
});
const at = (state, extra = {}) => ({state, origin: 'install', installed: '2.1.62', latest: '2.1.63', prepared: null, trial: false, working: false, jobs: [], step: null, held: null, ...extra});
const step = (name, kind, extra = {}) => ({name, kind, running: false, version: '2.1.63', started_at_ms: 1000, checks: [], ...extra});
test('there is one next step in every state, and none while somebody works on it', () => {
  for (const [value, expected] of [
    [at('update_available'), 'prepare'], [at('downloading'), 'prepare'], [at('downloaded'), 'prepare'], [at('ready', {prepared: '2.1.63'}), 'install'],
    [at('up_to_date', {latest: '2.1.62'}), 'check'], [at('idle'), 'check'], [at('committed'), 'check'], [at('reflash_required'), 'check'], [at(undefined, {latest: undefined}), 'check'],
    [at('idle', {reason_kind: 'staged_discarded', latest: null}), 'prepare'], [at('failed', {reason_kind: 'trial_returned'}), 'prepare'], [at('failed', {reason_kind: 'interrupted'}), 'prepare'],
    [at('failed', {origin: 'check', reason_kind: 'catalogue_unreachable', latest: null}), 'check'], [at('failed', {origin: 'check', reason_kind: 'download_failed'}), 'prepare'],
    [at('failed', {origin: 'check', reason_kind: 'catalogue_unreachable', latest: null, prepared: '2.1.63'}), 'install'],          // no Internet is needed for that
    [at('failed', {reason_kind: 'key_too_old'}), 'check'], [at('failed', {reason_kind: 'no_restart', prepared: '2.1.63'}), null],
    [at('ready', {tier: 'package'}), 'check'], [at('verifying'), null], [at('staging'), null], [at('installing'), null], [at('confirming'), null], [at('up_to_date', {trial: true}), null],
    [at('downloaded', {step: step('prepare', undefined, {running: true})}), null], [at('downloaded', {working: true}), null], [null, null],
  ]) assert.equal(nextStep(value)?.step ?? null, expected, JSON.stringify(value));
  assert.equal(nextStep(at('downloaded', {latest: '2.1.64', prepared: '2.1.63'})).label, 'Prepare 2.1.64');                       // the newest one, not the one that waits
  assert.equal(nextStep(at('ready', {prepared: '2.1.63'})).label, 'Install 2.1.63…');
});
test('what stands in the way of the last step is said until it is tried again', () => {
  const full = situation(at('downloaded', {step: step('prepare', 'no_space')}));
  assert.match(full.title, /Not enough free storage/); assert.ok(full.problem);
  assert.match(situation(at('ready', {prepared: '2.1.63', step: step('prepare', 'no_space')})).title, /ready to install/);        // the app prepared it since then
  assert.match(situation(at('ready', {prepared: '2.1.63', step: step('preflight', 'safety_check_failed')})).title, /cannot restart for the update now/);
  assert.match(situation(at('ready', {prepared: '2.1.64', step: step('preflight', 'safety_check_failed')})).title, /2\.1\.64 is ready/);     // it was about another version
  assert.match(situation(at('ready', {prepared: '2.1.63', step: step('preflight', null)})).title, /2\.1\.63 is ready/);
  assert.match(situation(at('failed', {reason_kind: 'jobs_running', prepared: '2.1.63'})).title, /2\.1\.63 is ready/);
});
test('an update that has to be prepared again offers that, and names the version to throw away', () => {
  for (const [name, kind] of [['preflight', 'staged_changed'], ['install', 'staged_changed'], ['install', 'tryboot_failed']]) {
    const value = at('ready', {prepared: '2.1.63', step: step(name, kind)});
    assert.deepEqual(nextStep(value), {step: 'prepare', label: 'Prepare 2.1.63 again', version: '2.1.63'}, kind);
    assert.match(situation(value).text, /Prepare (it|the update) again/); assert.ok(situation(value).problem);
  }
  assert.equal(nextStep(at('ready', {prepared: '2.1.64', latest: '2.1.64', step: step('preflight', 'staged_changed')})).step, 'install');      // it was about the one before
  assert.equal(nextStep(at('update_available', {latest: '2.1.64', prepared: '2.1.63', step: step('preflight', 'staged_changed')})).version, undefined);   // the newer one replaces it
  assert.equal(nextStep(at('ready', {prepared: '2.1.63', step: step('preflight', 'safety_check_failed')})).step, 'install');
});
test('an update that is held without a question does not ask the owner to decide', () => {
  const held = {version: '2.1.63', conflicts: [{id: 'cache:tmux'}]}, value = at('failed', {reason_kind: 'held', step: step('prepare', 'held')});
  for (const say of [situation, updateText]) {assert.match(say({...value, held}).text, /Decide below/); assert.match(say(value).title, /did not finish/); assert.doesNotMatch(say(value).text, /below/);}
});
test('a new version that gave up says so, and what it waits for', () => {
  // The state itself may already be the next check's.
  for (const state of ['failed', 'up_to_date', undefined]) {
    const value = at(state, {trial: true, installed: '2.1.63', going_back: '2.1.63'}), busy = situation({...value, jobs: ['iperf3 server', 7]});
    assert.equal(situation(value).title, 'Version 2.1.63 did not pass its checks'); assert.match(situation(value).text, /few minutes/); assert.equal(nextStep(value), null);
    assert.match(busy.text, /waits for what is running now: iperf3 server\. Stop that/); assert.match(busy.text, /6 hours/); assert.doesNotMatch(busy.text, /few minutes/);
  }
  assert.match(situation(at('installing', {trial: true, reason_kind: 'keeping_apps', jobs: ['iperf3 server']})).text, /restarts twice.*iperf3 server/);
  assert.match(situation(at('confirming', {trial: true, installed: '2.1.63', jobs: ['iperf3 server']})).title, /Checking version 2\.1\.63/);      // nothing failed yet
});
test('a new version on trial is never called up to date', () => {
  // Its own first check finds nothing newer than itself.
  const trial = at('up_to_date', {trial: true, installed: '2.1.63'});
  assert.equal(situation(trial).title, 'Checking version 2.1.63 after the restart'); assert.ok(underWay(trial));
  assert.match(situation(at('failed', {prepared: '2.1.63', reason_kind: 'no_restart', step: step('install', 'no_restart')})).title, /did not restart/);
});
test('a check that failed says so also beside a prepared update, and not for ever', () => {
  const value = at('ready', {prepared: '2.1.63', checked_at_ms: 2000, step: step('check', 'catalogue_unreachable')});
  assert.match(checkProblem(value), /Could not check for updates/); assert.equal(checkProblem({...value, checked_at_ms: 200000}), '');
  assert.equal(checkProblem(at('failed', {origin: 'check', reason_kind: 'catalogue_unreachable', latest: null, checked_at_ms: 2000, step: step('check', 'catalogue_unreachable')})), '');   // the card says it already
});
test('every reason has what to do, and none has a process number, an address or a check’s own name', () => {
  const checks = [['no capture or scan running', 'tcpdump (pid 41); iw scan (pid 7); monitor interface mon0 is up'], ['no capture or scan running', 'monitor interface mon0 is up'], ['no app session attached', '0100A8C0:31415'],
    ['power', "on a USB host's power, which cannot be trusted through an update (x)"], ['power', 'on battery below 40% (battery=12) and no external power'], ['power', 'power supply present but not online (usb)'],
    ['staged sha256 unchanged', 'on disk ab, verified cd'], ['staged signature still verifies', 'x'], ['a new check', 'x']].map(([name, detail]) => ({name, detail}));
  const all = checks.map(check => reasons([check], [])[0]);
  assert.match(all[0].what, /tcpdump, iw scan/); assert.match(all[1].what, /still listening \(mon0\)/); assert.match(all[2].todo, /Disconnect it in the app/); assert.match(all[3].what, /phone or computer/); assert.match(all[4].what, /battery/);
  for (const {what, todo} of all) {assert.match(what, /^[A-Z].*\.$/); assert.match(todo, /^[A-Z].*\.$/); assert.doesNotMatch(what + todo, /pid|sha256|31415|staged|undefined/);}
  // A trial that crashed counts as a lost supply for one start of a Cubie A7Z.
  const lost = reasons([{name: 'power', detail: 'the last start of this sensor ended in a power loss or a crash; restart it once (the previous boot lost power after lifting the cap)'}], [])[0];
  assert.match(lost.what, /lost its power or crashed/); assert.match(lost.todo, /^Restart the sensor once .*then prepare the update again/);
  assert.deepEqual(reasons(null, ['Packet capture', 7]), [{what: 'Packet capture is running.', todo: 'Stop it first.'}]);
  assert.equal(reasons([checks[6], checks[7]], []).length, 1);
});
test('a restart is remembered in this browser until the sensor says how it ended', () => {
  const kept = new Map(); globalThis.localStorage = {getItem: k => kept.get(k) ?? null, setItem: (k, v) => kept.set(k, v), removeItem: k => kept.delete(k)};
  assert.equal(restartExpected(), null); assert.equal(signInText(), '');
  expectRestart({version: '2.1.63', from: '2.1.62', at: Date.now()});
  assert.match(signInText(), /restarted for the update to 2\.1\.63.*whether the new version was kept/);
  const waiting = restartExpected();
  assert.equal(outcome(at('confirming', {trial: true, installed: '2.1.63'}), waiting), null);
  assert.equal(outcome(at('committed', {installed: '2.1.63'}), waiting), 'kept');
  assert.equal(outcome(at('failed', {reason_kind: 'trial_returned', last_update: {version: '2.1.63'}}), waiting), 'over');
  assert.equal(outcome(at('ready', {prepared: '2.1.63'}), waiting), 'over');              // refused: nothing restarted
  assert.equal(outcome(at('committed', {installed: '2.1.63'}), null), null);
  assert.equal(restartExpected(Date.now() + 3 * 3600e3), null);                         // nobody waits that long
  for (const broken of ['', '{', '[]', '7', '{"version":7,"at":1}']) {kept.set('wc-update-restart', broken); assert.equal(restartExpected(), null, broken);}
  delete globalThis.localStorage; assert.equal(restartExpected(), null); expectRestart(waiting);      // a browser without it
});
test('the wait says more the longer it takes, and what to do at the end', () => {
  const after = minutes => waitingText({version: '2.1.63', from: '2.1.62', at: 0}, minutes * 60000);
  assert.match(after(1).text, /2 to 5 minutes/); assert.ok(!after(1).late); assert.match(after(20).text, /goes back to version 2\.1\.62 by itself/);
  const back = (minutes, from = '2.1.62') => waitingText({version: '2.1.63', from, at: 0, back: true}, minutes * 60000);
  assert.match(back(1).title, /goes back to version 2\.1\.62$/); assert.match(back(1, '').title, /goes back to the previous version$/); assert.ok(back(12).late); assert.match(back(12).text, /off and on again/);
  assert.match(after(70).text, /Switch it off and on again/); assert.match(waitingText({version: '2.1.63', from: '', at: 0}, 4e6).text, /the previous version/);
});
test('a network check says whether it worked', () => {
  assert.deepEqual(checkText({kind: 'ping', target: 'x.test', exit_code: 0, output: '4 received'}), {ok: true, text: 'x.test answered.'});
  assert.equal(checkText({kind: 'ping', target: 'x.test', exit_code: 1, output: '0 received'}).ok, false);
  assert.match(checkText({kind: 'ping', target: 'x.test', exit_code: 2, output: 'ping: x.test: Temporary failure in name resolution'}).text, /name x\.test was not found/);
  assert.match(checkText({kind: 'dns', target: 'x.test', exit_code: 0, output: ''}).text, /no DNS record/);
  assert.match(checkText({kind: 'dns', target: 'x.test', exit_code: 9, output: ';; no servers could be reached'}).text, /DNS server did not give an answer/);
  // Without Internet the sensor's own resolver answers SERVFAIL: that is not a missing record.
  assert.match(checkText({kind: 'dns', target: 'x.test', exit_code: 0, output: '', dns_status: 'SERVFAIL'}).text, /DNS server did not give an answer/);
  assert.match(checkText({kind: 'dns', target: 'x.test', exit_code: 0, output: '', dns_status: 'NXDOMAIN'}).text, /no DNS record/);
  assert.match(checkText({kind: 'trace', target: '192.0.2.1', exit_code: 1, output: 'connect: Network is unreachable'}).text, /no network connection/);
});

test('a new version under its checks is not told as restarting', () => {
  const restart = {version: '2.1.63', from: '2.1.62', at: 1000};
  const trial = {trial: true, installed: '2.1.63', state: 'confirming'};
  assert.ok(checking(trial, restart));
  for (const not of [{...trial, installed: '2.1.62'}, {...trial, going_back: '2.1.63'}, {...trial, reason_kind: 'keeping_apps'}, {...trial, trial: false}])
    assert.equal(checking(not, restart), false, JSON.stringify(not));
  assert.equal(checking(trial, null), false);
  const seen = {...restart, seen: 1000 + 8 * 60000};
  assert.equal(waitingText(seen, seen.seen + 30000).title, 'Version 2.1.63 is still being checked');
  assert.match(waitingText(seen, seen.seen + 30000).text, /goes back to version 2\.1\.62/);
  // Silent for longer than a check takes, and it is the same worry as before.
  assert.equal(waitingText(seen, seen.seen + 7 * 60000).title, 'This takes longer than usual');
  assert.equal(waitingText({...seen, back: true}, seen.seen + 30000).title, 'The sensor goes back to version 2.1.62');
});
