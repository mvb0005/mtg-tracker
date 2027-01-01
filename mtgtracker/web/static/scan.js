// Scan cards into an ordered list, then save it to a pile or a deck. A frame goes from the <video> to a canvas and is
// overwritten by the next one; only fingerprints of the outlines in it are sent (scan-api.js). The cards' pictures come
// from Scryfall by card id, like the rest of the site's.
const root = document.getElementById('scan');
const load = (name) => import(root.dataset[name]);
const [core, camera, { outlines }, { AWAY_MS, pickPile, session, watcher }, { signals }, api] = await Promise.all(
  ['core', 'camera', 'outline', 'session', 'signal', 'api'].map(load));
const $ = (name) => root.querySelector(`[data-${name}]`);
const video = root.querySelector('video');
const view = root.querySelector('.scan-view');
const guide = root.querySelector('.scan-guide');
const outline = root.querySelector('.scan-outline polygon');
const status = $('status');

const REST_MS = 150; // between frames, so the page stays responsive and the phone cool
const RETRY_MS = 2000; // after a lookup that failed
const TOLD_MS = 350; // how long the edge of the picture shows what a buzz says

const canvas = document.createElement('canvas');
const context = canvas.getContext('2d', { willReadFrequently: true });
const PIXELS = 640 * 480; // of the picture worked on, whatever the video's size

const list = session(localStorage);
const watch = watcher();
const signal = signals(window);
const wanted = camera.remembered(localStorage);
let running = false;
let details = false;
let last = null; // the last sure answer, until that card leaves: {quad, known, card, name}
let gone = null; // since when that card is out of sight
let spot = null; // where that was, which is where the next card on a pile will be

const el = (tag, text, props = {}) => Object.assign(document.createElement(tag), { textContent: text ?? '' }, props);
const imageUrl = (id) => `https://cards.scryfall.io/normal/front/${id[0]}/${id[1]}/${id}.jpg`;
const label = (print) => `${print.set.toUpperCase()} #${print.number}`;
const plural = (n) => `${n} card${n === 1 ? '' : 's'}`;

function placeGuide() {
  const r = core.guideRect(view.clientWidth, view.clientHeight);
  Object.assign(guide.style, { left: `${r.x}px`, top: `${r.y}px`, width: `${r.width}px`, height: `${r.height}px` });
  return r;
}

// One frame: the part of the video that shows, searched for a card.
async function look() {
  const guided = placeGuide();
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
  const found = await core.find(data, width, height, {
    last,
    // A search takes a slow phone a second or two, in which a hand can lay a second copy unseen. So only glance until
    // the card has been gone for as long as counts.
    glance: gone === null || started - gone < AWAY_MS,
    spot,
    guide: [[left, top], [right, top], [right, bottom], [left, bottom]],
    outlines,
    lookup: api.lookup,
    // The card that counted is still there while the picture is nearer to it than chance, glare or not.
    still: ({ hits, known }) => known.cards[hits[0].row].card === last.card && hits[0].distance <= core.GUESS,
    enough: (one) => core.judge(one).sure,
  });
  return { ...found, ...core.judge(found), data, width, height, started, ms: performance.now() - started };
}

function react(result) {
  const { matches, sure, printing, how, shape, quad, known, started } = result;
  const [first] = matches;
  gone = how === 'gone' ? gone ?? started : null;
  if (sure) {
    last = { quad, known, card: first.card, name: first.name };
    spot = quad;
  }
  const event = watch.step({
    card: sure ? first.card : null, printing: printing?.id ?? null, there: how === 'last', shape, now: started,
  });
  if (event?.type === 'add') add(first, first.printings.find((p) => p.id === event.printing));
  if (event?.type === 'fail') tell('fail');
  if (!sure && !watch.current) last = null; // once sure, the next frame need only look in the same place
  if (event?.type === 'fail') guess(matches, true);
  else if (sure) guess([]);
}

// Add a match to the list. `printing` is a row of the answer, or undefined if it isn't sure.
function add(match, printing) {
  const { card, name } = match;
  const near = match.printings.slice(0, 12).map((p) => p.id);
  const kept = printing && { id: printing.id, set: printing.set, number: printing.number, finishes: printing.finishes };
  list.add({ card, name, printing: kept ?? null, near });
  tell('add');
  drawList();
}

let telling = 0;
function tell(kind) {
  signal.give(kind);
  view.dataset.told = kind;
  clearTimeout(telling);
  telling = setTimeout(() => { delete view.dataset.told; }, TOLD_MS);
}

// The cards an unrecognised one may be, to add with a tap.
function guess(matches, failed = false) {
  const near = matches.filter((m) => m.distance <= core.OFFER);
  $('guesses').hidden = !failed;
  if (!failed) return;
  $('guesses').replaceChildren(
    el('span', near.length ? 'Couldn\'t name that card. Is it' : 'Couldn\'t name that card. Turn it upright, or set it aside.'),
    ...near.map((match) => {
      const button = el('button', match.name, { type: 'button' });
      button.addEventListener('click', () => {
        add(match);
        watch.took(match.card);
        guess([]);
      });
      return button;
    }));
}

