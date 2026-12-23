// Find a card's outline in a picture, with no library and no DOM. The strongest near-upright and near-level lines
// (a Hough transform of the edges) are paired up into four-sided shapes, and the ones with a card's proportions and
// with edges along all four sides are kept. It offers several, best first: a card is full of frames that look like
// cards too, and which one is the card is settled by the gallery (scan-core.js).
// Tested by tests/js/scan-outline.test.mjs. Corners go clockwise from the top left: [[x, y], …] in pixels.

const CARD_RATIO = 63 / 88;
const STEEPEST = 28; // degrees a side may lean: 20 for the card, the rest for the tilt
const LINES = 40; // kept in each direction
const ALIKE = 14; // of them with about the same lean, or a striped mat would take every place
const FAINT = 6; // smallest brightness step that counts as an edge
const CLEAR = 28; // and the one that counts fully
const RATIO_SLACK = 0.17; // how far a tilted card's proportions may be from 63:88
const SMALLEST = 0.3; // of the picture's height
const SAMPLES = 20; // along each side

// Halves the picture and softens it, one plane per colour.
function planes(rgba, width, height) {
  const w = width >> 1;
  const h = height >> 1;
  const out = [0, 1, 2].map(() => new Float32Array(w * h));
  for (let c = 0; c < 3; c++) {
    const raw = new Float32Array(w * h);
    for (let y = 0; y < h; y++) {
      for (let x = 0; x < w; x++) {
        const at = (y * 2 * width + x * 2) * 4 + c;
        raw[y * w + x] = (rgba[at] + rgba[at + 4] + rgba[at + width * 4] + rgba[at + width * 4 + 4]) / 4;
      }
    }
    for (let y = 1; y < h - 1; y++) {
      for (let x = 1; x < w - 1; x++) {
        const k = y * w + x;
        out[c][k] = (4 * raw[k] + 2 * (raw[k - 1] + raw[k + 1] + raw[k - w] + raw[k + w])
          + raw[k - w - 1] + raw[k - w + 1] + raw[k + w - 1] + raw[k + w + 1]) / 16;
      }
    }
  }
  return { w, h, out };
}

// Edge strengths, 0 to 1, for near-upright and near-level edges, thinned to a line, with each edge's lean.
function edges({ w, h, out }) {
  const upright = { strength: new Float32Array(w * h), lean: new Float32Array(w * h) };
  const level = { strength: new Float32Array(w * h), lean: new Float32Array(w * h) };
  const gx = new Float32Array(w * h);
  const gy = new Float32Array(w * h);
  for (let y = 2; y < h - 2; y++) {
    for (let x = 2; x < w - 2; x++) {
      const k = y * w + x;
      let best = 0;
      for (const p of out) {
        const dx = p[k + 1] - p[k - 1];
        const dy = p[k + w] - p[k - w];
        const size = dx * dx + dy * dy;
        if (size > best) {
          best = size;
          gx[k] = dx;
          gy[k] = dy;
        }
      }
    }
  }
  const limit = STEEPEST + 8;
  for (let y = 3; y < h - 3; y++) {
    for (let x = 3; x < w - 3; x++) {
      const k = y * w + x;
      const size = Math.hypot(gx[k], gy[k]);
      if (size < FAINT) continue;
      const across = Math.abs(gx[k]) > Math.abs(gy[k]);
      const step = across ? 1 : w;
      if (size < Math.hypot(gx[k - step], gy[k - step]) || size < Math.hypot(gx[k + step], gy[k + step])) continue;
      const lean = (across ? Math.atan(gy[k] / gx[k]) : Math.atan(-gx[k] / gy[k])) * (180 / Math.PI);
      if (Math.abs(lean) > limit) continue;
      const map = across ? upright : level;
      map.strength[k] = Math.min(1, size / CLEAR);
      map.lean[k] = lean;
    }
  }
  return { upright, level };
}

// A line is a lean in degrees and where it crosses the picture's middle row (upright) or column (level).
// Upright: x = at - tan(lean) * (y - h/2). Level: y = at + tan(lean) * (x - w/2).
function lines({ strength, lean }, w, h, isUpright) {
  const leans = 2 * STEEPEST + 1;
  const reach = 40; // a line may cross outside the picture
  const wide = (isUpright ? w : h) + 2 * reach;
  const votes = new Float32Array(leans * wide);
  const slope = Float32Array.from({ length: leans }, (_, i) => Math.tan(((i - STEEPEST) * Math.PI) / 180));
  for (let y = 3, k; y < h - 3; y++) {
    for (let x = 3; x < w - 3; x++) {
      k = y * w + x;
      if (!strength[k]) continue;
      const middle = Math.round(lean[k]) + STEEPEST;
      for (let i = Math.max(0, middle - 2); i <= Math.min(leans - 1, middle + 2); i++) {
        const at = (isUpright ? x + slope[i] * (y - h / 2) : y - slope[i] * (x - w / 2)) + reach;
        if (at >= 1 && at < wide - 2) {
          const low = Math.floor(at);
          votes[i * wide + low] += strength[k] * (low + 1 - at);
          votes[i * wide + low + 1] += strength[k] * (at - low);
        }
      }
    }
  }
  const found = [];
  while (found.length < LINES) {
    let best = 0;
    for (let k = 1; k < votes.length; k++) if (votes[k] > votes[best]) best = k;
    if (votes[best] < 12) break;
    const i = Math.floor(best / wide);
    const at = best % wide;
    found.push({ slope: slope[i], at: at - reach });
    const alike = found.filter((line) => Math.abs(line.slope - slope[i]) < 0.05).length;
    if (alike === ALIKE) votes.fill(0, Math.max(0, i - 2) * wide, Math.min(leans, i + 3) * wide);
    for (let a = Math.max(0, i - 4); a <= Math.min(leans - 1, i + 4); a++) {
      for (let b = Math.max(0, at - 3); b <= Math.min(wide - 1, at + 3); b++) votes[a * wide + b] = 0;
    }
  }
  return found;
}

