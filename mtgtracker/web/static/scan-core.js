// Identify a card from a picture of it, with no model and no DOM: `find` is the way in. A card's fingerprint is 768
// bits: for each colour, the signs of its 255 lowest frequencies (a perceptual hash). A straight card differs from its
// own scan in about 110 of them and from any other card in 170 or more, but a shift of 3% ruins that. So the card's
// outline is found first (scan-outline.js), the fingerprints of the likely outlines are looked up in the server's table
// of every printing (`lookup`, which sends those bits and nothing else), and `identify` then tries many small
// adjustments against the few rows that came back and keeps the best.
// scripts/scan_table.py makes the same fingerprints. Tested by tests/js/scan-core.test.mjs.

export const CARD_RATIO = 63 / 88;
// The picture `identify` takes: the card with a tenth of its width around it on every side.
export const PICTURE = { width: 384, height: 538 };
export const CARD = { width: 320, height: 448 }; // the card's size within it
export const WORDS = 24; // 32-bit words in a fingerprint, 8 for each of red, green and blue
const GRID = 64; // cells along each side of a card
const LOW = 16; // frequencies kept along each side

// The guide's rectangle in the box the video is shown in (CSS pixels): card-shaped and centred.
export function guideRect(boxW, boxH, fill = 0.82) {
  const height = Math.min(boxH * fill, (boxW * fill) / CARD_RATIO);
  const width = height * CARD_RATIO;
  return { x: (boxW - width) / 2, y: (boxH - height) / 2, width, height };
}

// The part of the video that shows in the box, in the video's own pixels. It is drawn with object-fit: cover, so it
// is scaled to fill the box and the overflow is cut off evenly on both sides.
export function visibleRect(boxW, boxH, videoW, videoH) {
  const scale = Math.max(boxW / videoW, boxH / videoH);
  const width = boxW / scale;
  const height = boxH / scale;
  return { x: (videoW - width) / 2, y: (videoH - height) / 2, width, height };
}

const COSINE = new Float32Array(LOW * GRID);
for (let u = 0; u < LOW; u++) {
  for (let x = 0; x < GRID; x++) {
    COSINE[u * GRID + x] = Math.sqrt((u ? 2 : 1) / GRID) * Math.cos(((2 * x + 1) * u * Math.PI) / (2 * GRID));
  }
}

// Where each cell's six sample points are, from the card's centre.
const SAMPLES = 6;
const sampleX = new Float32Array(GRID * GRID * SAMPLES);
const sampleY = new Float32Array(GRID * GRID * SAMPLES);
for (let row = 0, k = 0; row < GRID; row++) {
  for (let col = 0; col < GRID; col++) {
    for (const fy of [1 / 6, 1 / 2, 5 / 6]) {
      for (const fx of [1 / 4, 3 / 4]) {
        sampleX[k] = ((col + fx) / GRID - 0.5) * CARD.width;
        sampleY[k++] = ((row + fy) / GRID - 0.5) * CARD.height;
      }
    }
  }
}

const cells = new Float32Array(GRID * GRID);
const half = new Float32Array(LOW * GRID);
const low = new Float32Array(LOW * LOW - 1);

// One colour's 256 bits (the last is always 0) into out[at..at+8].
function colourBits(out, at) {
  for (let u = 0; u < LOW; u++) {
    for (let x = 0; x < GRID; x++) {
      let sum = 0;
      for (let y = 0; y < GRID; y++) sum += COSINE[u * GRID + y] * cells[y * GRID + x];
      half[u * GRID + x] = sum;
    }
  }
  for (let u = 0, k = -1; u < LOW; u++) {
    for (let v = 0; v < LOW; v++, k++) {
      if (k < 0) continue; // the average brightness says nothing
      let sum = 0;
      for (let x = 0; x < GRID; x++) sum += half[u * GRID + x] * COSINE[v * GRID + x];
      low[k] = sum;
    }
  }
  const median = Float32Array.from(low).sort()[(low.length - 1) / 2];
  out.fill(0, at, at + 8);
  for (let k = 0; k < low.length; k++) if (low[k] > median) out[at + (k >> 5)] |= 1 << (k & 31);
}