function show({ quad, sure, matches, width, how, ...rest }) {
  const shrink = view.clientWidth / width;
  const [first] = matches;
  const marked = quad && first.distance <= core.GUESS ? quad : [];
  outline.setAttribute('points', marked.map(([x, y]) => `${x * shrink},${y * shrink}`).join(' '));
  outline.classList.toggle('sure', sure || how === 'last');
  const there = sure ? first.name : how === 'last' && last?.name;
  $('name').textContent = there && watch.current ? `${list.size ? `${list.size}. ` : ''}${there}` : '';
  status.textContent = there ? '' : 'Keep the whole card in the picture, the right way up.';
  if (details) showDetails({ quad, sure, matches, width, how, ...rest });
}

const FOUND = {
  last: 'where the last frame had it', spot: 'where the card before was', outline: 'by its outline', guide: 'in the white frame',
};

// What the scanner worked from, to tell a card it placed badly from one it saw badly or doesn't know.
function showDetails({ matches, sure, printing, quad, how, data, width, height, ms }) {
  const [first, second] = matches;
  if (!first) {
    $('numbers').textContent = `Nothing like a card. ${ms.toFixed(0)} ms this frame.`;
    return;
  }
  const crop = core.straighten(data, width, height, quad);
  $('crop').getContext('2d').putImageData(new ImageData(crop, core.PICTURE.width, core.PICTURE.height), 0, 0);
  const seen = core.light(crop);
  const { torch, zoom } = video.srcObject?.getVideoTracks()[0]?.getSettings() ?? {};
  const percent = (share) => `${(share * 100).toFixed(0)}%`;
  const [nearest, next] = first.printings;
  $('numbers').textContent = [
    `${sure ? 'SURE' : how === 'last' ? 'STILL THERE' : 'NOT SURE'}, printing ${printing ? 'sure' : 'not sure'}`,
    `Best:  ${first.distance} of 768 bits differ, ${first.name}`,
    second ? `Next:  ${second.distance - first.distance} bits behind, ${second.name}` : 'Next:  none',
    `Print: ${label(nearest)}, ${next ? `${label(next)} is ${next.distance - nearest.distance} bits behind` : 'no other'}`,
    `Found: ${FOUND[how]}`,
    `Light: brightness ${percent(seen.brightness)}, burnt out ${percent(seen.burnt)}`,
    `Camera: ${video.videoWidth}x${video.videoHeight}, zoom ${zoom ?? 'unknown'}, flash ${torch ?? 'unknown'}`,
    `${ms.toFixed(0)} ms this frame`,
  ].join('\n');
}

let loops = 0;
async function loop() {
  const mine = ++loops; // a pause and a resume during one lookup must not leave two running
  while (running && mine === loops) {
    let rest = REST_MS;
    if (video.videoWidth) {
      try {
        const result = await look();
        if (!running || mine !== loops) return;
        react(result);
        if (result.how !== 'gone') show(result);
      } catch (error) {
        status.textContent = `${error.message} Trying again…`;
        rest = RETRY_MS;
      }
    }
    await new Promise((resolve) => setTimeout(resolve, rest));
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
  watch.changed(performance.now());
  last = null; // the card has moved in the picture
  spot = null;
}

function changeCamera() {
  camera.remember(localStorage, wanted);
  return setUpCamera();
}

let awake = null;
async function stayAwake() {
  try {
    awake = await navigator.wakeLock?.request('screen');
  } catch { /* battery saver: the phone may sleep */ }
}

async function start() {
  $('start').disabled = true;
  signal.ready();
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
    stayAwake();
    guide.hidden = false;
    status.textContent = '';
    $('intro').hidden = true; // room for the list
    $('start').hidden = true;
    $('pause').hidden = false;
    running = true;
    loop();
  } catch (error) {
    $('start').disabled = false;
    status.textContent = `${error.name}: ${error.message}`;
  }
}

function pause(on) {
  if (running !== on) return;
  running = !on;
  $('pause').textContent = on ? 'Resume' : 'Pause';
  if (on) awake?.release();
  else {
    stayAwake();
    loop();
  }
}

// --- the list ---------------------------------------------------------------

function row(entry, place) {
  const item = el('li');
  const picture = entry.printing?.id ?? entry.near[0];
  item.append(picture ? el('img', '', { loading: 'lazy', src: imageUrl(picture), alt: '', referrerPolicy: 'no-referrer' })
    : el('span', '', { className: 'scan-noart' }));
  const middle = el('div');
  const actions = el('div', '', { className: 'actions' });
  const button = (text, act, props) => {
    const one = el('button', text, { type: 'button', ...props });
    one.addEventListener('click', () => {
      act(entry.key);
      drawList();
    });
    actions.append(one);
    return one;
  };
  button(entry.printing ? label(entry.printing) : 'Pick printing', () => pick(entry), {
    className: entry.printing ? 'scan-print' : 'scan-print open',
  });
  button(entry.finish === 'nonfoil' ? 'Foil?' : entry.finish, list.nextFinish)
    .setAttribute('aria-pressed', entry.finish !== 'nonfoil');
  button('+1', list.again, { title: 'Another copy, on top of this one' });
  button('Remove', list.remove);
  middle.append(el('strong', entry.name), actions);
  item.append(middle, el('span', place, { className: 'scan-place' }));
  return item;
}

