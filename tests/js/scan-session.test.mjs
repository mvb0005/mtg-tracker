// When a scanned card counts, the list it goes on (web/static/scan-session.js) and the buzz (scan-signal.js).
import assert from 'node:assert/strict';
import { test } from 'node:test';
import { finishes, pickPile, sameplace, session, watcher } from './scan-session.mjs';
import { signals } from './scan-signal.mjs';

const QUAD = [[100, 100], [400, 100], [400, 520], [100, 520]];
const CARD = { quad: QUAD, score: 1.4 };

// Plays frames 200 ms apart and gives the events as text: "A" sure of card A, "a" A made out but not sure, "#" a
// card-shaped thing it can't name, "~" a faint shape, "." nothing.
function play(frames, watch = watcher(), start = 0) {
  return [...frames].flatMap((frame, i) => {
    const event = watch.step({
      card: /[A-Z]/.test(frame) ? frame : null, there: /[a-z]/.test(frame),
      shape: { '#': CARD, '~': { quad: QUAD, score: 0.8 } }[frame] ?? null, now: start + i * 200,
    });
    return event ? [`${event.type}@${i}`] : [];
  });
}

test('a card counts once, in its second frame, however long it lies there', () => {
  assert.deepEqual(play('.AAAAAAAAAA'), ['add@2']);
  assert.deepEqual(play('.A.A.AB'), []); // never twice running
});

test('glare on a card is not a second card', () => {
  assert.deepEqual(play('AAaaaaaaAAA'), ['add@1']);
  assert.deepEqual(play('AA.AA.AA'), ['add@1']); // a single lost frame
  assert.deepEqual(play('AABAA'), ['add@1']); // a single wrong one
});

test('a different card counts at once, and the first again after it', () => {
  assert.deepEqual(play('AABBAA'), ['add@1', 'add@3', 'add@5']);
});

test('a second copy counts when the hand laying it has covered the first', () => {
  assert.deepEqual(play('AAA...AAA'), ['add@1', 'add@7']);
  assert.deepEqual(play('AAA###AAA'), ['add@1', 'add@7']);
  assert.deepEqual(play('AAA..AAA'), ['add@1']); // 200 ms: a hand sweeping past
});

test('a card it cannot name fails once, after lying still', () => {
  assert.deepEqual(play('########################'), ['fail@8']); // 1.6 s
  assert.deepEqual(play('####.####.####.####'), []);
  assert.deepEqual(play('#########.#########'), ['fail@8', 'fail@18']); // the next one
  assert.deepEqual(play('AA#########'), ['add@1', 'fail@10']);
});

test('an empty table, or a card it knows, is no failure', () => {
  assert.deepEqual(play('~~~~~~~~~~~~~~~~~~~~'), []);
  assert.deepEqual(play('AAaaaaaaaaaaaaaaaaaaa'), ['add@1']);
});

test('the camera changing its zoom or flash is not the card leaving', () => {
  const watch = watcher();
  play('AA', watch);
  watch.changed(400);
  assert.deepEqual(play('.......AA', watch, 400), []); // 1.4 s
  assert.deepEqual(play('...AA', watch, 2200), ['add@4']);
});

test('a moving card is not lying still', () => {
  const watch = watcher();
  const events = Array.from({ length: 30 }, (_, i) => watch.step({
    card: null, shape: { quad: QUAD.map(([x, y]) => [x + i * 15, y]), score: 1.4 }, now: i * 200,
  }));
  assert.ok(events.every((event) => event === null));
  assert.ok(sameplace(QUAD, QUAD.map(([x, y]) => [x + 8, y - 8])));
  assert.ok(!sameplace(QUAD, null));
});

test('the printing counts only if both frames give the same', () => {
  const add = (...printings) => {
    const watch = watcher();
    return printings.map((printing, now) => watch.step({ card: 'A', printing, now })).at(-1).printing;
  };
  assert.equal(add('p1', 'p1'), 'p1');
  assert.equal(add('p1', 'p2'), null);
  assert.equal(add('p1', null), null);
  assert.equal(add(null, 'p1'), null);
});

