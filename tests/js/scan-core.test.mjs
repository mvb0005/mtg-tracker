// The scanner prototype's arithmetic (web/static/scan-core.js). Run by tests/test_scan.py, which copies it beside this file.
import assert from 'node:assert/strict';
import { test } from 'node:test';
import {
  byCard, CARD_RATIO, distance, fingerprint, guideRect, identify, light, PICTURE, pictureRect, WORDS,
} from './scan-core.mjs';

const near = (a, b, e = 1e-6) => assert.ok(Math.abs(a - b) < e, `${a} is not ${b}`);
const STRAIGHT = { turn: 0, size: 1, x: 0, y: 0 };

// A made-up card: soft coloured blobs, drawn into the picture at `place`.
function draw(seed, place = STRAIGHT) {
  let state = seed;
  const random = () => (state = (state * 16807) % 2147483647) / 2147483647;
  const blobs = Array.from({ length: 30 }, () => ({
    x: random(), y: random(), r: 0.05 + random() * 0.15, colour: [random(), random(), random()].map((c) => c * 200 - 60),
  }));
  const { width, height } = PICTURE;
  const rgba = new Uint8ClampedArray(width * height * 4);
  const turn = (-place.turn * Math.PI) / 180;
  for (let py = 0; py < height; py++) {
    for (let px = 0; px < width; px++) {
      const dx = (px - width / 2 - place.x) / place.size;
      const dy = (py - height / 2 - place.y) / place.size;
      const x = (dx * Math.cos(turn) - dy * Math.sin(turn)) / 320 + 0.5;
      const y = (dx * Math.sin(turn) + dy * Math.cos(turn)) / 448 + 0.5;
      const at = (py * width + px) * 4;
      const inside = x > 0 && x < 1 && y > 0 && y < 1;
      for (let c = 0; c < 3; c++) {
        let v = inside ? 90 : 20;
        if (inside) for (const b of blobs) v += b.colour[c] * Math.exp(-((x - b.x) ** 2 + (y - b.y) ** 2) / b.r ** 2);
        rgba[at + c] = v;
      }
      rgba[at + 3] = 255;
    }
  }
  return rgba;
}

test('the guide is card-shaped, centred and inside the box, wide or tall', () => {
  for (const [w, h] of [[390, 600], [900, 400]]) {
    const g = guideRect(w, h);
    near(g.width / g.height, CARD_RATIO);
    near(g.x * 2 + g.width, w);
    near(g.y * 2 + g.height, h);
    assert.ok(g.x >= 0 && g.y >= 0);
  }
});

test('the guide and its margin map to video pixels through object-fit: cover', () => {
  // A 1000x1000 video in a 200x400 box is shown at 0.4, with 100 CSS pixels cut off each side.
  const r = pictureRect({ x: 20, y: 88, width: 160, height: 224 }, 200, 400, 1000, 1000);
  near(r.width, 400 * 1.2);
  near(r.height, 560 * (538 / 448));
  near(r.x + r.width / 2, 500);
  near(r.y + r.height / 2, 500);
});

test('a card is found where it lies, among others, and the place carries to the next', () => {
  const cards = Array.from({ length: 12 }, (_, i) => draw(i + 1));
  const gallery = new Uint32Array(cards.length * WORDS);
  cards.forEach((card, i) => gallery.set(fingerprint(card, STRAIGHT), i * WORDS));
  const place = { turn: 3, size: 1.04, x: 9, y: -7 };
  const seen = draw(5, place);
  assert.ok(distance(fingerprint(seen, STRAIGHT), 0, gallery, 4 * WORDS) > 200, 'unaligned, it is lost');
  const { hits, place: found } = identify(seen, gallery);
  assert.equal(hits[0].row, 4);
  assert.ok(hits[0].distance < 90 && hits[1].distance > 200, JSON.stringify(hits.slice(0, 2)));
  assert.ok(Math.abs(found.turn - 3) < 1.5 && Math.abs(found.x - 9) < 5, JSON.stringify(found));
  assert.equal(identify(draw(9, place), gallery, found).hits[0].row, 8);
});

test('light: how bright, and how much is burnt out', () => {
  const quarter = Uint8ClampedArray.from({ length: 400 }, (_, i) => (i < 100 ? 255 : 0));
  assert.deepEqual(light(quarter), { brightness: 0.25, burnt: 0.25 });
});

test('hits group into cards, each with its printings', () => {
  const cards = [
    { id: 'a1', oracle: 'a', name: 'A' }, { id: 'b1', oracle: 'b', name: 'B' },
    { id: 'a2', oracle: 'a', name: 'A' }, { id: 'c1', oracle: 'c', name: 'C' },
  ];
  const out = byCard([0, 1, 2, 3].map((row) => ({ row, distance: row })), cards, 2);
  assert.deepEqual(out.map((c) => [c.name, c.printings.map((p) => p.id)]), [['A', ['a1', 'a2']], ['B', ['b1']]]);
});
