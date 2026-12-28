// The lobby's own script (discord/static/lobby.js, which the web lobby and the Discord Activity both draw)
// and the web page's (web/static/play-lobby.js), on a DOM just big enough for them. Run by tests/test_play_js.py,
// which copies both beside this file as modules.
import assert from 'node:assert/strict';
import { beforeEach, test } from 'node:test';

class Text {
  constructor(text) { Object.assign(this, { nodeName: '#text', textContent: String(text), parent: null }); }
  remove() { this.parent?.drop(this); }
}
class El {
  constructor(tag) { Object.assign(this, { nodeName: tag.toUpperCase(), attrs: {}, kids: [], on: {}, className: '', parent: null }); }
  get attributes() { return Object.entries({ ...this.attrs, ...(this.className && { class: this.className }) }).map(([name, value]) => ({ name, value })); }
  getAttribute(k) { return (k === 'class' ? this.className : this.attrs[k]) ?? null; }
  setAttribute(k, v) { if (k === 'class') this.className = v; else this.attrs[k] = String(v); }
  removeAttribute(k) { if (k === 'class') this.className = ''; else delete this.attrs[k]; }
  // An input's own state: its attributes until someone types or picks, as in a browser.
  get value() { return this.typed ?? this.attrs.value ?? ''; }
  set value(v) { this.typed = v; }
  get checked() { return this.picked ?? 'checked' in this.attrs; }
  set checked(v) { this.picked = v; }
  addEventListener(k, f) { (this.on[k] ||= []).push(f); }
  get childNodes() { return this.kids; }
  get firstChild() { return this.kids[0] ?? null; }
  insertBefore(k, ref) {
    k.remove(); // moving a node takes it out first, which drops its focus
    k.parent = this;
    this.kids.splice(ref ? this.kids.indexOf(ref) : this.kids.length, 0, k);
  }
  append(...kids) { for (const k of kids) this.insertBefore(typeof k === 'object' ? k : new Text(k), null); }
  replaceChildren(...kids) { for (const k of [...this.kids]) k.remove(); this.append(...kids); }
  drop(k) {
    this.kids.splice(this.kids.indexOf(k), 1);
    k.parent = null;
    if (k instanceof El && k.contains(document.activeElement)) document.activeElement = null;
  }
  remove() { this.parent?.drop(this); }
  contains(e) { for (; e; e = e.parent) if (e === this) return true; return false; }
  get classList() { return { contains: (c) => this.className.split(' ').includes(c) }; }
  get textContent() { return this.kids.map((k) => k.textContent).join(''); }
  set textContent(t) { this.replaceChildren(t); }
  all(test) { return this.kids.filter((k) => k instanceof El).flatMap((k) => [...(test(k) ? [k] : []), ...k.all(test)]); }
  querySelector(sel) { return this.all((e) => e.classList.contains(sel.slice(1)))[0] ?? null; }
  focus() { document.activeElement = this; }
  select() {}
  setSelectionRange() {}
  fire(type, event = {}) {
    if (type === 'click' && 'disabled' in this.attrs) return undefined;
    const heard = [...(this[`on${type}`] ? [this[`on${type}`]] : []), ...(this.on[type] || [])];
    return Promise.all(heard.map((f) => f({ preventDefault() {}, stopPropagation() {}, target: this, ...event })));
  }
}
const ids = {};
globalThis.document = {
  activeElement: null,
  createElement: (tag) => new El(tag),
  addEventListener() {},
  getElementById: (id) => ids[id] ?? null,
};
globalThis.window = { scrollY: 0, scrollTo() {}, addEventListener() {} };
globalThis.Image = class { set src(_url) { queueMicrotask(() => this.onload?.()); } };

const { createLobby, el } = await import('./lobby.mjs');
const tick = () => new Promise((r) => setTimeout(r, 0));

