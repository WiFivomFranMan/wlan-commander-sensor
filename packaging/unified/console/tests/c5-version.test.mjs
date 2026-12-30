import assert from 'node:assert/strict';
import test from 'node:test';
import {boardVersion} from '../src/c5-version.ts';

const say = (version, ours = '2026.12.23') => boardVersion({serial: 'x', info: {firmware: 'airhorn-dev', version}}, ours);

test('only a newer board is asked about, and both versions are named', () => {
  for (const [on, ours] of [['2027.1.0', '2026.12.23'], ['2027.1.10', '2027.1.9'], ['2027.2.0', '2027.1.12'], ['2026.12.23', '2026.9.30'], ['2027.1.0+0123abc', '2026.12.23']]) {
    const {newer, text} = say(on, ours);
    assert.equal(newer, on); assert.ok(text.includes(on) && text.includes(ours), text);
  }
  for (const on of ['2026.12.23', '2026.12.23+0123abc', '2026.10.20', '2026.2.28', 'dev', '', undefined, 27]) assert.equal(say(on).newer, undefined, String(on));
});

test('the sentence says what happens', () => {
  assert.match(say('2026.12.23').text, /already has 2026\.12\.23/);
  assert.match(say('2026.11.26').text, /has 2026\.11\.26\. It gets 2026\.12\.23/);
  assert.match(say(undefined).text, /does not say its version/);
  assert.match(boardVersion({serial: 'x', reason: 'no answer'}, '2026.12.23').text, /experimental and replaces any other firmware/);
});

test('a silent board that was refused for the version in its flash can be asked about', () => {
  const refused = {phase: 'Nothing was written', board_version: '2027.1.0'}, silent = {serial: 'x', reason: 'no answer'};
  assert.equal(boardVersion(silent, '2026.12.23', refused).newer, '2027.1.0');
  assert.equal(boardVersion({serial: 'x', info: {firmware: 'airhorn-dev'}}, '2026.12.23', refused).newer, '2027.1.0');
  // Its own answer counts more than an old job, and another failure says nothing about the version.
  assert.equal(boardVersion({serial: 'x', info: {version: '2026.11.26'}}, '2026.12.23', refused).newer, undefined);
  assert.equal(boardVersion(silent, '2026.12.23', {...refused, phase: 'Update failed'}).newer, undefined);
  assert.equal(boardVersion(silent, '2026.12.23', {...refused, board_version: null}).newer, undefined);
});

test('nothing is said about a board in use, no board, or firmware without a version', () => {
  assert.equal(boardVersion({serial: 'x', busy: true, info: {version: '2027.1.0'}}, '2026.12.23'), null);
  assert.equal(boardVersion(undefined, '2026.12.23'), null);
  assert.equal(say('2027.1.0', null), null);
});