test('a card added by hand does not count again while it lies there', () => {
  const watch = watcher();
  play('#########', watch);
  watch.took('A');
  assert.deepEqual(play('AAAA', watch, 2000), []);
});

function memory(start = {}) {
  const items = { ...start };
  return { getItem: (k) => items[k] ?? null, setItem: (k, v) => { items[k] = v; }, items };
}
let ids = 0;
const open = (storage = memory()) => session(storage, () => `session-${++ids}`);
const P1 = { id: 'p1', set: 'aaa', number: '1', finishes: ['nonfoil', 'foil'] };
const FOIL = { id: 'p2', set: 'bbb', number: '2', finishes: ['foil'] };
const names = (list) => list.pile().map((c) => c.name);

test('the pile is the scan order turned over, and is saved in scan order', () => {
  const list = open();
  for (const name of ['First', 'Second', 'Third']) list.add({ card: name, name });
  assert.deepEqual(names(list), ['Third', 'Second', 'First']);
  const body = list.body({ pile_name: 'Box' });
  assert.deepEqual(body.cards.map((c) => c.name), ['First', 'Second', 'Third']);
  assert.equal(body.pile_name, 'Box');
  assert.equal(body.session, list.id);
});

test('another copy lies on top of the first, removing takes one, and undo takes back any change', () => {
  const list = open();
  list.add({ card: 'a', name: 'A' });
  list.add({ card: 'b', name: 'B' });
  list.again(1);
  assert.deepEqual(names(list), ['B', 'A', 'A']);
  list.remove(1);
  assert.deepEqual(names(list), ['B', 'A']);
  list.undo();
  list.undo();
  assert.deepEqual(names(list), ['B', 'A']);
  list.undo();
  list.undo();
  assert.ok(!list.canUndo);
  assert.equal(list.size, 0);
  list.add({ card: 'c', name: 'C' });
  list.again(list.pile()[0].key);
  assert.equal(new Set(list.pile().map((c) => c.key)).size, 2); // keys are never used twice
});

test('a printing that is not sure is left out, and can be picked', () => {
  const list = open();
  const { key } = list.add({ card: 'a', name: 'A', near: ['p9', 'p1'] });
  assert.deepEqual(list.body({}).cards, [{ name: 'A', scryfall_id: null, finish: 'nonfoil', like: 'p9' }]);
  list.nextFinish(key);
  list.pick(key, P1);
  assert.deepEqual(list.body({}).cards, [{ name: 'A', scryfall_id: 'p1', finish: 'foil', like: 'p9' }]);
  list.nextFinish(key);
  assert.equal(list.pile()[0].finish, 'nonfoil');
  list.pick(key, FOIL); // it only comes in foil
  assert.equal(list.pile()[0].finish, 'foil');
  list.pick(key, null);
  assert.equal(list.body({}).cards[0].scryfall_id, null);
  assert.equal(list.add({ card: 'f', name: 'F', printing: FOIL }).finish, 'foil');
  assert.deepEqual(finishes(null), ['nonfoil', 'foil']);
});

test('a reload keeps the list and its id; saving starts a new one', () => {
  const storage = memory();
  const list = open(storage);
  list.add({ card: 'a', name: 'A', printing: P1 });
  const again = open(storage);
  assert.deepEqual([again.id, again.pile()], [list.id, list.pile()]);
  again.sending();
  again.saved();
  assert.notEqual(again.id, list.id);
  assert.equal(open(storage).size, 0);
});

test('cards scanned after a save whose answer was lost are kept', () => {
  const storage = memory();
  const list = open(storage);
  list.add({ card: 'a', name: 'A' });
  list.sending();
  const again = open(storage); // even over a reload
  again.add({ card: 'b', name: 'B' });
  again.add({ card: 'a', name: 'A' });
  again.saved(); // the server says the first save had arrived
  assert.deepEqual(names(again), ['A', 'B']);
  assert.notEqual(again.id, list.id);
});