const precon = (id) => ({ id, commander: `${id} the Commander`, deck: `${id} precon`, archetype: 'Aggro' });
const DRAGONS = { id: 7, name: 'Reign of Dragons', commander: 'Lathliss, Dragon Queen' };
const room = (over = {}) => ({
  you: '1', members: [{ id: '1', name: 'Ann', deck: null }], opponents: [], maxSeats: 4, decks: [DRAGONS],
  roster: ['a', 'b', 'c', 'd'].map(precon), starting: false, started: null, error: null, problem: null, ...over,
});
const seated = (over = {}) => room({ members: [{ id: '1', name: 'Ann', deck: DRAGONS }], ...over });

let root, sent, lobby, start;
beforeEach(() => {
  root = new El('div');
  sent = [];
  start = async () => {};
  lobby = createLobby({
    root, send: (c) => { sent.push(c); }, start: () => start(), cardImg: (n) => `img/${n}`,
    decksTitle: 'Your decks', noDecks: 'No decks', note: 'subtle', error: 'err',
  });
});
const byClass = (c) => root.all((e) => e.classList.contains(c));
const startButton = () => byClass('primary')[0];
const canStart = () => !('disabled' in startButton().attrs);

test('Start needs a player with a deck, two seats and no game on', () => {
  for (const [r, ready] of [
    [room(), false],
    [room({ opponents: ['a', 'b'] }), false], // AIs alone don't make a game
    [seated(), false],
    [seated({ opponents: ['a'] }), true],
    [seated({ opponents: ['a', 'b', 'c', 'd'] }), false],
    [seated({ opponents: ['a'], starting: true }), false],
    [seated({ opponents: ['a'], started: { matchId: 'm1', ticket: null } }), false],
  ]) {
    lobby.set(r);
    assert.equal(canStart(), ready, JSON.stringify([r.members.length, r.opponents, r.starting, r.started]));
  }
});

test('each player, AI and open seat is a row, and yours says so', () => {
  lobby.set(seated({ opponents: ['a', 'deck:7'] }));
  const rows = byClass('lb-seat').map((s) => s.querySelector('.lb-name').textContent);
  assert.deepEqual(rows, ['Ann (you)', 'a the Commander · AI', 'Lathliss, Dragon Queen · AI', 'Open seat']);
  assert.match(root.textContent, /Players 3 of 4 seats/);
});

test('picking a deck, adding AIs and removing one send only that change', async () => {
  lobby.set(seated({ opponents: ['a', 'b'] }));
  const radio = root.all((e) => e.attrs.name === 'deck').find((e) => e.attrs.value === 'c');
  await radio.fire('change');
  assert.deepEqual(sent.pop(), { deckId: 'c' });
  await byClass('lb-remove')[0].fire('click');
  assert.deepEqual(sent.pop(), { opponents: ['b'] });
  await byClass('lb-add')[0].fire('click'); // the first row is your own deck
  assert.deepEqual(sent.pop(), { opponents: ['b', 'deck:7'] });
  await byClass('lb-add').at(-1).fire('click');
  assert.deepEqual(sent.pop(), { opponents: ['b', 'deck:7', 'd'] });
});

test('a full table takes no more AIs', async () => {
  lobby.set(seated({ opponents: ['a', 'b', 'c'] }));
  assert.ok(byClass('lb-add').every((b) => 'disabled' in b.attrs));
  assert.equal(byClass('lb-random').length, 0);
  await byClass('lb-add')[0].fire('click');
  assert.deepEqual(sent, []);
});

test('Random adds a precon nobody is playing', async () => {
  lobby.set(room({ members: [{ id: '1', name: 'Ann', deck: precon('a') }], opponents: ['b', 'c'] }));
  await byClass('lb-random')[0].fire('click');
  assert.deepEqual(sent, [{ opponents: ['b', 'c', 'd'] }]);
});

test('Start says so at once, once, and can be pressed again after a failure', async () => {
  let presses = 0;
  let fail;
  start = () => { presses += 1; return new Promise((_, no) => { fail = no; }); };
  lobby.set(seated({ opponents: ['a'] }));
  const pressed = startButton().fire('click');
  assert.match(startButton().textContent, /^Starting…/);
  await startButton().fire('click');
  assert.equal(presses, 1);
  fail(new Error('no'));
  await pressed;
  assert.ok(canStart());
});

