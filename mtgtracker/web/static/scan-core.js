// Identify a card from a picture of it, with no model and no DOM: `find` is the way in. A card's fingerprint is 768
// bits: for each colour, the signs of its 255 lowest frequencies (a perceptual hash). A straight card differs from its
// own scan in about 110 of them and from any other card in 170 or more, but a shift of 3% ruins that. So the card's
// outline is found first (scan-outline.js) and the card straightened out, and then `identify` tries many small
// adjustments and keeps the best.
// scripts/scan_gallery.py makes the same fingerprints. Tested by tests/js/scan-core.test.mjs.

export const CARD_RATIO = 63 / 88;
// The picture `identify` takes: the card with a tenth of its width around it on every side.
export const PICTURE = { width: 384, height: 538 };
export const CARD = { width: 320, height: 448 }; // the card's size within it
export const WORDS = 24; // 32-bit words in a fingerprint, 8 for each of red, green and blue
const GRID = 64; // cells along each side of a card
const LOW = 16; // frequencies kept along each side
const KEEP = 400; // rows the quick pass leaves for the careful one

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

function bitsAt(rgba, at, colours, out) {
  for (const colour of colours) {
    for (let c = 0, k = 0; c < cells.length; c++) {
      let sum = 0;
      for (let s = 0; s < SAMPLES; s++) sum += rgba[at[k++] + colour];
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

function around(centre, turn, size, shift) {
  const places = [];
  for (const a of [0, -1, 1]) {
    for (const b of [0, -1, 1]) {
      for (const c of [0, -1, 1]) {
        for (const d of [0, -1, 1]) {
          places.push({
            turn: centre.turn + a * turn, size: centre.size + b * size, x: centre.x + c * shift, y: centre.y + d * shift,
          });
        }
      }
    }
  }
  return places;
}

// The nearest rows of the gallery (WORDS words each) to the card in the picture, nearest first, and where the
// card was. A quick pass compares only green at 81 coarse placements; a careful one takes the best placement
// and the KEEP nearest rows. `from` skips the coarse placements, for a card known to be about there.
export function identify(rgba, gallery, from = null) {
  const rows = gallery.length / WORDS;
  const places = from ? [from] : around({ turn: 0, size: 1, x: 0, y: 0 }, 3, 0.045, 9);
  const nearest = new Uint16Array(rows).fill(999);
  const print = new Uint32Array(WORDS);
  let place = places[0];
  let best = 999;
  for (const candidate of places) {
    fingerprint(rgba, candidate, [1], print);
    for (let row = 0, at = 0; row < rows; row++, at += WORDS) {
      const d = distance(print, 0, gallery, at, 8, 16);
      if (d < nearest[row]) nearest[row] = d;
      if (d < best) {
        best = d;
        place = candidate;
      }
    }
  }
  let kept = Array.from(nearest.keys());
  if (rows > KEEP) {
    const counts = new Uint32Array(1000);
    for (const d of nearest) counts[d]++;
    let cut = 0;
    for (let total = counts[0]; total < KEEP; total += counts[cut]) cut++;
    kept = kept.filter((row) => nearest[row] <= cut);
  }
  const final = new Map(kept.map((row) => [row, 999]));
  let found = place;
  best = 999;
  for (const candidate of around(place, 1.2, 0.018, 4)) {
    fingerprint(rgba, candidate, [0, 1, 2], print);
    for (const row of kept) {
      const d = distance(print, 0, gallery, row * WORDS);
      if (d < final.get(row)) final.set(row, d);
      if (d < best) {
        best = d;
        found = candidate;
      }
    }
  }
  const hits = [...final].map(([row, d]) => ({ row, distance: d })).sort((a, b) => a.distance - b.distance);
  return { hits, place: found };
}

const STRAIGHT = { turn: 0, size: 1, x: 0, y: 0 };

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
const PROMISING = 60; // green bits (of 255) that differ: near enough to look properly at once

// The nearest a row of the gallery comes to the card in `quad`, by a quick look: green only, two points a cell.
function glance(rgba, width, height, quad, gallery) {
  const [a, b, c, d, e, f, g, h] = perspective(quad);
  for (let row = 0, cell = 0; row < GRID; row++) {
    for (let col = 0; col < GRID; col++, cell++) {
      let sum = 0;
      for (const off of [0.25, 0.75]) {
        const u = (col + off) / GRID;
        const v = (row + off) / GRID;
        const w = g * u + h * v + 1;
        const x = Math.min(Math.max(Math.floor((a * u + b * v + c) / w), 0), width - 1);
        const y = Math.min(Math.max(Math.floor((d * u + e * v + f) / w), 0), height - 1);
        sum += rgba[(y * width + x) * 4 + 1];
      }
      cells[cell] = sum;
    }
  }
  colourBits(glance.print, 8);
  let near = 999;
  for (let at = 0; at < gallery.length; at += WORDS) {
    near = Math.min(near, distance(glance.print, 0, gallery, at, 8, 16));
  }
  return near;
}
glance.print = new Uint32Array(WORDS);

// Which of the outlines (quads, likeliest first) is a card the gallery knows: the hits as `identify` gives them and
// the quad of the whole card. Stops at the first that `enough` accepts, else gives the
// nearest. null if there are no outlines.
export function identifyOutlines(rgba, width, height, quads, gallery, enough) {
  let result = null;
  const look = ({ quad }) => {
    const picture = straighten(rgba, width, height, quad);
    const { hits, place } = identify(picture, gallery, STRAIGHT);
    const one = { hits, quad: adjusted(quad, place) };
    if (!result || one.hits[0].distance < result.hits[0].distance) result = one;
    return enough(one);
  };
  const rest = [];
  for (const found of quads) {
    const guesses = PARTS.map((part) => {
      const quad = whole(found, part);
      return { quad, near: glance(rgba, width, height, quad, gallery) };
    });
    const best = guesses.reduce((a, b) => (b.near < a.near ? b : a));
    if (best.near > PROMISING) rest.push(best);
    else if (look(best)) return result;
  }
  // None was promising: the best of them, though it's seldom a card. Looking at three costs a third of a second.
  if (rest.length) look(rest.reduce((a, b) => (b.near < a.near ? b : a)));
  return result;
}

// The card in the picture (RGBA bytes): its hits, its quad and `how` it was found. It looks where the last card was
// (`last`, a quad or null), then for outlines (`outlines`, scan-outline.js's), then in the `guide` (a quad), and stops
// at the first that `enough` accepts, else gives the nearest. The guide is slow and seldom needed, so once something
// was found it is only tried if `thorough`.
export function find(rgba, width, height, { gallery, last, guide, outlines, enough, thorough = true }) {
  const tries = [
    ['last', () => {
      if (!last) return null;
      const { hits, place } = identify(straighten(rgba, width, height, last), gallery, STRAIGHT);
      return { hits, quad: adjusted(last, place) };
    }],
    ['outline', () => {
      const quads = outlines(rgba, width, height).map(({ quad }) => quad);
      return identifyOutlines(rgba, width, height, quads, gallery, enough);
    }],
    ['guide', () => {
      const { hits, place } = identify(straighten(rgba, width, height, guide), gallery);
      return { hits, quad: adjusted(guide, place) };
    }],
  ];
  let best = null;
  for (const [how, look] of tries) {
    if (how === 'guide' && best && !thorough) break;
    const one = look();
    if (!one) continue;
    if (enough(one)) return { ...one, how };
    if (!best || one.hits[0].distance < best.hits[0].distance) best = { ...one, how };
  }
  return best;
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
export function byCard(hits, cards, n = 3) {
  const found = new Map();
  for (const { row, distance: d } of hits) {
    const card = cards[row];
    if (!found.has(card.oracle)) {
      if (found.size === n) continue;
      found.set(card.oracle, { name: card.name, distance: d, printings: [] });
    }
    const { printings } = found.get(card.oracle);
    if (!printings.some((p) => p.id === card.id)) printings.push({ ...card, distance: d });
  }
  return [...found.values()];
}