// The fingerprint of the card if it sat at `place` in the picture (RGBA bytes, PICTURE's size):
// turned by `turn` degrees, `size` times its usual size, and off its centre by x, y pixels.
export function fingerprint(rgba, place, colours = [0, 1, 2], out = new Uint32Array(WORDS)) {
  const cos = Math.cos((place.turn * Math.PI) / 180) * place.size;
  const sin = Math.sin((place.turn * Math.PI) / 180) * place.size;
  const { width, height } = PICTURE;
  const at = fingerprint.at;
  for (let k = 0; k < at.length; k++) {
    const x = Math.floor(width / 2 + place.x + cos * sampleX[k] - sin * sampleY[k]);
    const y = Math.floor(height / 2 + place.y + sin * sampleX[k] + cos * sampleY[k]);
    at[k] = (Math.min(Math.max(y, 0), height - 1) * width + Math.min(Math.max(x, 0), width - 1)) * 4;
  }
  return bitsAt(rgba, at, colours, out);
}
fingerprint.at = new Int32Array(GRID * GRID * SAMPLES);

// The bits of cells that are each the sum of the same number of pixels, whose places in `rgba` are in `at`.
function bitsAt(rgba, at, colours, out) {
  const samples = at.length / cells.length;
  for (const colour of colours) {
    for (let c = 0, k = 0; c < cells.length; c++) {
      let sum = 0;
      for (let s = 0; s < samples; s++) sum += rgba[at[k++] + colour];
      cells[c] = sum;
    }
    colourBits(out, colour * 8);
  }
  return out;
}

// The perspective map that takes the unit square to `quad` (corners clockwise from the top left), as
// [a, b, c, d, e, f, g, h]: x = (a u + b v + c) / (g u + h v + 1), y = (d u + e v + f) / (g u + h v + 1).
export function perspective([[x0, y0], [x1, y1], [x2, y2], [x3, y3]]) {
  const sx = x0 - x1 + x2 - x3;
  const sy = y0 - y1 + y2 - y3;
  const det = (x1 - x2) * (y3 - y2) - (x3 - x2) * (y1 - y2);
  const g = (sx * (y3 - y2) - (x3 - x2) * sy) / det;
  const h = ((x1 - x2) * sy - sx * (y1 - y2)) / det;
  return [x1 - x0 + g * x1, x3 - x0 + h * x3, x0, y1 - y0 + g * y1, y3 - y0 + h * y3, y0, g, h];
}

export function mapped([a, b, c, d, e, f, g, h], u, v) {
  const w = g * u + h * v + 1;
  return [(a * u + b * v + c) / w, (d * u + e * v + f) / w];
}

// `quad` when what was found is only `part` of the card ([left, top, right, bottom], the card being 0 to 1).
export function whole(quad, [left, top, right, bottom]) {
  const map = perspective(quad);
  const u = (x) => (x - left) / (right - left);
  const v = (y) => (y - top) / (bottom - top);
  return [[0, 0], [1, 0], [1, 1], [0, 1]].map(([x, y]) => mapped(map, u(x), v(y)));
}

// The card inside `quad` straightened out, with the margin `identify` expects around it.
export function straighten(rgba, width, height, quad) {
  const map = perspective(quad);
  const out = new Uint8ClampedArray(PICTURE.width * PICTURE.height * 4);
  const left = (PICTURE.width - CARD.width) / 2;
  const top = (PICTURE.height - CARD.height) / 2;
  for (let py = 0, to = 0; py < PICTURE.height; py++) {
    for (let px = 0; px < PICTURE.width; px++, to += 4) {
      const [x, y] = mapped(map, (px + 0.5 - left) / CARD.width, (py + 0.5 - top) / CARD.height);
      const column = Math.min(Math.max(Math.floor(x), 0), width - 1);
      const at = (Math.min(Math.max(Math.floor(y), 0), height - 1) * width + column) * 4;
      out[to] = rgba[at];
      out[to + 1] = rgba[at + 1];
      out[to + 2] = rgba[at + 2];
      out[to + 3] = 255;
    }
  }
  return out;
}

function bitCount(v) {
  v -= (v >>> 1) & 0x55555555;
  v = (v & 0x33333333) + ((v >>> 2) & 0x33333333);
  return Math.imul((v + (v >>> 4)) & 0x0f0f0f0f, 0x01010101) >>> 24;
}

// Bits that differ between a and b, over words from..to of each.
export function distance(a, aAt, b, bAt, from = 0, to = WORDS) {
  let sum = 0;
  for (let w = from; w < to; w++) sum += bitCount(a[aAt + w] ^ b[bAt + w]);
  return sum;
}

