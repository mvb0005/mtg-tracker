// Finding a card's outline (web/static/scan-outline.js). Run by tests/test_scan.py, which copies it beside this file.
import assert from 'node:assert/strict';
import test from 'node:test';

import { outlines } from './scan-outline.mjs';

const WIDTH = 480;
const HEIGHT = 640;

// A picture of `value(x, y)` with four-sided shapes on it, each a flat colour with a darker frame inside.
function picture(value, shapes = []) {
  const rgba = new Uint8ClampedArray(WIDTH * HEIGHT * 4).fill(255);
  for (let y = 0; y < HEIGHT; y++) {
    for (let x = 0; x < WIDTH; x++) {
      let v = value(x, y);
      for (const { quad, shade } of shapes) {
        const inside = quad.every(([ax, ay], i) => {
          const [bx, by] = quad[(i + 1) % 4];
          return (bx - ax) * (y - ay) - (by - ay) * (x - ax) >= 0;
        });
        if (inside) v = shade;
      }
      rgba.fill(v, (y * WIDTH + x) * 4, (y * WIDTH + x) * 4 + 3);
    }
  }
  return rgba;
}

function cardAt(cx, cy, tall, degrees, pinch = 0) {
  const wide = (tall * 63) / 88;
  const [cos, sin] = [Math.cos((degrees * Math.PI) / 180), Math.sin((degrees * Math.PI) / 180)];
  return [[-1, -1], [1, -1], [1, 1], [-1, 1]].map(([a, b]) => {
    const x = (a * wide * (1 + b * pinch)) / 2;
    const y = (b * tall) / 2;
    return [cx + cos * x - sin * y, cy + sin * x + cos * y];
  });
}

const off = (found, quad) => Math.max(...found.map(([x, y], i) => Math.hypot(x - quad[i][0], y - quad[i][1])));
const DESK = () => 180;

test('a card is outlined wherever it lies, crooked or tilted, corners clockwise from the top left', () => {
  for (const place of [[240, 320, 500, 0], [150, 200, 270, 12], [245, 400, 380, -19], [250, 330, 450, 8, 0.05]]) {
    const quad = cardAt(...place);
    const [first] = outlines(picture(DESK, [{ quad, shade: 40 }]), WIDTH, HEIGHT);
    assert.ok(first && off(first.quad, quad) < 6, `${place}: ${JSON.stringify(first)}`);
  }
});

test('among stripes and beside another card, it is still in the list', () => {
  const quad = cardAt(200, 300, 340, -7);
  const other = cardAt(470, 420, 340, 50);
  const seen = picture((x, y) => (y % 40 < 20 ? 120 : 160), [{ quad: other, shade: 230 }, { quad, shade: 30 }]);
  assert.ok(outlines(seen, WIDTH, HEIGHT).some((one) => off(one.quad, quad) < 6));
});

test('a bare desk and a shape of other proportions have no outline', () => {
  assert.deepEqual(outlines(picture(DESK), WIDTH, HEIGHT), []);
  const square = [[90, 170], [390, 170], [390, 470], [90, 470]];
  assert.deepEqual(outlines(picture(DESK, [{ quad: square, shade: 40 }]), WIDTH, HEIGHT), []);
});

test('it never offers more than asked', () => {
  const seen = picture((x, y) => ((x >> 5) + (y >> 5)) % 2 * 120 + 60);
  assert.ok(outlines(seen, WIDTH, HEIGHT, 5).length <= 5);
});
