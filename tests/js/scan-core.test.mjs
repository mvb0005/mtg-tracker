// The scanner prototype's arithmetic (web/static/scan-core.js). Run by tests/test_scan.py, which copies it beside this file.
import assert from 'node:assert/strict';
import { test } from 'node:test';
import {
  adjusted, byCard, CARD_RATIO, distance, find, fingerprint, guideRect, identify, light, mapped, perspective, PICTURE,
  straighten, visibleRect, whole, WORDS,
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

test('the part of the video that shows follows object-fit: cover', () => {
  // A 1000x1000 video in a 200x400 box is shown at 0.4, with 100 CSS pixels cut off each side.
  assert.deepEqual(visibleRect(200, 400, 1000, 1000), { x: 250, y: 0, width: 500, height: 1000 });
  assert.deepEqual(visibleRect(400, 200, 1000, 1000), { x: 0, y: 250, width: 1000, height: 500 });
});

const TILTED = [[40, 30], [300, 60], [280, 470], [20, 400]];
const nearQuad = (a, b, e) => a.forEach((p, i) => p.forEach((v, k) => near(v, b[i][k], e)));
const UNIT = [[0, 0], [1, 0], [1, 1], [0, 1]];

test('a perspective map takes the corners of the card to the corners of the quad, in order', () => {
  const map = perspective(TILTED);
  nearQuad(UNIT.map(([u, v]) => mapped(map, u, v)), TILTED, 1e-6);
  const [cx, cy] = mapped(map, 0.5, 0.5); // the middle is where the diagonals cross
  const side = ([ax, ay], [bx, by]) => (bx - ax) * (cy - ay) - (by - ay) * (cx - ax);
  near(side(TILTED[0], TILTED[2]), 0, 1e-6);
  near(side(TILTED[1], TILTED[3]), 0, 1e-6);
});

test('the whole card follows from its frame', () => {
  const part = [0.1, 0.05, 0.9, 0.85];
  const map = perspective(TILTED);
  const frame = [[0.1, 0.05], [0.9, 0.05], [0.9, 0.85], [0.1, 0.85]].map(([u, v]) => mapped(map, u, v));
  nearQuad(whole(frame, part), TILTED, 1e-6);
});

test('an adjustment moves the quad with the card', () => {
  const quad = [[100, 100], [420, 100], [420, 548], [100, 548]]; // the card at the size of a straightened one
  nearQuad(adjusted(quad, STRAIGHT), quad, 1e-6);
  nearQuad(adjusted(quad, { ...STRAIGHT, x: 5, y: -3 }), quad.map(([x, y]) => [x + 5, y - 3]), 1e-6);
  const [a, b] = adjusted(quad, { ...STRAIGHT, turn: 10 });
  near((Math.atan2(b[1] - a[1], b[0] - a[0]) * 180) / Math.PI, 10, 1e-6);
});

// `card` (a straight picture) seen in a wider picture, its corners at `quad`.
function photograph(card, quad, width, height) {
  const rgba = new Uint8ClampedArray(width * height * 4).fill(20);
  const back = perspective(quad);
  // The inverse map, by solving the two equations for u and v at each pixel.
  const [a, b, c, d, e, f, g, h] = back;
  for (let y = 0; y < height; y++) {
    for (let x = 0; x < width; x++) {
      const [p, q, r, s] = [a - g * x, b - h * x, d - g * y, e - h * y];
      const det = p * s - q * r;
      const u = ((x - c) * s - q * (y - f)) / det;
      const v = (p * (y - f) - (x - c) * r) / det;
      if (u < 0 || u >= 1 || v < 0 || v >= 1) continue;
      const from = (Math.floor(45 + v * 448) * PICTURE.width + Math.floor(32 + u * 320)) * 4;
      for (let k = 0; k < 4; k++) rgba[(y * width + x) * 4 + k] = card[from + k];
    }
  }
  return rgba;
}

test('a crooked, tilted card is named from its outline, then from where it last was', () => {
  const cards = Array.from({ length: 12 }, (_, i) => draw(i + 1));
  const gallery = new Uint32Array(cards.length * WORDS);
  cards.forEach((card, i) => gallery.set(fingerprint(card, STRAIGHT), i * WORDS));
  const quad = [[150, 120], [395, 185], [310, 520], [60, 445]];
  const seen = photograph(cards[6], quad, 480, 640);
  assert.ok(distance(fingerprint(straighten(seen, 480, 640, quad), STRAIGHT), 0, gallery, 6 * WORDS) < 60);
  const guide = [[43, 67], [437, 67], [437, 573], [43, 573]];
  const enough = ({ hits }) => hits[0].distance <= 170;
  const how = (outlines, last = null) => {
    const one = find(seen, 480, 640, { gallery, last, guide, outlines, enough });
    return [one.how, one.hits[0].row === 6 && one.hits[0].distance <= 170];
  };
  const wrong = [[20, 20], [200, 20], [200, 270], [20, 270]];
  assert.deepEqual(how(() => [{ quad: wrong }, { quad }]), ['outline', true]);
  assert.deepEqual(how(() => assert.fail('no need to look again'), quad), ['last', true]);
  assert.equal(how(() => [])[1], false); // the guide is no use here
  const straight = photograph(cards[6], guide, 480, 640);
  const one = find(straight, 480, 640, { gallery, last: null, guide, outlines: () => [], enough });
  assert.deepEqual([one.how, one.hits[0].row], ['guide', 6]);
  const hurried = find(straight, 480, 640, {
    gallery, last: null, guide, outlines: () => [{ quad: wrong }], enough, thorough: false,
  });
  assert.equal(hurried.how, 'outline'); // the guide waits for the next frame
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