function drawList() {
  const cards = list.pile();
  $('list').replaceChildren(...cards.map((entry, i) => row(entry, i + 1)));
  $('count').textContent = cards.length ? `${plural(cards.length)} scanned` : 'No cards yet';
  $('list-actions').hidden = !cards.length && !list.canUndo;
  $('undo').disabled = !list.canUndo;
  $('save').hidden = !cards.length;
  confirming(false);
}

const dialog = $('pick');
let picking = null;
async function pick({ key, card, name, near }) {
  picking = key;
  $('pick-name').textContent = name;
  $('pick-list').replaceChildren(el('li', 'Loading its printings…'));
  dialog.showModal();
  try {
    const all = await api.printings(card);
    if (picking !== key) return;
    const place = (p) => (near.includes(p.id) ? near.indexOf(p.id) : near.length); // the likeliest first
    all.sort((a, b) => place(a) - place(b));
    $('pick-list').replaceChildren(...all.map((print) => {
      const button = el('button', '', { type: 'button' });
      button.append(el('img', '', { src: imageUrl(print.id), alt: '', loading: 'lazy', referrerPolicy: 'no-referrer' }),
        el('span', `${label(print)}, ${print.released.slice(0, 4)}`));
      button.addEventListener('click', () => picked(print));
      const item = el('li');
      item.append(button);
      return item;
    }));
  } catch (error) {
    $('pick-list').replaceChildren(el('li', error.message));
  }
}

function picked(print) {
  list.pick(picking, print && { id: print.id, set: print.set, number: print.number, finishes: print.finishes });
  dialog.close();
  drawList();
}

// --- saving -----------------------------------------------------------------

const where = $('where');

function place() {
  const [kind, id] = where.value.split('-');
  if (kind === 'deck') return { deck_id: Number(id) };
  if (kind === 'pile') return { pile_id: Number(id) };
  return { pile_name: $('pile-name').value };
}

function showNameField() {
  $('name-field').hidden = where.value !== 'new';
}

let checked = false;
function confirming(on, text = '') {
  checked = on;
  $('check').textContent = on ? 'Yes, save' : `Save ${plural(list.size)}`;
  $('cancel').hidden = !on;
  $('result').textContent = text;
}

// The first press says what would happen (a dry run), the second does it.
async function save(event) {
  event.preventDefault();
  pause(true);
  $('check').disabled = true;
  const body = list.body({ ...place(), all_new: $('all-new').checked });
  if (checked) list.sending();
  try {
    const answer = await api.save(body, { dryRun: !checked });
    if (!checked) {
      confirming(true, answer.notice);
      return;
    }
    done(answer.notice, answer.deck_id ? `/decks/${answer.deck_id}` : `/piles/${answer.pile_id}`);
    if (answer.pile_id) pickPile(where, answer);
    showNameField();
  } catch (error) {
    if (error.code === 'already_saved') done(error.message, '/cards');
    else confirming(false, `Not saved: ${error.message}`);
  } finally {
    $('check').disabled = false;
  }
}

function done(notice, href) {
  $('pile-name').value = ''; // or the next save would make a second pile of that name
  list.saved(); // the top card still lies there: `watch` remembers it, so it won't start the next list
  drawList();
  const item = el('li');
  item.append(el('span', '', { className: 'scan-noart' }), el('span', notice), el('a', 'Open', { href }));
  $('list').prepend(item);
}

$('start').addEventListener('click', start);
$('start').disabled = false; // a tap before this would be lost
$('flash').addEventListener('click', () => {
  wanted.torch = !wanted.torch;
  changeCamera();
});
$('details').addEventListener('click', () => {
  details = !details;
  $('details').setAttribute('aria-pressed', details);
  $('debug').hidden = !details;
});
$('pause').addEventListener('click', () => pause(running));
$('undo').addEventListener('click', () => {
  list.undo();
  drawList();
});
$('pick-none').addEventListener('click', () => picked(null));
$('pick-close').addEventListener('click', () => dialog.close());
$('save').addEventListener('submit', save);
$('save').addEventListener('input', () => confirming(false));
$('cancel').addEventListener('click', () => confirming(false));
where.addEventListener('change', showNameField);
showNameField();
// Phones put the flash out, and let the screen sleep again, when the page is hidden.
document.addEventListener('visibilitychange', () => {
  if (document.hidden || !video.srcObject) return;
  setUpCamera();
  if (running) stayAwake();
});
addEventListener('pagehide', () => video.srcObject?.getTracks().forEach((track) => track.stop()));
drawList();
