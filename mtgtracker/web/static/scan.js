// Prototype: identify a card from the camera, on this device. A frame goes from the <video> to a canvas to a
// search of the gallery, and is overwritten by the next one. Every request here is a GET of a fixed file; the
// matches' pictures come from Scryfall by card id, like the rest of the site's.
const root = document.getElementById('scan');
const core = await import(root.dataset.core);
const camera = await import(root.dataset.camera);
const { outlines } = await import(root.dataset.outline);
const $ = (name) => root.querySelector(`[data-${name}]`);
const video = root.querySelector('video');
const view = root.querySelector('.scan-view');
const guide = root.querySelector('.scan-guide');
const outline = root.querySelector('.scan-outline polygon');
const status = $('status');

// A match is sure when few bits differ and the next card is clearly further.
const SURE = 170;
const MARGIN = 15;
const GUESS = 210; // past this the nearest cards are chance, and not worth showing
const REST_MS = 150; // between frames, so the page stays responsive and the phone cool

const canvas = document.createElement('canvas');
const context = canvas.getContext('2d', { willReadFrequently: true });
const PIXELS = 640 * 480; // of the picture worked on, whatever the video's size

let scanner = null;
let running = false;
let last = null;
let details = false;
const wanted = camera.remembered(localStorage);
const times = [];
const tally = { exact: 0, card: 0, top3: 0, wrong: 0 };
const misses = [];

async function load() {
  const get = async (url) => {
    const response = await fetch(url);
    if (!response.ok) throw new Error(`${url}: ${response.status}`);
    return response;
  };
  const [info, prints] = await Promise.all([
    get(`${root.dataset.gallery}.json`).then((r) => r.json()),
    get(`${root.dataset.gallery}.bin`).then((r) => r.arrayBuffer()),
  ]);
  if (prints.byteLength !== info.cards.length * core.WORDS * 4) {
    throw new Error('The two gallery files are from different builds. Reload the page.');
  }
  const cards = info.cards.map(([id, face, name, set, number, oracle]) => ({ id, face, name, set, number, oracle }));
  const known = new Set(cards.map((card) => card.oracle)).size;
  const built = info.built ? `, built ${info.built}` : '';
  $('gallery-info').textContent = `Knows ${known} cards (${cards.length} pictures): `
    + `${info.name ?? `the sets ${info.sets.join(', ').toUpperCase()} only`}${built}.`;
  return { cards, prints: new Uint32Array(prints), quad: null, thorough: false };
}

// One frame: the part of the video that shows, searched for a card. `guided` is the guide in the view's pixels.
function look(guided) {
  const started = performance.now();
  const seen = core.visibleRect(view.clientWidth, view.clientHeight, video.videoWidth, video.videoHeight);
  const width = 2 * Math.round(Math.sqrt((PIXELS * seen.width) / seen.height) / 2);
  const height = 2 * Math.round(PIXELS / width / 2);
  if (canvas.width !== width || canvas.height !== height) Object.assign(canvas, { width, height });
  context.imageSmoothingQuality = 'high'; // a new size resets it
  context.drawImage(video, seen.x, seen.y, seen.width, seen.height, 0, 0, width, height);
  const { data } = context.getImageData(0, 0, width, height);
  const scale = width / view.clientWidth;
  const [left, top, right, bottom] =
    [guided.x, guided.y, guided.x + guided.width, guided.y + guided.height].map((v) => v * scale);
  const found = core.find(data, width, height, {
    gallery: scanner.prints,
    last: scanner.quad,
    guide: [[left, top], [right, top], [right, bottom], [left, bottom]],
    outlines,
    enough: (one) => judge(one).sure,
    thorough: scanner.thorough,
  });
  const result = { ...found, ...judge(found), data, width, height };
  scanner.quad = result.sure ? result.quad : null;
  scanner.thorough = !result.sure && !scanner.thorough; // every other frame until it's sure
  return { ...result, ms: performance.now() - started };
}

// A match is only as good as its lead over the next card.
function judge({ hits }) {
  const matches = core.byCard(hits, scanner.cards);
  const sure = matches[0].distance <= SURE
    && (matches.length < 2 || matches[1].distance - matches[0].distance >= MARGIN);
  return { matches, sure };
}

