import assert from 'node:assert/strict';
import test from 'node:test';
import {beforeJoin, betterWay, changeText, channelRules, internetText, joinable, joinProblem, needsNetwork, networkLine, way, why} from '../src/wifi-text.ts';

const address = 'https://wc-a7z-000001.local/';
const status = {saved: {name: 'Home', password: true}, arrived: 'wifi', address, connections: [{kind: 'wifi', address: '192.0.2.5'}]};
const change = (state, more = {}) => ({id: 'x', state, name: 'Office', previous: 'Home', under_way: !['kept', 'returned'].includes(state), seconds_left: 250, confirm: 'auto', from: 'wifi', ...more});
const all = value => JSON.stringify(value);

test('an owner on the Wi-Fi network is told before Join that the page goes away and where the sensor will be', () => {
  const text = beforeJoin(status, 'Office').join(' ');
  assert.match(text, /leaves “Home” and joins “Office”/);
  assert.match(text, /This page then loses the sensor/);
  assert.ok(text.includes(address));
  assert.match(text, /within 5 minutes, it goes back to “Home” by itself/);
});
test('an owner on the cable is not told that the page goes away', () => {
  for (const arrived of ['usb', 'ethernet', 'screen']) {
    const text = beforeJoin({...status, arrived}, 'Office').join(' ');
    assert.match(text, /stays connected/); assert.doesNotMatch(text, /loses|5 minutes/);
  }
  assert.match(beforeJoin({...status, arrived: 'tailscale'}, 'Office').join(' '), /comes back by itself/);
  assert.match(beforeJoin({...status, saved: null, arrived: 'usb'}, 'Office').join(' '), /without Wi-Fi again, as it is now/);
});
test('a cable that is connected too is offered as the easy way, by its address', () => {
  assert.equal(betterWay(status), null);
  const usb = {kind: 'usb', address: '198.18.42.1'}, wired = {kind: 'ethernet', address: '2001:db8::5'};
  assert.equal(betterWay({...status, connections: [usb]}).url, 'https://198.18.42.1/');
  assert.equal(betterWay({...status, connections: [usb, wired]}).url, 'https://[2001:db8::5]/');
  assert.equal(betterWay({...status, arrived: 'usb', connections: [usb]}), null);
});
test('a page that lost the sensor says that this is expected, what to do, and when the sensor is back', () => {
  for (const state of ['starting', 'joining', 'address', 'joined']) {
    const told = changeText(change(state), false, address);
    assert.match(told.text, /expected/); assert.match(told.steps.join(' '), /Connect this device to “Office” too.*sign in.*went back to “Home”/);
  }
  assert.match(changeText(change('joining', {previous: null, from: 'usb'}), false, address).steps.at(-1), /USB cable still works/);
  assert.doesNotMatch(changeText(change('joining', {from: 'tailscale'}), false, address).steps.join(' '), /Connect this device/);
});
test('the end of a change says where the sensor is and why', () => {
  const kept = changeText(change('kept', {address: '192.0.2.9'}), true, address);
  assert.equal(kept.tone, 'good'); assert.match(kept.title, /now on “Office”/); assert.ok(kept.text.includes('https://192.0.2.9/'));
  const back = changeText(change('returned', {reason: 'password'}), true, address);
  assert.equal(back.tone, 'bad'); assert.match(back.title, /back on “Home”/); assert.match(back.text, /did not accept the password/);
  assert.match(changeText(change('returned', {reason: 'password', previous: null}), true, address).title, /not on a Wi-Fi network/);
});
test('keeping is asked on a cable when it proves nothing, with the time that is left', () => {
  const told = changeText(change('joined', {confirm: 'ask', address: '192.0.2.9'}), true, address);
  assert.equal(told.tone, 'ask'); assert.match(told.text, /goes back to “Home” in about 5 minutes/);
  assert.match(changeText(change('joined', {confirm: 'ask', seconds_left: 20}), true, address).text, /less than a minute/);
});
test('a network with a sign-in page and one without Internet are named', () => {
  assert.match(internetText('sign-in'), /The sensor cannot do that/); assert.match(internetText('no'), /no Internet access/); assert.equal(internetText('yes'), '');
});
test('every reason of the sensor has its own sentence, and an unknown one is no code on the page', () => {
  const reasons = ['password', 'likely-password', 'not-found', 'refused', 'no-address', 'not-confirmed', 'lost', 'cancelled', 'stopped', 'enterprise', 'old', 'needs-password', 'no-password'];
  assert.equal(new Set(reasons.map(reason => why(reason, 'Office'))).size, reasons.length);
  assert.match(why('likely-password', 'Office'), /Most likely the password is wrong/);
  assert.equal(why('something_new', 'Office'), why('stopped', 'Office'));
});
test('the list says what a network needs, and offers only what the sensor can join', () => {
  const line = more => networkLine({signal_dbm: -55, bands: ['2.4', '5'], access_points: 2, protection: '', ...more});
  assert.equal(line({kind: 'password', protection: 'WPA2 and WPA3'}), 'Password · WPA2 and WPA3 · Strong signal · 2.4 and 5 GHz · 2 access points');
  assert.match(line({kind: 'open', access_points: 1}), /^Open: no password · Strong signal · 2\.4 and 5 GHz$/);
  assert.match(line({kind: 'open', protection: 'Encrypted'}), /^No password, but encrypted/);
  assert.match(line({kind: 'enterprise'}), /not supported here/);
  assert.deepEqual(['open', 'password', 'enterprise', 'old'].map(kind => joinable({kind})), [true, true, false, false]);
});
test('only a sensor that has no other way into the network is told to choose one', () => {
  const fresh = {supported: true, radio: true, saved: null, connections: [{kind: 'usb'}]};
  assert.equal(needsNetwork(fresh), true); assert.equal(needsNetwork({...fresh, connections: [{kind: 'usb'}, {kind: 'ethernet'}]}), false);
  assert.equal(needsNetwork({...fresh, saved: {name: 'Home'}}), false); assert.equal(needsNetwork({...fresh, supported: false}), false);
});
test('the country is named, and a missing one is said', () => {
  assert.match(channelRules('US'), /rules for United States/); for (const none of [null, '', '00', 'x']) assert.match(channelRules(none), /no country set/);
});
test('a name or password the sensor would refuse is refused here, in words', () => {
  assert.equal(joinProblem('Bob\'s "5G" ☕', 'correct horse'), ''); assert.equal(joinProblem(null, ''), '');
  assert.match(joinProblem(' ', ''), /Type the name/); assert.match(joinProblem('x'.repeat(33), ''), /too long/); assert.match(joinProblem('☕'.repeat(11), ''), /too long/);
  assert.match(joinProblem(null, 'short'), /8 to 63/); assert.match(joinProblem(null, 'é'.repeat(32)), /8 to 63/); assert.match(joinProblem(null, 'with"a quote'), /double quote/);
});
test('no text repeats a code or a missing value', () => {
  const texts = ['starting', 'joining', 'address', 'joined', 'kept', 'returning', 'returned'].flatMap(state => [true, false].flatMap(reachable => ['auto', 'ask'].map(confirm => changeText(change(state, {confirm, previous: null, address: null, reason: null, seconds_left: null, internet: null}), reachable, address))));
  assert.doesNotMatch(all(texts), /undefined|null|NaN|\[object/); assert.equal(way('new'), 'another connection');
});
