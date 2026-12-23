// The camera's flash, zoom and focus, for scan.js. What a browser offers varies, so everything here is optional:
// a control the camera doesn't report is left alone, and its button stays hidden.

// 2x: a card that fills the guide at 1x is about 10 cm from the phone, closer than many main cameras can focus.
// Zooming lets the phone sit about twice as far away for the same picture.
export const DEFAULTS = { torch: true, zoom: 2 };
const STEPS = [1, 1.5, 2, 3, 4];

// The zoom steps to offer, or [] if the camera can't zoom. Phones report zoom as a factor (1 to 8, say); some
// webcams report other units (100 to 400), where "2x" means nothing.
export function zoomSteps({ zoom } = {}) {
  if (!zoom || !(zoom.min <= 1 && zoom.max > 1)) return [];
  return STEPS.filter((step) => step <= zoom.max);
}

// The offered step nearest the one wanted: a saved 4x may come from another camera.
export function nearestStep(steps, wanted) {
  return steps.reduce((best, step) => (Math.abs(step - wanted) < Math.abs(best - wanted) ? step : best), steps[0]);
}

// Everything at once, because applyConstraints replaces what an earlier call asked for: zoom alone would put the
// flash out. Only camera controls, because Chrome refuses a call that mixes them with width or height.
export function controls(capabilities, wanted) {
  const set = {};
  if (capabilities.torch) set.torch = wanted.torch;
  const steps = zoomSteps(capabilities);
  if (steps.length) set.zoom = nearestStep(steps, wanted.zoom);
  if (capabilities.focusMode?.includes('continuous')) set.focusMode = 'continuous';
  return set;
}

// Sets the camera up as wanted and says what it was asked for, or null if it can't or won't.
export async function apply(track, wanted) {
  const set = controls(track.getCapabilities?.() ?? {}, wanted);
  if (!Object.keys(set).length) return null;
  try {
    await track.applyConstraints({ advanced: [set] });
    return set;
  } catch {
    return null;
  }
}

const KEY = 'scan-camera';

export function remembered(storage) {
  try {
    const { torch, zoom } = JSON.parse(storage.getItem(KEY)) ?? {};
    return {
      torch: typeof torch === 'boolean' ? torch : DEFAULTS.torch,
      zoom: Number.isFinite(zoom) ? zoom : DEFAULTS.zoom,
    };
  } catch {
    return { ...DEFAULTS };
  }
}

export function remember(storage, wanted) {
  try {
    storage.setItem(KEY, JSON.stringify(wanted));
  } catch {
    // private browsing: they last until the page closes
  }
}
