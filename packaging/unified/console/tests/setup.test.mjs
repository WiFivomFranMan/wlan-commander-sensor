import assert from 'node:assert/strict';
import test from 'node:test';
import {passwordProblem, readSetupCode, takeSetupCode} from '../src/setup.ts';

const code = 'ABCDEFGHIJKLMNOPQRSTUVWXYZ';
function consume(hash) {
  const replacements = [];
  const value = takeSetupCode({hash, pathname: '/', search: ''},
    {replaceState: (...args) => replacements.push(args)});
  return {value, replacements};
}
test('QR code is consumed and removed from the URL', () => {
  assert.deepEqual(consume('#setup=' + code), {value: code, replacements: [[null, '', '/']]});
});
test('malformed setup fragments are removed without accepting a secret', () => {
  for (const hash of ['#setup=short', '#setup=' + '0'.repeat(26), '#setup=%3Cscript%3E']) {
    assert.deepEqual(consume(hash), {value: null, replacements: [[null, '', '/']]});
  }
});
test('normal console navigation is preserved', () => {
  assert.deepEqual(consume('#/device'), {value: null, replacements: []});
  assert.deepEqual(consume(''), {value: null, replacements: []});
});
test('a code typed in the groups a screen shows is accepted', () => {
  for (const typed of [code, 'ABCDEFGHI JKLMNOPQR STUVWXYZ', ' abcdefghi-jklmnopqr-stuvwxyz\n', 'Code: ' + code])
    assert.deepEqual(readSetupCode(typed), {code, problem: ''}, typed);
});
test('a wrong code says what is wrong with it before it costs an attempt', () => {
  assert.match(readSetupCode('ABCDEF').problem, /26 characters; this has 6/);
  assert.match(readSetupCode('0' + code.slice(1)).problem, /never contains 0, 1, 8 or 9/);
  assert.match(readSetupCode(code.slice(1) + '!').problem, /only letters and the digits 2 to 7/);
});
test('a password the sensor would refuse is never blamed on the code', () => {
  assert.match(passwordProblem('short', 'short'), /at least 8/);
  assert.match(passwordProblem('pass:word-long', 'pass:word-long'), /colon/);
  assert.match(passwordProblem('x'.repeat(129), 'x'.repeat(129)), /at most 128/);
  assert.match(passwordProblem('long-enough', 'different'), /not the same/);
  assert.equal(passwordProblem('pässwörd ✓ ok', 'pässwörd ✓ ok'), '');
});