test('the import box keeps its text through polls and a failed import', async () => {
  lobby.set(room());
  root.querySelector('.lb-import-input').fire('input', { target: { value: 'https://bad.test' } });
  lobby.set(room());
  assert.equal(root.querySelector('.lb-import-input').attrs.value, 'https://bad.test');
  lobby.set(room({ error: 'Not supported' }));
  await root.querySelector('.lb-import').fire('submit');
  assert.deepEqual(sent, [{ importUrl: 'https://bad.test' }]);
  assert.equal(root.querySelector('.lb-import-input').attrs.value, 'https://bad.test');
  lobby.set(room());
  await root.querySelector('.lb-import').fire('submit');
  assert.equal(root.querySelector('.lb-import-input').attrs.value, '');
});

const nodes = () => [root, ...root.all(() => true)].flatMap((e) => e.kids);
const inputFor = (id) => root.all((e) => e.attrs.name === 'deck').find((e) => e.attrs.value === String(id));
const removeFor = (name) => byClass('lb-remove').find((b) => b.attrs.title === `Remove ${name} the Commander`);

test('a poll that says the same keeps every node', async () => {
  lobby.set(seated({ opponents: ['a', 'a'] }));
  await tick(); // the commanders' pictures load
  const before = nodes();
  lobby.set(seated({ opponents: ['a', 'a'] }));
  assert.ok(before.length > 50);
  assert.deepEqual(nodes().map((n, i) => n === before[i]), before.map(() => true));
});

test('a poll with news keeps the focus, and the button being pressed', async () => {
  lobby.set(seated({ opponents: ['a'] }));
  await tick();
  const news = seated({
    members: [{ id: '1', name: 'Ann', deck: DRAGONS }, { id: '2', name: 'Bob', deck: null }],
    opponents: ['b', 'a'], error: 'Not supported', shared: [{ id: 9, name: 'Cats', commander: 'Arahbo' }],
  });
  const kept = [inputFor('c'), startButton(), removeFor('a'), byClass('lb-add').at(-1), root.querySelector('.lb-import-input')];
  inputFor('c').focus();
  lobby.set(news);
  assert.match(root.textContent, /Bob.*Not supported.*Cats/);
  assert.ok(document.activeElement === kept[0], 'the focus');
  assert.deepEqual([inputFor('c'), startButton(), removeFor('a'), byClass('lb-add').at(-1), root.querySelector('.lb-import-input')]
    .map((n, i) => n === kept[i]), kept.map(() => true));
  await kept[2].fire('click'); // pressed before the news, released after it
  assert.deepEqual(sent, [{ opponents: ['b'] }], 'the AI it was pressed on goes, wherever it sits now');
});

test('a picture that loads keeps the row being pressed', async () => {
  lobby.set(seated({ opponents: ['a'] }));
  const [pick, remove] = [inputFor('c'), removeFor('a')];
  pick.focus();
  await tick();
  assert.equal(byClass('empty').length, 0, 'the pictures are in');
  assert.deepEqual([root.contains(pick), root.contains(remove), document.activeElement === pick], [true, true, true]);
});

test('a button never turns into another one under the pointer', async () => {
  lobby.set(seated({ opponents: ['a', 'b'] }));
  const pressed = removeFor('a');
  lobby.set(seated({ opponents: ['b'] }));
  assert.ok(!root.contains(pressed));
  // The Activity's own part of the page has no keys: a game that ended must not hand its button to the next.
  const ended = [];
  const game = (id) => el('div', {}, el('p', {}, `Game ${id}`), el('button', { class: 'end', onclick: () => ended.push(id) }, 'End game'));
  let live = ['m1', 'm2'];
  const other = new El('div');
  const activity = createLobby({ root: other, send() {}, cardImg: (n) => n, note: 'subtle', top: () => el('section', {}, live.map(game)) });
  activity.set(room());
  const [first] = other.all((e) => e.className === 'end');
  live = ['m2'];
  activity.set(room());
  assert.ok(!other.contains(first));
  await other.querySelector('.end').fire('click');
  assert.deepEqual(ended, ['m2']);
});

