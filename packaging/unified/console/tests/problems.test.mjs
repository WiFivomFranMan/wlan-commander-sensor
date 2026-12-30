import assert from 'node:assert/strict';
import test from 'node:test';
import {missed, networkText, problemText, sentence, worthRetrying} from '../src/problems.ts';

test('no failure shows an owner a status code, JSON or a browser exception', () => {
  const texts = [401, 403, 404, 405, 409, 413, 422, 500, 502, 503, 504, 599].map(status => problemText(status, undefined));
  texts.push(problemText(500, 'Internal Server Error'), problemText(422, [{}]), problemText(422, [null]), problemText(422, []),
    networkText(new TypeError('Failed to fetch')), networkText(new TypeError('Load failed')), networkText(Object.assign(new Error('signal timed out'), {name: 'TimeoutError'})));
  for (const text of texts) {
    assert.match(text, /^[A-Z].*\.$/, text);
    assert.doesNotMatch(text, /[0-9]{3}|\[object|undefined|null|fetch|Error|Request failed|signal/i, text);
  }
});
test('a refused value is named with the limit it missed', () => {
  assert.equal(problemText(422, [{type: 'string_too_short', loc: ['body', 'password'], ctx: {min_length: 8}}]), 'Password needs at least 8 characters.');
  assert.equal(problemText(422, [{type: 'less_than_equal', loc: ['body', 'max_seconds'], ctx: {le: 900}}]), 'Max seconds must be 900 or less.');
  assert.equal(problemText(422, [{type: 'string_too_long', loc: ['body', 'ssid'], ctx: {max_length: 32}}]), 'SSID can have at most 32 characters.');
  assert.equal(problemText(422, [{type: 'something_new', loc: ['body', 'servers', 0, 'host']}]), 'Host is not valid. Check it and try again.');
});
test('the sensor’s own explanation is kept', () => {
  assert.equal(problemText(409, 'tool-capture is in use'), 'Tool-capture is in use');
  assert.equal(sentence('  enter a hostname '), 'Enter a hostname');
});
test('only a failure that can pass by itself is tried again', () => {
  for (const status of [undefined, 0, 500, 502, 503]) assert.equal(worthRetrying({status}), true, String(status));
  for (const status of [400, 401, 403, 404, 409, 422]) assert.equal(worthRetrying({status}), false, String(status));
});
test('one missed reading of a busy sensor is not shown, two in a row are', () => {
  const count = {current: 0};
  assert.equal(missed(count, {status: 503}), false); assert.equal(missed(count, {status: 0}), true);
  count.current = 0; assert.equal(missed(count, {status: 400}), true);
});