const cross = (up, level, w, h) => {
  // x = up.at - up.slope * (y - h/2) and y = level.at + level.slope * (x - w/2)
  const y = (level.at + level.slope * (up.at + (up.slope * h) / 2 - w / 2)) / (1 + up.slope * level.slope);
  return [up.at - up.slope * (y - h / 2), y];
};

// How much of the side from a to b has an edge under it, less what goes on past its ends: a card's side stops.
function side({ strength }, w, h, a, b, isUpright) {
  let sum = 0;
  const step = isUpright ? 1 : w;
  const look = (t) => {
    const x = Math.round(a[0] + (b[0] - a[0]) * t);
    const y = Math.round(a[1] + (b[1] - a[1]) * t);
    if (x < 1 || y < 1 || x >= w - 1 || y >= h - 1) return 0;
    const k = y * w + x;
    return Math.max(strength[k], strength[k - step], strength[k + step]);
  };
  for (let s = 0; s < SAMPLES; s++) sum += look(0.06 + (0.88 * (s + 0.5)) / SAMPLES);
  let past = 0;
  for (const t of [-0.12, -0.08, -0.05, 1.05, 1.08, 1.12]) past += look(t);
  return sum / SAMPLES - (0.25 * past) / 6;
}

const length = (a, b) => Math.hypot(a[0] - b[0], a[1] - b[1]);

// Up to `n` outlines in the picture (RGBA bytes), the likeliest first.
export function outlines(rgba, width, height, n = 16) {
  const small = planes(rgba, width, height);
  const { w, h } = small;
  const { upright, level } = edges(small);
  const ups = lines(upright, w, h, true).sort((a, b) => a.at - b.at);
  const levels = lines(level, w, h, false).sort((a, b) => a.at - b.at);
  const found = [];
  for (let i = 0; i < ups.length; i++) {
    for (let j = i + 1; j < ups.length; j++) {
      const across = ups[j].at - ups[i].at;
      if (across < SMALLEST * h * CARD_RATIO * 0.8 || Math.abs(ups[i].slope - ups[j].slope) > 0.18) continue;
      for (let k = 0; k < levels.length; k++) {
        // The card is turned as one: the level sides lean as the upright ones do.
        if (Math.abs(levels[k].slope - (ups[i].slope + ups[j].slope) / 2) > 0.2) continue;
        for (let l = k + 1; l < levels.length; l++) {
          const down = levels[l].at - levels[k].at;
          if (down < SMALLEST * h || Math.abs(levels[k].slope - levels[l].slope) > 0.18) continue;
          if (Math.abs(across / down / CARD_RATIO - 1) > RATIO_SLACK * 2) continue;
          const quad = [
            cross(ups[i], levels[k], w, h), cross(ups[j], levels[k], w, h),
            cross(ups[j], levels[l], w, h), cross(ups[i], levels[l], w, h),
          ];
          const [top, right, bottom, left] = quad.map((p, q) => length(p, quad[(q + 1) % 4]));
          if (Math.abs((top + bottom) / (left + right) / CARD_RATIO - 1) > RATIO_SLACK) continue;
          if (Math.max(top / bottom, bottom / top, left / right, right / left) > 1.2) continue;
          if (quad.some(([x, y]) => x < -4 || y < -4 || x > w + 4 || y > h + 4)) continue;
          const sides = [
            side(level, w, h, quad[0], quad[1], false), side(upright, w, h, quad[1], quad[2], true),
            side(level, w, h, quad[3], quad[2], false), side(upright, w, h, quad[0], quad[3], true),
          ];
          const worst = Math.min(...sides);
          if (worst < 0.2) continue;
          found.push({ quad, score: (sides[0] + sides[1] + sides[2] + sides[3]) / 4 + worst / 2 });
        }
      }
    }
  }
  found.sort((a, b) => b.score - a.score);
  const kept = [];
  for (const one of found) {
    if (kept.length === n) break;
    const near = Math.max(3, length(one.quad[0], one.quad[1]) * 0.03);
    if (!kept.some((other) => other.quad.every((p, q) => length(p, one.quad[q]) < near))) kept.push(one);
  }
  return kept.map(({ quad, score }) => ({ score, quad: quad.map(([x, y]) => [x * 2 + 0.5, y * 2 + 0.5]) }));
}
