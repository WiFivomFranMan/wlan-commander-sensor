import test from 'node:test';
import assert from 'node:assert/strict';
import {c5Channels,rfBudget,relativeSpectrum} from '../src/c5.ts';
test('traverse visits permitted channels once with a finite budget',()=>{
 assert.deepEqual(c5Channels['5'],[36,40,44,48,149,153,157,161,165]);
 assert.equal(rfBudget('traverse',1000,'24','fast',1000,1000,3),55000);
 assert.equal(rfBudget('traverse',1000,'5','slow',1000,1000,3),270000);
});
test('pulses omit final off gap and single burst uses chosen duration',()=>{
 assert.equal(rfBudget('pulse',1000,'24','fast',1000,2000,3),7000);
 assert.equal(rfBudget('single',30000,'24','fast',1000,1000,3),30000);
 assert.ok(rfBudget('pulse',1000,'24','fast',30000,30000,30)>600000);
});
test('C5 encoded FFT uses relative scale',()=>{
 assert.equal(relativeSpectrum('relative_encoded_fft'),true);
 assert.equal(relativeSpectrum('relative'),true);
 assert.equal(relativeSpectrum('dBm'),false);
});