function placeGuide() {
  const r = core.guideRect(view.clientWidth, view.clientHeight);
  Object.assign(guide.style, { left: `${r.x}px`, top: `${r.y}px`, width: `${r.width}px`, height: `${r.height}px` });
  return r;
}

const imageUrl = ({ id, face }) =>
  `https://cards.scryfall.io/normal/${face ? 'back' : 'front'}/${id[0]}/${id[1]}/${id}.jpg`;

function el(tag, text) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  return node;
}

function show(result) {
  const { matches, sure, ms } = result;
  const shrink = view.clientWidth / result.width;
  outline.setAttribute('points', result.quad.map(([x, y]) => `${x * shrink},${y * shrink}`).join(' '));
  outline.classList.toggle('sure', sure);
  if (details) showDetails(result);
  const [{ name, printings: [print] }] = matches;
  $('name').textContent = sure ? `${name} (${print.set.toUpperCase()} #${print.number})` : 'Not sure yet';
  times.push(ms);
  if (times.length > 20) times.shift();
  const typical = [...times].sort((a, b) => a - b)[times.length >> 1];
  const advice = matches[0].distance <= GUESS
    ? 'Not sure: keep the whole card in the picture, upright, or cut the glare.'
    : 'No card it knows. Keep the whole card in the picture, upright.';
  status.textContent = `${sure ? 'Best match first.' : advice} `
    + `${ms.toFixed(0)} ms this frame, ${typical.toFixed(0)} typical, `
    + `camera ${video.videoWidth}x${video.videoHeight}.`;
  const shown = sure || matches[0].distance <= GUESS ? matches : [];
  const key = JSON.stringify(shown.map((m) => m.printings[0].id));
  if (key === last?.key) {
    last.matches = matches;
    return; // same cards: leave the pictures alone
  }
  last = { key, matches };
  $('results').replaceChildren(...shown.map((match) => {
    const item = el('li');
    const image = el('img');
    image.src = imageUrl(match.printings[0]);
    image.alt = '';
    image.referrerPolicy = 'no-referrer';
    const text = el('div');
    text.append(el('strong', match.name), el('div', `${match.distance} of 768 bits differ`));
    const printings = match.printings.slice(0, 6).map((p) => `${p.set.toUpperCase()} #${p.number}`).join(', ');
    text.append(el('div', `Closest printings: ${printings}`));
    item.append(image, text);
    return item;
  }));
}

const FOUND = { last: 'where the last frame had it', outline: 'by its outline', guide: 'in the white frame' };

// What the scanner worked from, to tell a card it placed badly from one it saw badly or doesn't know.
function showDetails({ matches, sure, quad, how, data, width, height }) {
  const crop = core.straighten(data, width, height, quad);
  $('crop').getContext('2d').putImageData(new ImageData(crop, core.PICTURE.width, core.PICTURE.height), 0, 0);
  const [first, second] = matches;
  const seen = core.light(crop);
  const { torch, zoom } = video.srcObject?.getVideoTracks()[0]?.getSettings() ?? {};
  const percent = (share) => `${(share * 100).toFixed(0)}%`;
  const [[ax, ay], [bx, by], , [dx, dy]] = quad;
  const turn = (Math.atan2(by - ay, bx - ax) * 180) / Math.PI;
  const tall = Math.hypot(dx - ax, dy - ay);
  $('numbers').textContent = [
    `${sure ? 'SURE' : 'NOT SURE'}: needs at most ${SURE} bits, and the next card ${MARGIN} or more behind`,
    `Best:  ${first.distance} bits differ, ${first.name}`,
    second
      ? `Next:  ${second.distance} bits differ, ${second.name} (${second.distance - first.distance} behind)`
      : 'Next:  none',
    `Found: ${FOUND[how]}, turned ${turn.toFixed(0)} degrees, ${percent(tall / height)} of the picture's height`,
    `Light: brightness ${percent(seen.brightness)}, burnt out ${percent(seen.burnt)}`,
    `Camera: ${video.videoWidth}x${video.videoHeight}, `
      + `reports zoom ${zoom ?? 'nothing'}, flash ${torch ?? 'nothing'}`,
  ].join('\n');
}

