// A scanning session: when a card counts (`watcher`), the list of what was scanned, which is kept in the browser's
// storage so that a reload loses nothing, and the pile a save went to (`pickPile`). Tested by tests/js/scan-session.test.mjs.

const AGREE = 2; // frames in a row that must name a card before it counts
export const AWAY_MS = 350; // how long a card must be out of sight before the same name can count again
const SETTLE_MS = 1500; // after the camera's zoom or flash changed, in which nothing is taken to have left
const SHAPE = 1.2; // an outline's score from which it is taken for a card: 93% of cards have it
const STUCK_MS = 1500; // how long a card must lie still, unrecognised, to be a failure

const length = ([ax, ay], [bx, by]) => Math.hypot(ax - bx, ay - by);

// Whether two outlines are the same card lying still.
export function sameplace(a, b) {
  return Boolean(a && b) && a.every((corner, i) => length(corner, b[i]) < 0.04 * length(a[0], a[1]));
}

// Turns frames into events. Each card counts once for as long as it lies there. `step` takes a frame:
//   card      the card's id if the frame is sure of it, else null
//   printing  the id of its printing, if that is sure too
//   there     the card that counted last can still be made out where it was, though perhaps not surely (glare)
//   shape     the likeliest outline ({quad, score}) if the frame isn't sure, or null
//   now       when the frame was taken, in ms
// and gives {type: 'add', printing}, {type: 'fail'} or null. A hand laying a second copy on the first covers it, and so
// it counts again.
export function watcher() {
  let current = null; // the card that counted last, until it leaves
  let away = null; // since when it has been out of sight
  let settled = 0; // when the camera is steady again
  let candidate = null; // {card, printing, frames}
  let stuck = null; // {quad, since, told}

  return {
    get current() { return current; },
    // The camera itself changed: the picture jumps, and goes light or dark, over the card that lies there.
    changed(now) {
      settled = now + SETTLE_MS;
    },
    // Take `card` as counted, when it was added by hand.
    took(card) {
      current = card;
      candidate = null;
      away = null;
    },
    step({ card, printing = null, there = false, shape = null, now }) {
      if (card) {
        stuck = null;
        if (card === current) {
          away = null;
          candidate = null;
          return null;
        }
        const agrees = candidate?.card === card;
        candidate = {
          card, frames: agrees ? candidate.frames + 1 : 1,
          printing: agrees && candidate.printing !== printing ? null : printing,
        };
        if (candidate.frames < AGREE) return null;
        const event = { type: 'add', printing: candidate.printing };
        current = card;
        candidate = null;
        away = null;
        return event;
      }
      candidate = null;
      if (there) {
        away = null;
        stuck = null;
        return null;
      }
      if (now < settled) return null;
      away ??= now;
      if (now - away >= AWAY_MS) current = null;
      if (!shape || shape.score < SHAPE) {
        stuck = null;
        return null;
      }
      if (!sameplace(stuck?.quad, shape.quad)) {
        stuck = { quad: shape.quad, since: now, told: false };
        return null;
      }
      if (stuck.told || now - stuck.since < STUCK_MS) return null;
      stuck.told = true;
      return { type: 'fail' };
    },
  };
}

const KEY = 'scan-session';
const UNDO = 50;

// The list, in scan order: the last card is on top of the pile. An entry is
//   {key, card, name, printing: {id, set, number, finishes} | null, finish, near: [ids of the nearest printings]}
export function session(storage, newId = () => crypto.randomUUID()) {
  let state = null;
  try {
    state = JSON.parse(storage.getItem(KEY));
  } catch { /* unreadable: start again */ }
  if (!Array.isArray(state?.cards)) state = { id: newId(), next: 1, cards: [] };
  const before = [];

  const change = (cards) => {
    before.push(state.cards);
    if (before.length > UNDO) before.shift();
    state = { ...state, cards };
    keep();
  };
  const keep = () => {
    try {
      storage.setItem(KEY, JSON.stringify(state));
    } catch { /* full or blocked: it still works until the page closes */ }
  };
  const edit = (key, fields) => change(state.cards.map((c) => (c.key === key ? { ...c, ...fields } : c)));

  return {
    get id() { return state.id; },
    get size() { return state.cards.length; },
    get canUndo() { return before.length > 0; },
    // From the top of the pile down: the last card scanned comes first.
    pile: () => [...state.cards].reverse(),
    add({ card, name, printing = null, near = [] }) {
      const entry = { key: state.next, card, name, printing, finish: finishes(printing)[0], near };
      state = { ...state, next: state.next + 1 };
      change([...state.cards, entry]);
      return entry;
    },
    // Another copy of an entry, right on top of it.
    again(key) {
      const at = state.cards.findIndex((c) => c.key === key);
      const copy = { ...state.cards[at], key: state.next };
      state = { ...state, next: state.next + 1 };
      change([...state.cards.slice(0, at + 1), copy, ...state.cards.slice(at + 1)]);
    },
    remove: (key) => change(state.cards.filter((c) => c.key !== key)),
    pick(key, printing) {
      const { finish } = state.cards.find((c) => c.key === key);
      const comes = finishes(printing);
      edit(key, { printing, finish: comes.includes(finish) ? finish : comes[0] });
    },
    nextFinish(key) {
      const { printing, finish } = state.cards.find((c) => c.key === key);
      const comes = finishes(printing);
      edit(key, { finish: comes[(comes.indexOf(finish) + 1) % comes.length] });
    },
    undo() {
      if (!before.length) return;
      state = { ...state, cards: before.pop() };
      keep();
    },
    // Call before a save: these are the cards it is about. Its answer may get lost, and more cards be scanned after.
    sending() {
      state = { ...state, sent: state.cards.map((c) => c.key) };
      keep();
    },
    // The save got there: a new list, with only the cards scanned since.
    saved() {
      before.length = 0;
      state = { id: newId(), next: state.next, cards: state.cards.filter((c) => !state.sent?.includes(c.key)) };
      keep();
    },
    // What to send to save it, in scan order.
    body: (where) => ({
      session: state.id,
      cards: state.cards.map(({ name, printing, finish, near }) => ({
        name, scryfall_id: printing?.id ?? null, finish, like: near[0] ?? null,
      })),
      ...where,
    }),
  };
}

// After a save to a pile: the "Save to" list has that pile, new or not, with its size now, and it is the one picked. So
// the next save goes on top of it, and isn't a second new pile of the same name.
export function pickPile(select, { pile_id: id, pile_name: name, pile_cards: cards }) {
  const make = (tag, props) => Object.assign(select.ownerDocument.createElement(tag), props);
  const value = `pile-${id}`;
  let option = [...select.options].find((o) => o.value === value);
  if (!option) {
    let group = select.querySelector('[data-piles]');
    if (!group) {
      group = make('optgroup', { label: 'On top of a pile' });
      group.setAttribute('data-piles', '');
      select.options[0].after(group);
    }
    option = make('option', { value });
    group.prepend(option); // newest first
  }
  option.textContent = `${name} (${cards})`;
  select.value = value;
}

// The finishes a printing comes in, the likeliest first. The camera can't see foil.
export function finishes(printing) {
  const all = ['nonfoil', 'foil', 'etched'];
  return printing ? all.filter((f) => printing.finishes.includes(f)) : ['nonfoil', 'foil'];
}
