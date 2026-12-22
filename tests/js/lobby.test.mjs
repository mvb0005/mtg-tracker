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