test('storage that is broken, full or blocked does not stop a scan', () => {
  assert.equal(open(memory({ 'scan-session': '{nonsense' })).size, 0);
  const list = open({ getItem: () => { throw new Error('blocked'); }, setItem: () => { throw new Error('full'); } });
  list.add({ card: 'a', name: 'A' });
  assert.equal(list.size, 1);
});

// A <select> just big enough for pickPile.
function select(piles) {
  const node = (tag) => ({
    tag, kids: [], data: false,
    setAttribute(name) { this.data = name === 'data-piles'; },
    prepend(kid) { this.kids.unshift(kid); },
    after(kid) { top.kids.splice(top.kids.indexOf(this) + 1, 0, kid); },
  });
  const option = (value, textContent) => Object.assign(node('option'), { value, textContent });
  const top = {
    ...node('select'),
    value: 'new',
    ownerDocument: { createElement: node },
    get options() { return this.kids.flatMap((k) => (k.tag === 'option' ? [k] : k.kids)); },
    querySelector() { return this.kids.find((k) => k.data) ?? null; },
  };
  top.kids.push(option('new', 'A new pile'));
  if (piles.length) top.kids.push(Object.assign(node('optgroup'), { data: true, kids: piles.map((p) => option(...p)) }));
  top.kids.push(Object.assign(node('optgroup'), { kids: [option('deck-1', 'Dragons')] }));
  return top;
}
const shown = (s) => s.options.map((o) => `${o.value} ${o.textContent}`);

test('a pile just made is picked for the next save, in a list that had none or some', () => {
  const box = { pile_id: 3, pile_name: 'Box', pile_cards: 5 };
  const none = select([]);
  pickPile(none, box);
  assert.deepEqual(shown(none), ['new A new pile', 'pile-3 Box (5)', 'deck-1 Dragons']);
  assert.equal(none.value, 'pile-3');
  const some = select([['pile-2', 'Old (9)']]);
  pickPile(some, box);
  assert.deepEqual(shown(some), ['new A new pile', 'pile-3 Box (5)', 'pile-2 Old (9)', 'deck-1 Dragons']);
});

test('a pile already in the list only gets its new size', () => {
  const list = select([['pile-3', 'Box (5)']]);
  pickPile(list, { pile_id: 3, pile_name: 'Box', pile_cards: 8 });
  assert.deepEqual(shown(list), ['new A new pile', 'pile-3 Box (8)', 'deck-1 Dragons']);
  assert.equal(list.value, 'pile-3');
});

test('a buzz for a card, another for a failure', () => {
  const buzzes = [];
  const signal = signals({ navigator: { vibrate: (pattern) => buzzes.push(pattern) } });
  signal.ready();
  assert.deepEqual([signal.give('add'), signal.give('fail')], ['buzz', 'buzz']);
  assert.equal(typeof buzzes[0], 'number');
  assert.ok(buzzes[1].length > 1);
});

test('without vibration (iPhone) it is a sound, made ready by a tap', () => {
  const tones = [];
  class AudioContext {
    currentTime = 0;
    destination = {};
    resumed = 0;
    resume() { this.resumed++; }
    createGain() { return { gain: {}, connect() {} }; }
    createOscillator() {
      const tone = { frequency: {}, connect: (to) => to, start() { tones.push(tone.frequency.value); }, stop() {} };
      return tone;
    }
  }
  const signal = signals({ navigator: {}, AudioContext });
  assert.equal(signal.give('add'), 'none'); // before the tap
  signal.ready();
  assert.equal(signal.give('add'), 'sound');
  assert.equal(signal.give('fail'), 'sound');
  assert.equal(tones.length, 3);
  assert.notEqual(tones[0], tones[1]);
  assert.equal(signals({ navigator: {} }).give('add'), 'none');
});