async function loop() {
  while (running) {
    if (video.videoWidth) show(look(placeGuide()));
    await new Promise((resolve) => setTimeout(resolve, REST_MS));
  }
}

// Asks the camera for the flash and zoom wanted, and shows the controls it has.
async function setUpCamera() {
  const [track] = video.srcObject?.getVideoTracks() ?? [];
  if (!track) return;
  const steps = camera.zoomSteps(track.getCapabilities?.());
  const set = await camera.apply(track, wanted);
  $('flash').hidden = set?.torch === undefined;
  $('flash').textContent = `Flash: ${wanted.torch ? 'on' : 'off'}`;
  $('zoom').hidden = set?.zoom === undefined;
  $('zoom').replaceChildren(...steps.map((step) => {
    const button = el('button', `${step}x`);
    button.type = 'button';
    button.setAttribute('aria-pressed', step === set?.zoom);
    button.addEventListener('click', () => {
      wanted.zoom = step;
      changeCamera();
    });
    return button;
  }));
  if (scanner) scanner.quad = null; // the card has moved in the picture
}

function changeCamera() {
  camera.remember(localStorage, wanted);
  return setUpCamera();
}

async function start() {
  $('start').disabled = true;
  try {
    if (!navigator.mediaDevices) throw new Error('The camera needs HTTPS (or localhost).');
    status.textContent = 'Asking for the camera…';
    video.srcObject = await navigator.mediaDevices.getUserMedia({
      audio: false,
      // resizeMode none: a size the camera really has, never a crop of one. zoom: Chrome hides the camera's zoom
      // from a page that didn't ask for it here.
      video: {
        facingMode: { ideal: 'environment' }, width: { ideal: 1920 }, height: { ideal: 1080 },
        resizeMode: 'none', zoom: true,
      },
    });
    await video.play();
    await setUpCamera();
    setTimeout(setUpCamera, 1000); // some cameras report their flash and zoom only once they have run a moment
    guide.hidden = false;
    placeGuide();
    if (!scanner) {
      status.textContent = 'Loading the scanner…';
      scanner = await loading.catch(() => load()); // a second try, if the first failed
    }
    running = true;
    $('start').hidden = true;
    $('pause').hidden = false;
    $('tally').hidden = false;
    loop().catch(fail);
  } catch (error) {
    fail(error);
  }
}

function fail(error) {
  running = false;
  $('start').disabled = false;
  status.textContent = `${error.name}: ${error.message}`;
}

$('start').addEventListener('click', start);
$('flash').addEventListener('click', () => {
  wanted.torch = !wanted.torch;
  changeCamera();
});
$('details').addEventListener('click', () => {
  details = !details;
  $('details').setAttribute('aria-pressed', details);
  $('debug').hidden = !details;
});
// Phones put the flash out when the page is hidden.
document.addEventListener('visibilitychange', () => {
  if (!document.hidden) setUpCamera();
});
$('pause').addEventListener('click', () => {
  running = !running;
  $('pause').textContent = running ? 'Pause' : 'Resume';
  if (running) loop().catch(fail);
});
for (const button of root.querySelectorAll('[data-mark]')) {
  button.addEventListener('click', () => {
    if (!last) return;
    const mark = button.dataset.mark;
    tally[mark]++;
    const first = last.matches[0];
    if (mark !== 'exact') {
      misses.push(`${mark}: saw ${first.name} ${first.printings[0].set} #${first.printings[0].number} (${first.distance})`);
    }
    $('log').textContent = [
      `right printing ${tally.exact}, right card ${tally.card}, second or third ${tally.top3}, wrong ${tally.wrong}`,
      ...misses,
    ].join('\n');
  });
}
addEventListener('pagehide', () => video.srcObject?.getTracks().forEach((track) => track.stop()));

const loading = load();
loading.catch((error) => { $('gallery-info').textContent = error.message; });
