// Identify a card from a picture of it, with no model and no DOM. A card's fingerprint is 768 bits: for each
// colour, the signs of its 255 lowest frequencies (a perceptual hash). A straight card differs from its own
// scan in about 110 of them and from any other card in 180 or more, but a shift of 3% ruins that, so
// `identify` tries many placements of the card in the picture and keeps the best.
// scripts/scan_gallery.py makes the same fingerprints. Tested by tests/js/scan-core.test.mjs.

export const CARD_RATIO = 63 / 88;
// The picture `identify` takes: the guide with a tenth of its width around it on every side.
export const PICTURE = { width: 384, height: 538 };
export const CARD = { width: 320, height: 448 }; // the guide's size within it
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

// The guide with its margin, in the video's own pixels. The video is drawn with object-fit: cover, so it is
// scaled to fill the box and the overflow is cut off evenly on both sides.
export function pictureRect(guide, boxW, boxH, videoW, videoH) {
  const scale = Math.max(boxW / videoW, boxH / videoH);
  const width = (guide.width / scale) * (PICTURE.width / CARD.width);
  const height = (guide.height / scale) * (PICTURE.height / CARD.height);
  const centreX = (guide.x + guide.width / 2 - boxW / 2) / scale + videoW / 2;
  const centreY = (guide.y + guide.height / 2 - boxH / 2) / scale + videoH / 2;
  return { x: centreX - width / 2, y: centreY - height / 2, width, height };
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
// turned by `turn` degrees, `size` times the guide's size, and off its centre by x, y pixels.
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
fingerprint.at = new Int32Array(GRID * GRID * SAMPLES);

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
// and the KEEP nearest rows. `from` (the last frame's place) skips the coarse placements: a phone in a
// holder sees every card in the same spot.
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
