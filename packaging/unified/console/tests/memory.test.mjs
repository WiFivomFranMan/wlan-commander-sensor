import test from 'node:test';
import assert from 'node:assert/strict';
import {assessMemory} from '../src/memory.ts';
const MiB = 2 ** 20;
test('capacity guidance tolerates RAM reserved on a 2 GB board', () => {
  assert.equal(assessMemory({MemTotal: 1969 * MiB, MemAvailable: 1500 * MiB}).smallDevice, false);
  const small = assessMemory({MemTotal: 970 * MiB, MemAvailable: 500 * MiB});
  assert.equal(small.smallDevice, true); assert.equal(small.state, 'normal');
});
test('availability includes reclaimable memory and low readings warn independently of board size', () => {
  const total = 1969 * MiB;
  assert.equal(assessMemory({MemTotal: total, MemAvailable: 400 * MiB}).state, 'normal');
  assert.equal(assessMemory({MemTotal: total, MemAvailable: 200 * MiB}).state, 'low');
  assert.equal(assessMemory({MemTotal: total, MemAvailable: 50 * MiB}).state, 'critical');
  assert.equal(assessMemory({MemTotal: total, MemAvailable: 0}).state, 'critical');
});
test('absent or invalid telemetry never claims memory is healthy or used is negative', () => {
  for (const reading of [null, {}, {MemTotal: 0, MemAvailable: 0}, {MemTotal: 1024, MemAvailable: -1}, {MemTotal: 1024, MemAvailable: 2048}, {MemTotal: Infinity, MemAvailable: 1}, {MemTotal: 1024, MemAvailable: NaN}]) {
    const result = assessMemory(reading); assert.equal(result.state, 'unknown'); assert.equal(result.used, undefined);
  }
});
