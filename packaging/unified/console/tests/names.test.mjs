import assert from 'node:assert/strict';
import test from 'node:test';
import {boardName, jobText, radioChoices, radioUses, runState, stateText, waitingBytes} from '../src/names.ts';
import {checkText} from '../src/checks.ts';

const radios = [{resource: 'phy0', interfaces: ['wlan0'], driver: 'mt7925u'}, {resource: 'phy1', interfaces: ['wlan1']}, {resource: 'phy2', interfaces: ['wlan2'], driver: 'iwlwifi'}];
const names = (tool, jobs) => radioChoices(radios, tool, jobs).map(c => c.name), labels = (tool, jobs) => radioChoices(radios, tool, jobs).map(c => c.label);
const scan = {resources: ['phy0', 'tool-scanner']}, capture = {resources: ['phy2', 'tool-capture']};

test('a tool starts on a free radio, not on the one another tool uses', () => {
  const tool = {id: 'capture', radios: ['phy0', 'phy1'], free_radios: ['phy1']};
  assert.deepEqual(names(tool, [scan]), ['wlan1', 'wlan0']); assert.deepEqual(labels(tool, [scan]), ['wlan1', 'wlan0 · mt7925u · in use']);
  assert.deepEqual(names(tool, []), ['wlan0', 'wlan1']);
});
test('while a tool runs, its own radio comes first, and a radio that nobody uses is not called in use', () => {
  // What a sensor really answers: no radio is free for a tool that already runs (wc_capabilities.catalog).
  const tool = {id: 'capture', radios: ['phy0', 'phy1', 'phy2'], free_radios: []};
  assert.deepEqual(labels(tool, [scan, capture]), ['wlan2 · iwlwifi', 'wlan1', 'wlan0 · mt7925u · in use']);
});
test('maintenance holds every radio', () => {
  assert.deepEqual(labels({id: 'capture', radios: ['phy0', 'phy1'], free_radios: []}, [{resources: ['maintenance']}]), ['wlan0 · mt7925u · in use', 'wlan1 · in use']);
});
test('a capture that lost its power says so, and one that waits for room is counted', () => {
  const cut = {state: 'stopped', metadata: {result: {cut_off: true, packets: 5}}}, waits = {state: 'stopped', metadata: {result: {cut_off: true, waiting_bytes: 7}}};
  assert.equal(runState(cut), 'Ended by a power loss'); assert.equal(runState({state: 'completed', metadata: {}}), 'Completed'); assert.equal(waitingBytes([cut, waits, {state: 'failed'}]), 7); assert.equal(waitingBytes(), 0);
});
test('no internal name reaches the owner', () => {
  assert.equal(jobText({owner: 'Packet capture', resources: ['phy0', 'tool-capture']}, radios), 'Packet capture · wlan0');
  assert.equal(jobText({owner: 'Radio readiness check', resources: ['phy8']}, radios), 'Radio readiness check');
  assert.equal(boardName('raspberry-pi-5'), 'Raspberry Pi 5'); assert.equal(boardName('new-board'), 'new-board'); assert.equal(boardName('unknown'), 'Unknown board');
  assert.equal(radioUses(['IBSS', 'managed', 'AP', 'monitor', 'outside context of a BSS']), 'Can capture, join a network and open a test network');
  assert.equal(radioUses(['monitor']), 'Can capture'); assert.equal(radioUses([]), 'No known use'); assert.equal(stateText('waiting_for_time'), 'Waiting for time');
});
test('a ping by name without Internet says so, and not that the target is off', () => {
  assert.match(checkText({kind: 'ping', target: 'example.com', exit_code: 2, output: '/usr/bin/ping: example.com: System error'}).text, /could not look up the name example\.com.*Internet/);
});