test('the deck marked as yours is the one the server has, also when it refuses a pick', () => {
  lobby.set(seated());
  inputFor(7).checked = false;
  inputFor('c').checked = true; // the browser marks it at once
  lobby.set(seated());
  assert.deepEqual([inputFor(7).checked, inputFor('c').checked], [true, false]);
});

test('the lobby comes back after the page put a message in its place', () => {
  lobby.set(room());
  root.replaceChildren(el('p', {}, "The lobby isn't answering"));
  lobby.set(room());
  assert.doesNotMatch(root.textContent, /isn't answering/);
  assert.match(root.textContent, /Players 0 of 4 seats/);
});

test('a takeover replaces the lobby, stays put, and gives it back', () => {
  let own = null;
  const other = new El('div');
  const mini = createLobby({ root: other, send() {}, cardImg: (n) => n, note: 'subtle', takeover: () => own && el('div', { class: own }, 'Mini') });
  own = 'mini';
  mini.set(room());
  const tile = other.firstChild;
  own = 'mini act';
  mini.set(room());
  assert.equal(other.textContent, 'Mini');
  assert.ok(other.firstChild === tile);
  assert.equal(tile.className, 'mini act');
  own = null;
  mini.set(room());
  assert.ok(!other.contains(tile));
  assert.match(other.textContent, /Players/);
});

test('the web lobby ignores a poll older than your change, and goes to the table when the game starts', async () => {
  ids.lobby = new El('div');
  ids.lobby.dataset = { lobby: 'v' };
  const answers = [];
  const posts = [];
  let poll;
  globalThis.setInterval = (f) => { poll = f; };
  globalThis.location = { pathname: '/play/lobby/0123abcd', href: '' };
  globalThis.fetch = (url, { body }) => {
    posts.push([url, JSON.parse(body)]);
    return new Promise((ok) => answers.push((r) => ok({ ok: true, json: async () => r })));
  };
  await import('./play-lobby.mjs');
  answers.shift()(seated());
  await tick();
  poll(); // asked before the change, answered after it
  ids.lobby.querySelector('.lb-random').fire('click');
  answers[0](seated());
  await tick();
  assert.equal(ids.lobby.all((e) => e.classList.contains('lb-remove')).length, 1, 'the new AI stays');
  answers[1](seated({ opponents: ['b'] }));
  await tick();
  answers.length = 0;
  ids.lobby.all((e) => e.classList.contains('primary'))[0].fire('click');
  assert.deepEqual(posts.at(-1), ['/play/lobby/0123abcd', { start: true }]);
  answers[0](seated({ started: { matchId: 'm1', ticket: 't', tableUrl: '/play/table/m1/?ticket=t' } }));
  await tick();
  assert.equal(location.href, '/play/table/m1/?ticket=t');
  assert.match(ids.lobby.textContent, /Starting…/);
});

// A fresh web lobby page: `answers` are the server's next ones, `poll()` is its timer.
let loads = 0;
async function openPage(first) {
  ids.lobby = new El('div');
  ids.lobby.dataset = { lobby: 'v' };
  const page = { root: ids.lobby };
  globalThis.setInterval = (f) => { page.tick = f; };
  globalThis.location = { origin: 'https://tracker.test', pathname: '/play/lobby/0123abcd', href: '' };
  let next = first;
  globalThis.fetch = async (_url, options) => {
    page.asked = options;
    if (next instanceof Error) throw next;
    return 'status' in next ? { ok: false, type: 'basic', ...next } : { ok: true, status: 200, type: 'basic', json: async () => next };
  };
  page.poll = async (answer) => { next = answer; page.tick(); await tick(); };
  await import(`./play-lobby.mjs?load=${++loads}`);
  await tick();
  return page;
}
const onTable = (id) => seated({
  members: [], started: { matchId: id, ticket: 't', tableUrl: `/play/table/${id}/?ticket=t` },
});

test('everyone with a seat goes to the table when someone else starts the game', async () => {
  const page = await openPage(seated());
  await page.poll(seated({ starting: true }));
  assert.equal(location.href, '');
  await page.poll(onTable('m1'));
  assert.equal(location.href, '/play/table/m1/?ticket=t');
  assert.match(page.root.textContent, /Starting…/, 'no flash of an empty seat list on the way');
  page.asked = null;
  await page.poll(onTable('m1'));
  assert.equal(page.asked, null, 'no more polls for the navigation to cancel');
});

test('coming back from the table shows the way to your seat, and the next game takes you along', async () => {
  const page = await openPage(onTable('m1'));
  await page.poll(onTable('m1'));
  assert.equal(location.href, '', 'you came back on purpose');
  assert.match(page.root.textContent, /Your game is on/);
  assert.doesNotMatch(page.root.textContent, /Open seat/);
  const links = page.root.all((e) => 'href' in e.attrs);
  assert.deepEqual(links.map((a) => [a.textContent, a.attrs.href]), [['Rejoin', '/play/table/m1/?ticket=t']]);
  await page.poll(seated());
  assert.match(page.root.textContent, /Players 1 of 4 seats/);
  await page.poll(onTable('m2'));
  assert.equal(location.href, '/play/table/m2/?ticket=t');
});

test('a poll sent while your change is on its way does not undo it', async () => {
  const page = await openPage(seated());
  const answers = [];
  globalThis.fetch = () => new Promise((ok) => answers.push((r) => ok({ ok: true, json: async () => r })));
  page.root.querySelector('.lb-random').fire('click');
  page.tick();
  const added = page.root.querySelector('.lb-remove');
  answers[1](seated()); // the server got to the poll first
  await tick();
  assert.ok(page.root.contains(added), 'the new AI stays');
  answers[0](seated({ opponents: ['a'] }));
  await tick();
  page.tick();
  answers[2](seated({ opponents: [] })); // someone else removed it
  await tick();
  assert.equal(page.root.querySelector('.lb-remove'), null);
});

test('a game you have no seat in leaves you in the lobby', async () => {
  const page = await openPage(room());
  await page.poll(room({ started: { matchId: 'm1', ticket: null } }));
  assert.equal(location.href, '');
  assert.match(page.root.textContent, /game is on.*Players/);
});

const lost = new TypeError('Failed to fetch');
test('failed polls say so after a few, and the next good one clears it', async () => {
  const page = await openPage(seated());
  for (const answer of [lost, { status: 502 }]) await page.poll(answer);
  assert.doesNotMatch(page.root.textContent, /Can’t reach/, 'one or two can just be a blip');
  await page.poll(lost);
  assert.match(page.root.textContent, /Can’t reach the tracker, trying again….*Players/);
  await page.poll(seated());
  assert.doesNotMatch(page.root.textContent, /Can’t reach/);
  for (const answer of [lost, lost]) await page.poll(answer);
  assert.doesNotMatch(page.root.textContent, /Can’t reach/, 'counted from the last good one');
});

test('failed polls show beside the way back to your game too', async () => {
  const page = await openPage(onTable('m1'));
  for (const answer of [lost, lost, lost]) await page.poll(answer);
  assert.match(page.root.textContent, /Can’t reach the tracker.*Your game is on/);
});

test('a lobby that never loaded says why, and comes up once the tracker answers', async () => {
  const page = await openPage(lost);
  assert.match(page.root.textContent, /Can’t reach the tracker/);
  await page.poll(seated());
  assert.match(page.root.textContent, /^Players 1 of 4 seats/);
});

test('an ended sign-in asks you to sign in again', async () => {
  // The tracker's own 401, or Cloudflare Access sending the poll to its sign-in page.
  for (const answer of [{ status: 401 }, { status: 0, type: 'opaqueredirect' }]) {
    const page = await openPage(seated());
    await page.poll(answer);
    assert.equal(page.asked.redirect, 'manual');
    const link = page.root.all((e) => 'href' in e.attrs)[0];
    assert.deepEqual([link.textContent, link.attrs.href], ['Sign in again', '/play/lobby/0123abcd']);
    await page.poll(seated());
    assert.doesNotMatch(page.root.textContent, /Sign in/);
  }
});

test('a poll or a pick that hangs counts as failed in the end; a start or an import may take its time', async () => {
  const page = await openPage(seated({ opponents: ['b'] }));
  assert.ok(page.asked.signal instanceof AbortSignal);
  await page.root.querySelector('.lb-random').fire('click');
  assert.ok(page.asked.signal instanceof AbortSignal);
  page.root.querySelector('.lb-import-input').fire('input', { target: { value: 'https://a.test' } });
  page.root.querySelector('.lb-import').fire('submit');
  assert.deepEqual([JSON.parse(page.asked.body), page.asked.signal], [{ importUrl: 'https://a.test' }, undefined]);
  await tick();
  page.root.all((e) => e.attrs['data-key'] === 'start')[0].fire('click');
  assert.deepEqual([JSON.parse(page.asked.body), page.asked.signal], [{ start: true }, undefined]);
});

// A page whose every request waits until the test answers it: `asked` holds them in order.
async function openSlowPage() {
  const asked = [];
  const timeout = AbortSignal.timeout;
  AbortSignal.timeout = (ms) => ({ ms });
  try {
    const page = await openPage(seated());
    globalThis.fetch = (_url, { body, signal }) => new Promise((ok, no) => asked.push({
      body: JSON.parse(body),
      signal,
      answer: (r) => { ok({ ok: true, status: 200, type: 'basic', json: async () => r }); return tick(); },
      fail: (e) => { no(e); return tick(); },
    }));
    return { page, asked, restore: () => { AbortSignal.timeout = timeout; } };
  } catch (e) {
    AbortSignal.timeout = timeout;
    throw e;
  }
}

test('one poll at a time: the next waits for an answer or a failure', async (t) => {
  const { page, asked, restore } = await openSlowPage();
  t.after(restore);
  for (let i = 0; i < 5; i += 1) page.tick();
  assert.equal(asked.length, 1, 'a slow server gets no pile of polls');
  await asked[0].answer(seated());
  page.tick();
  page.tick();
  assert.equal(asked.length, 2, 'answered: the next tick polls again');
  await asked[1].fail(new DOMException('timed out', 'TimeoutError'));
  page.tick();
  assert.equal(asked.length, 3, 'a poll that hung does not end the polling');
  assert.ok(asked[2].signal.ms > 15000, 'the tracker waits 15 s for a game server');
  assert.ok(asked[2].signal.ms + 2 * 1500 < 20000, 'the others see you as gone after 20 s without a poll');
});

test('the first poll counts too', async () => {
  let asked = 0;
  const opened = openPage(seated());
  globalThis.fetch = () => { asked += 1; return new Promise(() => {}); };
  const page = await opened;
  page.tick();
  assert.equal(asked, 1);
});

test('what you do goes out at once during a slow poll, and the polls go on during a slow start', async (t) => {
  const { page, asked, restore } = await openSlowPage();
  t.after(restore);
  page.tick();
  page.root.querySelector('.lb-random').fire('click');
  assert.deepEqual(asked.map((a) => Object.keys(a.body)), [[], ['opponents']]);
  await asked[1].answer(seated({ opponents: ['b'] }));
  page.tick();
  assert.equal(asked.length, 2, 'the slow poll is still the one');
  page.root.all((e) => e.attrs['data-key'] === 'start')[0].fire('click');
  assert.deepEqual(asked[2].body, { start: true });
  await asked[0].answer(seated());
  page.tick();
  assert.deepEqual(asked.slice(3).map((a) => a.body), [{}], 'the start is not answered yet');
});

test('a change that did not get through says so', async () => {
  const page = await openPage(seated());
  globalThis.fetch = async () => { throw lost; };
  await page.root.querySelector('.lb-random').fire('click');
  await tick();
  assert.match(page.root.textContent, /Can’t reach the tracker/);
  assert.doesNotMatch(page.root.textContent, /Failed to fetch/);
});

test('without a game server Start is off and says why, once', () => {
  const problem = 'No game server is set up for this tracker';
  lobby.set(seated({ opponents: ['deck:7'], roster: [], problem, error: problem }));
  assert.equal(canStart(), false);
  assert.equal(startButton().attrs.title, problem);
  assert.equal(root.textContent.split(problem).length - 1, 1);
  assert.doesNotMatch(root.textContent, /Bracket 2 precons|Pick your commander below/);
  lobby.set(seated({ opponents: ['deck:7'], roster: [], problem, error: 'Not supported' }));
  assert.match(root.textContent, /Not supported/, 'another error still shows');
  lobby.set(seated({ opponents: ['a'] }));
  assert.ok(canStart());
  assert.ok(!('title' in startButton().attrs));
  assert.match(root.textContent, /Bracket 2 precons 4 decks/);
});

test('the invite link is the address the browser is on, https included', async () => {
  ids['lobby-link'] = new El('input');
  ids['lobby-link'].setAttribute('value', 'http://tracker.test/play/lobby/0123abcd');
  await openPage(seated());
  assert.equal(ids['lobby-link'].value, 'https://tracker.test/play/lobby/0123abcd');
  delete ids['lobby-link'];
});

test('the Activity asks before it ends a game, and names who is in it', async () => {
  const live = [
    { matchId: 'm1', who: 'Matt, Alex', against: '', seats: [], ticket: null, watchTicket: 'w' },
    { matchId: 'm2', who: 'Sam', against: 'Neyali', seats: [], ticket: null, watchTicket: 'w' },
  ];
  const app = ids.app = new El('div');
  document.body = Object.assign(new El('body'), { dataset: { clientId: 'c', lobby: 'v', legal: '' } });
  Object.defineProperty(document.body, 'classList', { value: { toggle() {} } });
  const realTimeout = globalThis.setTimeout;
  globalThis.setTimeout = (f, ms) => (ms > 1000 ? 0 : realTimeout(f, ms)); // Discord answers: no 15 s limits left behind
  document.querySelector = () => null;
  Object.assign(globalThis, { innerWidth: 1366, innerHeight: 768, addEventListener() {}, location: { origin: 'https://discord.test' } });
  window.parent = {};
  let poll;
  globalThis.setInterval = (f) => { poll = f; };
  const posted = [];
  globalThis.fetch = async (url, options) => {
    if (url.endsWith('room')) posted.push(JSON.parse(options.body));
    return { status: 200, json: async () => (url.endsWith('session') ? { session: 's', accessToken: 'a' } : { ...room(), live }) };
  };
  await import('./activity.mjs');
  await tick();
  await tick();
  globalThis.setTimeout = realTimeout;
  const buttons = (text) => app.all((e) => e.nodeName === 'BUTTON' && e.textContent === text);
  const ends = () => posted.filter((p) => 'endMatchId' in p).map((p) => p.endMatchId);

  assert.equal(buttons('End game').length, 2);
  await buttons('End game')[0].fire('click');
  assert.deepEqual(ends(), [], 'one press ends nothing');
  assert.match(app.textContent, /This ends the game for Matt, Alex\./);
  assert.equal(buttons('End game').length, 1, 'only that game asks');
  poll();
  await tick();
  assert.equal(buttons('End it').length, 1, 'a poll does not take the question away');
  await buttons('Keep playing')[0].fire('click');
  assert.deepEqual([buttons('End game').length, buttons('End it').length], [2, 0]);

  await buttons('End game')[1].fire('click');
  assert.match(app.textContent, /This ends the game for Sam\./);
  await buttons('End it')[0].fire('click');
  await tick();
  assert.deepEqual(ends(), ['m2']);
  assert.equal(buttons('End it').length, 0);
});
