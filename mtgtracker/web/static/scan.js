// Prototype: identify a card from the camera, on this device. A frame goes from the <video> to a canvas
// to the model to a search of the gallery, and is overwritten by the next one. Every request here is a GET
// of a fixed file; the matches' pictures come from Scryfall by card id, like the rest of the site's.
const root = document.getElementById('scan');
const core = await import(root.dataset.core);
const $ = (name) => root.querySelector(`[data-${name}]`);
const video = root.querySelector('video');
const view = root.querySelector('.scan-view');
const guide = root.querySelector('.scan-guide');
const status = $('status');

const SURE = 0.6; // a best match below this is shown as unsure
const REST_MS = 150; // between frames, so the page stays responsive and the phone cool

const canvas = document.createElement('canvas');
canvas.width = core.INPUT.width;
canvas.height = core.INPUT.height;
const context = canvas.getContext('2d', { willReadFrequently: true });
context.imageSmoothingQuality = 'high';

let scanner = null;
let running = false;
let last = null;
const times = [];
const tally = { exact: 0, card: 0, top3: 0, wrong: 0 };
const misses = [];

async function load() {
  const assets = new URL(root.dataset.assets, location.href).href;
  const get = async (url) => {
    const response = await fetch(url);
    if (!response.ok) throw new Error(`${url}: ${response.status}`);
    return response;
  };
  const started = performance.now();
  const ort = await import(`${assets}ort.wasm.min.mjs`);
  ort.env.wasm.wasmPaths = assets;
  ort.env.wasm.numThreads = 1; // more needs cross-origin isolation, which would block Scryfall's pictures
  const [model, info, vectors] = await Promise.all([
    get(`${assets}embed.onnx`).then((r) => r.arrayBuffer()),
    get(`${root.dataset.gallery}.json`).then((r) => r.json()),
    get(`${root.dataset.gallery}.bin`).then((r) => r.arrayBuffer()),
  ]);
  const session = await ort.InferenceSession.create(model, { executionProviders: ['wasm'] });
  const cards = info.cards.map(([id, face, name, set, number, oracle]) => ({ id, face, name, set, number, oracle }));
  return { ort, session, cards, info, vectors: new Int8Array(vectors), loadMs: performance.now() - started };
}

// source: anything drawImage takes; rect: the card's place in it, in the source's pixels.
async function identify(source, rect) {
  const t0 = performance.now();
  const { width, height } = core.INPUT;
  context.drawImage(source, rect.x, rect.y, rect.width, rect.height, 0, 0, width, height);
  const input = core.toTensor(context.getImageData(0, 0, width, height).data);
  const t1 = performance.now();
  const { ort, session, cards, info, vectors } = scanner;
  const output = await session.run({ [session.inputNames[0]]: new ort.Tensor('float32', input, [1, 3, height, width]) });
  const vector = output[session.outputNames[0]].data;
  const t2 = performance.now();
  const matches = core.byCard(core.search(vector, vectors, info.dim, info.scale, 60), cards);
  const t3 = performance.now();
  return { matches, vector, ms: { prepare: t1 - t0, model: t2 - t1, search: t3 - t2, total: t3 - t0 } };
}

function placeGuide() {
  const r = core.guideRect(view.clientWidth, view.clientHeight);
  Object.assign(guide.style, { left: `${r.x}px`, top: `${r.y}px`, width: `${r.width}px`, height: `${r.height}px` });
  return core.toVideoPixels(r, view.clientWidth, view.clientHeight, video.videoWidth, video.videoHeight);
}

const imageUrl = ({ id, face }) =>
  `https://cards.scryfall.io/normal/${face ? 'back' : 'front'}/${id[0]}/${id[1]}/${id}.jpg`;

function el(tag, text) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  return node;
}

function show({ matches, ms }) {
  const sure = matches[0]?.score >= SURE;
  guide.classList.toggle('sure', sure);
  times.push(ms.total);
  if (times.length > 20) times.shift();
  const typical = [...times].sort((a, b) => a - b)[times.length >> 1];
  status.textContent = `${sure ? 'Best match first.' : 'Not sure: straighten the card or cut the glare.'} `
    + `${typical.toFixed(0)} ms a frame (model ${ms.model.toFixed(0)}, search ${ms.search.toFixed(1)}), `
    + `${scanner.cards.length} pictures known, camera ${video.videoWidth}x${video.videoHeight}.`;
  const key = JSON.stringify(matches.map((m) => m.printings[0].id));
  if (key === last?.key) {
    last.matches = matches;
    return; // same cards: leave the pictures alone
  }
  last = { key, matches };
  $('results').replaceChildren(...matches.map((match) => {
    const item = el('li');
    const image = el('img');
    image.src = imageUrl(match.printings[0]);
    image.alt = '';
    image.referrerPolicy = 'no-referrer';
    const text = el('div');
    text.append(el('strong', match.name), el('div', `Similarity ${match.score.toFixed(2)}`));
    const printings = match.printings.slice(0, 6).map((p) => `${p.set.toUpperCase()} #${p.number}`).join(', ');
    text.append(el('div', `Closest printings: ${printings}`));
    item.append(image, text);
    return item;
  }));
}

async function loop() {
  while (running) {
    if (video.videoWidth) show(await identify(video, placeGuide()));
    await new Promise((resolve) => setTimeout(resolve, REST_MS));
  }
}

async function start() {
  $('start').disabled = true;
  try {
    if (!navigator.mediaDevices) throw new Error('The camera needs HTTPS (or localhost).');
    status.textContent = 'Asking for the camera…';
    video.srcObject = await navigator.mediaDevices.getUserMedia({
      audio: false,
      // resizeMode none: a size the camera really has, never a crop of one.
      video: { facingMode: { ideal: 'environment' }, width: { ideal: 1920 }, height: { ideal: 1080 }, resizeMode: 'none' },
    });
    await video.play();
    guide.hidden = false;
    placeGuide();
    if (!scanner) {
      status.textContent = 'Loading the scanner…';
      scanner = await load();
      root.dataset.loadMs = scanner.loadMs.toFixed(0);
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
      misses.push(`${mark}: saw ${first.name} ${first.printings[0].set} #${first.printings[0].number} (${first.score.toFixed(2)})`);
    }
    $('log').textContent = [
      `right printing ${tally.exact}, right card ${tally.card}, second or third ${tally.top3}, wrong ${tally.wrong}`,
      ...misses,
    ].join('\n');
  });
}
addEventListener('pagehide', () => video.srcObject?.getTracks().forEach((track) => track.stop()));

export { identify, load };
