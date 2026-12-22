// The scanner's arithmetic, with no DOM: tested by tests/js/scan-core.test.mjs.

export const CARD_RATIO = 63 / 88;
export const INPUT = { width: 320, height: 448 }; // what the model was trained on
const MEAN = [0.485, 0.456, 0.406];
const STD = [0.229, 0.224, 0.225];

// The guide's rectangle in the box the video is shown in (CSS pixels): card-shaped and centred.
export function guideRect(boxW, boxH, fill = 0.86) {
  const height = Math.min(boxH * fill, (boxW * fill) / CARD_RATIO);
  const width = height * CARD_RATIO;
  return { x: (boxW - width) / 2, y: (boxH - height) / 2, width, height };
}

// The same rectangle in the video's own pixels. The video is drawn with object-fit: cover, so it is
// scaled to fill the box and the overflow is cut off evenly on both sides.
export function toVideoPixels(rect, boxW, boxH, videoW, videoH) {
  const scale = Math.max(boxW / videoW, boxH / videoH);
  return {
    x: (rect.x - (boxW - videoW * scale) / 2) / scale,
    y: (rect.y - (boxH - videoH * scale) / 2) / scale,
    width: rect.width / scale,
    height: rect.height / scale,
  };
}

// Canvas RGBA bytes to the model's input: RGB planes, ImageNet normalisation.
export function toTensor(rgba, out = new Float32Array((rgba.length / 4) * 3)) {
  const n = rgba.length / 4;
  for (let c = 0; c < 3; c++) {
    const scale = 1 / (255 * STD[c]);
    const shift = MEAN[c] / STD[c];
    for (let i = 0; i < n; i++) out[c * n + i] = rgba[i * 4 + c] * scale - shift;
  }
  return out;
}

// Cosine similarity of one query against every row of an int8 gallery (rows * dim), best first.
// Rows are unit vectors times `scale`, so the score is cosine to within rounding.
export function search(query, gallery, dim, scale, k) {
  let norm = 0;
  for (let i = 0; i < dim; i++) norm += query[i] * query[i];
  const unit = 1 / (Math.sqrt(norm) * scale);
  const best = [];
  for (let row = 0, at = 0; at < gallery.length; row++, at += dim) {
    let dot = 0;
    for (let i = 0; i < dim; i++) dot += query[i] * gallery[at + i];
    const score = dot * unit;
    if (best.length < k || score > best[best.length - 1].score) {
      let i = best.length;
      while (i > 0 && best[i - 1].score < score) i--;
      best.splice(i, 0, { row, score });
      if (best.length > k) best.pop();
    }
  }
  return best;
}

// The best `n` different cards among the hits, each with its printings found, best first.
export function byCard(hits, cards, n = 3) {
  const found = new Map();
  for (const { row, score } of hits) {
    const card = cards[row];
    if (!found.has(card.oracle)) {
      if (found.size === n) continue;
      found.set(card.oracle, { name: card.name, score, printings: [] });
    }
    const { printings } = found.get(card.oracle);
    if (!printings.some((p) => p.id === card.id)) printings.push({ ...card, score });
  }
  return [...found.values()];
}
