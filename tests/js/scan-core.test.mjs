// The scanner's arithmetic (web/static/scan-core.js). Run by tests/test_scan.py, which copies it beside this file.
import assert from 'node:assert/strict';
import { test } from 'node:test';
import {
  adjusted, byCard, CARD_RATIO, distance, find, fingerprint, guideRect, identify, judge, light, mapped, perspective,
  PICTURE, quickPrint, straighten, unpack, visibleRect, whole, WORDS,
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

const CARDS = Array.from({ length: 12 }, (_, i) => draw(i + 1));
const TABLE = new Uint32Array(CARDS.length * WORDS);
CARDS.forEach((card, i) => TABLE.set(fingerprint(card, STRAIGHT), i * WORDS));

// The server's part: every row, with the fingerprint asked about that is nearest to it.
function server(prints) {
  const asked = Array.from({ length: prints.length / WORDS }, (_, i) => i);
  const rows = CARDS.map((_, row) => {
    const far = asked.map((i) => distance(prints, i * WORDS, TABLE, row * WORDS));
    const nearest = Math.min(...far);
    const bytes = new Uint8Array(TABLE.buffer, row * WORDS * 4, WORDS * 4);
    return {
      id: `id${row}`, card: `card${row}`, name: `Card ${row}`, distance: nearest, asked: far.indexOf(nearest),
      print: btoa(String.fromCharCode(...bytes)),
    };
  }).sort((x, y) => x.distance - y.distance);
  return { rows, whole: rows.map((row) => row.card) };
}

const GUIDE = [[43, 67], [437, 67], [437, 573], [43, 573]];
const WRONG = [[20, 20], [200, 20], [200, 270], [20, 270]];
const nobody = () => assert.fail('no need to look it up');
const enough = (one) => judge(one).sure;

test('a crooked, tilted card is named from its outline, then followed without asking again', async () => {
  const quad = [[150, 120], [395, 185], [310, 520], [60, 445]];
  const seen = photograph(CARDS[6], quad, 480, 640);
  assert.ok(distance(quickPrint(seen, 480, 640, quad), 0, TABLE, 6 * WORDS) < 60);
  let sent = 0;
  const one = await find(seen, 480, 640, {
    guide: GUIDE, enough, outlines: () => [{ quad: WRONG, score: 1 }, { quad, score: 0.9 }],
    lookup: async (prints) => {
      sent = prints.length / WORDS;
      return server(prints);
    },
  });
  assert.equal(sent, 9); // two outlines, each as four things it may be, and the guide
  assert.deepEqual([one.how, judge(one).matches[0].name, judge(one).sure], ['outline', 'Card 6', true]);
  assert.deepEqual(one.shape, { quad: WRONG, score: 1 });
  const again = await find(seen, 480, 640, {
    last: one, guide: GUIDE, outlines: nobody, lookup: nobody, enough,
    still: ({ hits }) => hits[0].distance < 100,
  });
  assert.deepEqual([again.how, judge(again).matches[0].name], ['last', 'Card 6']);
  const gone = await find(photograph(CARDS[3], quad, 480, 640), 480, 640, {
    last: one, glance: true, guide: GUIDE, outlines: nobody, lookup: nobody, enough,
    still: ({ hits }) => hits[0].row === one.hits[0].row && hits[0].distance < 100,
  });
  assert.deepEqual([gone.how, judge(gone).sure, gone.shape], ['gone', false, null]);
});

test('the next card on a pile is found where the one before was, without an outline', async () => {
  const quad = [[90, 90], [390, 100], [384, 520], [84, 510]];
  const [before, now] = [CARDS[2], CARDS[3]].map((card) => photograph(card, quad, 480, 640));
  const asking = { guide: WRONG, outlines: () => [], lookup: async (prints) => server(prints), enough };
  const first = await find(before, 480, 640, { ...asking, outlines: () => [{ quad, score: 1 }] });
  const next = await find(now, 480, 640, {
    ...asking, last: first, spot: first.quad, still: ({ hits }) => first.hits[0].row === hits[0].row,
  });
  assert.deepEqual([next.how, judge(next).matches[0].name, next.shape], ['spot', 'Card 3', null]);
});

test('nothing like a card is an answer too', async () => {
  const one = await find(photograph(CARDS[0], GUIDE, 480, 640), 480, 640, {
    guide: GUIDE, outlines: () => [], lookup: async () => ({ rows: [], whole: [] }), enough,
  });
  assert.deepEqual([one.hits, one.quad, judge(one)], [[], null, { matches: [], sure: false, printing: null }]);
});

test('a card a little off its outline is found, and where it is', () => {
  const place = { turn: 1.2, size: 1.018, x: 4, y: -4 };
  const { hits, place: found } = identify(draw(5, place), TABLE);
  assert.equal(hits[0].row, 4);
  assert.ok(hits[0].distance < 90 && hits[1].distance > 200, JSON.stringify(hits.slice(0, 2)));
  assert.deepEqual(found, place);
});

test('a lookup keeps its fingerprints', () => {
  const { prints, cards, whole: all } = unpack(server(TABLE.slice(0, WORDS)));
  assert.equal(cards[0].name, 'Card 0');
  assert.deepEqual(prints.slice(0, WORDS), TABLE.slice(0, WORDS));
  assert.ok(all.has('card3'));
});

test('light: how bright, and how much is burnt out', () => {
  const quarter = Uint8ClampedArray.from({ length: 400 }, (_, i) => (i < 100 ? 255 : 0));
  assert.deepEqual(light(quarter), { brightness: 0.25, burnt: 0.25 });
});

// An answer with rows given as [card, printing, distance].
function answer(rows, complete = ['a', 'b']) {
  return {
    hits: rows.map(([, , d], row) => ({ row, distance: d })),
    known: { cards: rows.map(([card, id]) => ({ card, id, name: card.toUpperCase() })), whole: new Set(complete) },
  };
}

test('hits group into cards, each with its printings', () => {
  const out = byCard(answer([['a', 'a1', 0], ['b', 'b1', 1], ['a', 'a2', 2], ['a', 'a1', 3], ['c', 'c1', 4]]), 2);
  assert.deepEqual(out.map((c) => [c.name, c.printings.map((p) => p.id)]), [['A', ['a1', 'a2']], ['B', ['b1']]]);
});

test('a card is sure when it is near and the next card is well behind', () => {
  const sure = (...rows) => judge(answer(rows)).sure;
  assert.ok(sure(['a', 'a1', 175], ['b', 'b1', 205]));
  assert.ok(sure(['a', 'a1', 175], ['a', 'a2', 176])); // another printing is no rival
  assert.ok(!sure(['a', 'a1', 175], ['b', 'b1', 204]));
  assert.ok(!sure(['a', 'a1', 176]));
});

test('the printing is only set when no other printing comes near', () => {
  const printing = (rows, complete) => judge(answer(rows, complete)).printing?.id ?? null;
  assert.equal(printing([['a', 'a1', 100], ['a', 'a2', 130], ['b', 'b1', 220]]), 'a1');
  assert.equal(printing([['a', 'a1', 100], ['a', 'a2', 129]]), null); // a reprint with the same art
  assert.equal(printing([['a', 'a1', 100], ['b', 'b1', 220]]), 'a1'); // the only one there is
  assert.equal(printing([['a', 'a1', 100]], []), null); // the table lacks one of its printings
  assert.equal(printing([['a', 'a1', 190]]), null); // not even sure of the card
});