const STRAIGHT = { turn: 0, size: 1, x: 0, y: 0 };

// STRAIGHT, and small turns, sizes and shifts around it.
const NUDGES = [];
for (const a of [0, -1, 1]) {
  for (const b of [0, -1, 1]) {
    for (const c of [0, -1, 1]) {
      for (const d of [0, -1, 1]) NUDGES.push({ turn: a * 1.2, size: 1 + b * 0.018, x: c * 4, y: d * 4 });
    }
  }
}

// How near each of the fingerprints (WORDS words each) comes to the card in the picture as it is nudged about, nearest
// first, and where the card was.
export function identify(rgba, prints) {
  const nearest = new Array(prints.length / WORDS).fill(999);
  const print = new Uint32Array(WORDS);
  let place = STRAIGHT;
  let best = 999;
  for (const candidate of NUDGES) {
    fingerprint(rgba, candidate, [0, 1, 2], print);
    for (let row = 0; row < nearest.length; row++) {
      const d = distance(print, 0, prints, row * WORDS);
      if (d < nearest[row]) nearest[row] = d;
      if (d < best) {
        best = d;
        place = candidate;
      }
    }
  }
  return { hits: ranked(nearest), place };
}

const ranked = (distances) => distances.map((d, row) => ({ row, distance: d })).sort((a, b) => a.distance - b.distance);

// `quad` once `identify` has found the card at `place` in the straightened picture of it.
export function adjusted(quad, place) {
  const map = perspective(quad);
  const cos = Math.cos((place.turn * Math.PI) / 180) * place.size;
  const sin = Math.sin((place.turn * Math.PI) / 180) * place.size;
  return [[-1, -1], [1, -1], [1, 1], [-1, 1]].map(([a, b]) => {
    const x = (a * CARD.width) / 2;
    const y = (b * CARD.height) / 2;
    const u = (place.x + cos * x - sin * y) / CARD.width + 0.5;
    return mapped(map, u, (place.y + sin * x + cos * y) / CARD.height + 0.5);
  });
}

// What an outline may be of: the card, its sleeve (1.5 mm larger), or the coloured frame inside a black border that
// can't be told from a dark table: today's, whose border is deeper at the bottom, or the older even one.
const PARTS = [[0, 0, 1, 1], [-0.024, -0.017, 1.024, 1.017], [0.04, 0.03, 0.96, 0.925], [0.045, 0.033, 0.955, 0.967]];
export const OUTLINES = 8; // looked up in a frame, each as every one of PARTS

const at = new Int32Array(GRID * GRID * 2);

// The fingerprint of the card in `quad` by a quick look, two points a cell.
export function quickPrint(rgba, width, height, quad, out = new Uint32Array(WORDS)) {
  const [a, b, c, d, e, f, g, h] = perspective(quad);
  for (let row = 0, k = 0; row < GRID; row++) {
    for (let col = 0; col < GRID; col++) {
      for (const off of [0.25, 0.75]) {
        const u = (col + off) / GRID;
        const v = (row + off) / GRID;
        const w = g * u + h * v + 1;
        const x = Math.min(Math.max(Math.floor((a * u + b * v + c) / w), 0), width - 1);
        const y = Math.min(Math.max(Math.floor((d * u + e * v + f) / w), 0), height - 1);
        at[k++] = (y * width + x) * 4;
      }
    }
  }
  return bitsAt(rgba, at, [0, 1, 2], out);
}

// The server's answer to a lookup as `find` uses it: its rows' cards, their fingerprints in one array, and the cards
// all of whose printings it can compare.
export function unpack({ rows, whole }) {
  const prints = new Uint32Array(rows.length * WORDS);
  const bytes = new Uint8Array(prints.buffer);
  rows.forEach((row, i) => bytes.set(Uint8Array.from(atob(row.print), (c) => c.charCodeAt(0)), i * WORDS * 4));
  return { cards: rows, prints, whole: new Set(whole) };
}

