import assert from 'node:assert/strict';
import test from 'node:test';
import {parseManualUTC} from '../src/clock-value.ts';
test('manual clock preserves exact UTC independently of the local timezone', () => {
  assert.equal(parseManualUTC('2026-10-17T18:00:00'), Date.UTC(2026,9,17,18));
  assert.equal(parseManualUTC('2028-02-29T23:59'), Date.UTC(2028,1,29,23,59));
});
test('manual clock rejects normalized dates, out-of-range years and timezone suffixes', () => {
  for (const value of ['2026-02-29T12:00:00','2028-02-30T12:00:00','2026-04-31T12:00:00','2026-10-17T24:00:00','2025-12-31T23:59:59','2100-01-01T00:00:00','2026-10-17 18:00:00','2026-10-17T18:00:00Z','2026-10-17T18:00:00-05:00','']) assert.throws(() => parseManualUTC(value), Error, value);
});
