import assert from 'node:assert/strict';
import test from 'node:test';

import { DEFAULTS, apply, controls, remember, remembered, zoomSteps } from './scan-camera.mjs';

const track = (capabilities, refuse = false) => ({
  calls: [],
  getCapabilities: () => capabilities,
  async applyConstraints(constraints) {
    this.calls.push(constraints);
    if (refuse) throw new Error('OverconstrainedError');
  },
});
const PHONE = { torch: true, zoom: { min: 1, max: 8, step: 0.1 }, focusMode: ['manual', 'continuous'], width: { max: 4000 } };

test('a phone starts with the flash on, 2x zoom and continuous focus, and nothing that Chrome refuses to mix in', async () => {
  const phone = track(PHONE);
  const set = { torch: true, zoom: 2, focusMode: 'continuous' };
  assert.deepEqual(await apply(phone, DEFAULTS), set);
  assert.deepEqual(phone.calls, [{ advanced: [set] }]);
});

test('changing the zoom keeps the flash as it was', () => {
  assert.equal(controls(PHONE, { torch: true, zoom: 3 }).torch, true);
  assert.equal(controls(PHONE, { torch: false, zoom: 3 }).torch, false);
});

test('a camera without controls is never asked', async () => {
  for (const camera of [track({}), track({ torch: false, focusMode: ['manual'] }), { applyConstraints: assert.fail }]) {
    assert.equal(await apply(camera, DEFAULTS), null);
    assert.equal(camera.calls?.length ?? 0, 0);
  }
});

test('flash without zoom, and zoom without flash', () => {
  assert.deepEqual(controls({ torch: true }, DEFAULTS), { torch: true });
  assert.deepEqual(controls({ zoom: { min: 1, max: 10 } }, DEFAULTS), { zoom: 2 });
});

test('a refusal is not an error', async () => {
  assert.equal(await apply(track(PHONE, true), DEFAULTS), null);
});

test('zoom steps stay within the range', () => {
  assert.deepEqual(zoomSteps({ zoom: { min: 0.5, max: 10 } }), [1, 1.5, 2, 3, 4]);
  assert.deepEqual(zoomSteps({ zoom: { min: 1, max: 1.8 } }), [1, 1.5]);
  assert.equal(controls({ zoom: { min: 1, max: 1.8 } }, { torch: true, zoom: 4 }).zoom, 1.5);
  assert.deepEqual(zoomSteps({ zoom: { min: 100, max: 400 } }), []); // a webcam's own units
  assert.deepEqual(zoomSteps({ zoom: { min: 1, max: 1 } }), []);
  assert.deepEqual(zoomSteps(), []);
});

test('the choices are remembered, and a broken or missing memory gives the defaults', () => {
  const store = new Map();
  const storage = { getItem: (k) => store.get(k) ?? null, setItem: (k, v) => store.set(k, v) };
  assert.deepEqual(remembered(storage), DEFAULTS);
  remember(storage, { torch: false, zoom: 3 });
  assert.deepEqual(remembered(storage), { torch: false, zoom: 3 });
  for (const broken of ['{', '7', '{"torch":"no","zoom":"big"}']) {
    store.set('scan-camera', broken);
    assert.deepEqual(remembered(storage), DEFAULTS);
  }
  const closed = { getItem() { throw new Error('denied'); }, setItem() { throw new Error('denied'); } };
  assert.deepEqual(remembered(closed), DEFAULTS);
  remember(closed, DEFAULTS);
});