// The card in the picture (RGBA bytes): {hits, quad, known, how}, where `hits` are rows of `known` (as `unpack` gives
// it), empty if nothing in the picture is like a card in the table. It looks first where the last card was (`last`, an
// earlier answer), which needs no lookup: quickly first, since most frames show a card lying still, then closely. `still`
// says whether an answer will do. With `glance` the quick look is all there is: the answer is then 'gone' (`how`).
// Else it looks up the outlines found, the `spot` where the card before was (the next one on a pile has the same place,
// and often no outline of its own) and the `guide`, and looks closely at the two likeliest, stopping at the first that
// `enough` accepts. `shape` is then the likeliest outline ({quad, score}), if there was one.
export async function find(rgba, width, height, { last, glance = false, spot, guide, outlines, lookup, still, enough }) {
  const closely = (quad, known, how) => {
    const { hits, place } = identify(straighten(rgba, width, height, quad), known.prints);
    return { hits, quad: adjusted(quad, place), known, how };
  };
  if (last) {
    const print = quickPrint(rgba, width, height, last.quad);
    const quick = { hits: ranked(last.known.cards.map((_, row) => distance(print, 0, last.known.prints, row * WORDS))) };
    if (still({ ...quick, known: last.known })) return { ...quick, quad: last.quad, known: last.known, how: 'last' };
    if (glance) return { hits: [], quad: null, known: last.known, how: 'gone', shape: null };
    const one = closely(last.quad, last.known, 'last');
    if (still(one)) return one;
  }
  const looks = [];
  if (spot) looks.push({ quad: spot, how: 'spot' });
  const shapes = outlines(rgba, width, height, OUTLINES);
  for (const { quad } of shapes) {
    for (const part of PARTS) looks.push({ quad: whole(quad, part), how: 'outline' });
  }
  looks.push({ quad: guide, how: 'guide' });
  const prints = new Uint32Array(looks.length * WORDS);
  looks.forEach(({ quad }, i) => prints.set(quickPrint(rgba, width, height, quad), i * WORDS));
  const known = unpack(await lookup(prints));
  let best = { hits: [], quad: null, known, how: null };
  for (const i of [...new Set(known.cards.map((card) => card.asked))].slice(0, 2)) {
    const one = closely(looks[i].quad, known, looks[i].how);
    if (!best.hits.length || one.hits[0].distance < best.hits[0].distance) best = one;
    if (enough(one)) break;
  }
  return { ...best, shape: shapes[0] ?? null };
}

// The light in a picture (RGBA bytes): how bright it is, and how much of it is burnt out, both 0 to 1. There is no
// figure for blur because it hardly matters: the fingerprint only uses a card's coarsest detail.
export function light(rgba) {
  let sum = 0;
  let burnt = 0;
  for (let k = 1; k < rgba.length; k += 4) {
    sum += rgba[k];
    if (rgba[k] >= 250) burnt++;
  }
  const n = rgba.length / 4;
  return { brightness: sum / n / 255, burnt: burnt / n };
}

// The best `n` different cards among the hits, each with its printings found, nearest first.
export function byCard({ hits, known }, n = 3) {
  const found = new Map();
  for (const { row, distance: d } of hits) {
    const { card, name, id } = known.cards[row];
    if (!found.has(card)) {
      if (found.size === n) continue;
      found.set(card, { card, name, distance: d, printings: [] });
    }
    const { printings } = found.get(card);
    if (!printings.some((p) => p.id === id)) printings.push({ ...known.cards[row], row, distance: d });
  }
  return [...found.values()];
}

// Measured on simulated photos against a table of 15,632 faces: of 2,375 of known cards 89% were sure and none wrong;
// of 1,600 of unknown cards, or of none, none was sure. The lead over the next card does most
// of the work, and holds up as the table grows. A wrong printing of the right card once led by 20 bits.
const SURE = 175; // bits that may differ
const LEAD = 30; // bits the next card must be behind
const PRINTING_LEAD = 30; // bits the card's next printing must be behind
export const GUESS = 210; // past this a card isn't where it was: something covers it
export const OFFER = 190; // past this the nearest cards are chance, and not worth offering

// What to make of an answer from `find`: the nearest cards, whether the first is `sure`, and its `printing` if that is
// sure too. A reprint with the same art differs from the original in less than a photo's own noise, so then, or when
// the table can't compare all of the card's printings, it is null: better none than a wrong one.
export function judge(one) {
  const matches = byCard(one);
  const [first, second] = matches;
  const sure = Boolean(first) && first.distance <= SURE && (!second || second.distance - first.distance >= LEAD);
  if (!sure) return { matches, sure, printing: null };
  const [nearest, next] = first.printings;
  const clear = one.known.whole.has(first.card) && (!next || next.distance - nearest.distance >= PRINTING_LEAD);
  return { matches, sure, printing: clear ? nearest : null };
}
