// The scanner prototype's arithmetic (web/static/scan-core.js). Run by tests/test_scan.py, which copies it beside this file.
import assert from 'node:assert/strict';
import { test } from 'node:test';
import { byCard, CARD_RATIO, guideRect, search, toTensor, toVideoPixels } from './scan-core.mjs';

const near = (a, b, e = 1e-6) => assert.ok(Math.abs(a - b) < e, `${a} is not ${b}`);

test('the guide is card-shaped, centred and inside the box, wide or tall', () => {
  for (const [w, h] of [[390, 600], [900, 400]]) {
    const g = guideRect(w, h);
    near(g.width / g.height, CARD_RATIO);
    near(g.x * 2 + g.width, w);
    near(g.y * 2 + g.height, h);
    assert.ok(g.x >= 0 && g.y >= 0);
  }
});

test('the guide maps to video pixels through object-fit: cover', () => {
  // A 1000x1000 video in a 200x400 box is shown at 0.4, with 100 CSS pixels cut off each side.
  const r = toVideoPixels({ x: 0, y: 0, width: 200, height: 400 }, 200, 400, 1000, 1000);
  assert.deepEqual(r, { x: 250, y: 0, width: 500, height: 1000 });
  // A box wider than the video cuts off the top and bottom instead.
  const wide = toVideoPixels({ x: 0, y: 0, width: 400, height: 200 }, 400, 200, 1000, 1000);
  assert.deepEqual(wide, { x: 0, y: 250, width: 1000, height: 500 });
});

test('pixels become RGB planes with ImageNet normalisation', () => {
  const t = toTensor(new Uint8ClampedArray([255, 0, 0, 255, 0, 255, 0, 255]));
  assert.equal(t.length, 6);
  near(t[0], (1 - 0.485) / 0.229, 1e-5); // red plane, red pixel
  near(t[1], -0.485 / 0.229, 1e-5);
  near(t[3], (1 - 0.456) / 0.224, 1e-5); // green plane, green pixel
});

test('search ranks by cosine and keeps k', () => {
  const gallery = Int8Array.from([100, 0, 0, 100, 71, 71]);
  const hits = search([2, 0.1], gallery, 2, 100, 2);
  assert.deepEqual(hits.map((h) => h.row), [0, 2]);
  near(hits[0].score, 2 / Math.hypot(2, 0.1), 1e-6);
});

test('hits group into cards, each with its printings', () => {
  const cards = [
    { id: 'a1', oracle: 'a', name: 'A' }, { id: 'b1', oracle: 'b', name: 'B' },
    { id: 'a2', oracle: 'a', name: 'A' }, { id: 'c1', oracle: 'c', name: 'C' },
  ];
  const out = byCard([0, 1, 2, 3].map((row) => ({ row, score: 1 - row / 10 })), cards, 2);
  assert.deepEqual(out.map((c) => [c.name, c.printings.map((p) => p.id)]), [['A', ['a1', 'a2']], ['B', ['b1']]]);
});
