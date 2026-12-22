// The lobby both lobby pages draw: the tracker's shareable /play/lobby/<code> (web/static/play-lobby.js) and
// the Discord Activity's (activity.js). Who is here, the open seats, the AIs, the decks to pick from, a deck
// import and a commander preview. It lives under /discord/ because inside Discord only that is reachable.
// Each page imports it at the version its template names (data-lobby) and supplies what differs: how to
// reach the server, the URLs (inside Discord they go through its proxy), avatars, and what goes above the
// list. Both servers send the same lobby shape (play/routes.py lobby_view).

const handlers = new Set(); // the on… properties el() has set on anything, for patch()

export function el(tag, attrs = {}, ...children) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === 'class') e.className = v;
    else if (k.startsWith('on')) {
      handlers.add(k);
      e[k] = v;
    } else if (v === true) e.setAttribute(k, '');
    else if (v !== false && v != null) e.setAttribute(k, v);
  }
  for (const c of children.flat(Infinity)) if (c != null && c !== false) e.append(c);
  return e;
}

// Whether an element on the page can become `next`: they have the same data-key, or neither has one and they
// say the same. Without a key a new text means a new element, so a button never turns into another one (the
// next game's "End game") while it is being pressed or has the focus.
function same(old, next) {
  if (old.nodeName !== next.nodeName) return false;
  const key = next.getAttribute?.('data-key');
  if (key !== old.getAttribute?.('data-key')) return false;
  return key != null || old.textContent === next.textContent;
}

// Makes `parent` hold `next`, keeping the nodes it already has wherever they still fit: a click under way, the
// focus and the scroll position survive a redraw. Nodes that stay in order are never moved, which would drop
// their focus.
function patch(parent, next) {
  const old = [...parent.childNodes];
  const nodes = next.map((node) => {
    const i = old.findIndex((o) => same(o, node));
    if (i < 0) return node;
    const [kept] = old.splice(i, 1);
    if (kept.attributes) patchElement(kept, node);
    return kept;
  });
  for (const gone of old) gone.remove();
  nodes.forEach((node, i) => {
    if (parent.childNodes[i] !== node) parent.insertBefore(node, parent.childNodes[i] ?? null);
  });
}

function patchElement(e, next) {
  for (const { name } of [...e.attributes]) if (next.getAttribute(name) == null) e.removeAttribute(name);
  for (const { name, value } of [...next.attributes]) if (e.getAttribute(name) !== value) e.setAttribute(name, value);
  for (const k of handlers) if (e[k] !== next[k]) e[k] = next[k];
  if (e.nodeName === 'INPUT') { // what was typed or picked is not in the attributes
    if (e.value !== next.value) e.value = next.value;
    if (e.checked !== next.checked) e.checked = next.checked;
  }
  patch(e, [...next.childNodes]);
}

/**
 * opts:
 *   root            the element the lobby draws into
 *   send(change)    posts a change to the server; the page hands the answer back with set()
 *   start()         starts the game; may return a promise, and the button says "Starting…" until it settles
 *   cardImg(name)   a commander's image URL
 *   face(member)    the member's picture, or null
 *   decksTitle      the heading over the decks you can pick
 *   noDecks         what to say when there are none
 *   note, error     the page's classes for quiet text and errors
 *   title()         nodes above everything (optional)
 *   takeover(room)  an element to show instead of the lobby, or null (optional)
 *   top(room, me)   nodes between the problem line and the players (optional)
 *   notes(room)     notes beside the start button (optional)
 */
export function createLobby(opts) {
  const { root } = opts;
  let room = null;
  let preview = null; // the commander card shown enlarged
  let importing = false;
  let importDraft = ''; // the import box's text, kept across redraws
  let pressedStart = false; // Start was clicked and the page's start() hasn't settled yet

  // Show "Starting…" from the click on: the server's own `starting` only arrives with a later answer.
  async function pressStart() {
    if (pressedStart) return;
    pressedStart = true;
    render();
    try {
      await opts.start();
    } catch {
      // the page reports its own errors (into room.error)
    } finally {
      pressedStart = false;
      render();
    }
  }

  // Each commander's art loads once, outside the redraws (every poll draws the lobby again, see patch()).
  // Until it has loaded, or if Scryfall doesn't know the name, the row shows a placeholder.
  const art = new Map();
  const hasArt = (name) => {
    if (!name) return false;
    if (!art.has(name)) {
      art.set(name, 'loading');
      const img = new Image();
      img.onload = () => { art.set(name, 'ok'); render(); };
      img.onerror = () => art.set(name, 'missing');
      img.src = opts.cardImg(name);
    }
    return art.get(name) === 'ok';
  };

  const stats = (item) => [item.manaCost, item.typeLine, item.pt].filter(Boolean).join(' · ');

  function show(...children) {
    patch(root, [opts.title?.(), ...children].flat(Infinity).filter((c) => c != null && c !== false));
  }

  function change(next) {
    room = { ...room, ...next };
    render();
    opts.send(next);
  }

  function openPreview(e, item) {
    e.preventDefault();
    e.stopPropagation();
    preview = item;
    render();
  }

  function closePreview() {
    preview = null;
    render();
  }

  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && preview) closePreview();
  });

  function aiDeck(key) {
    if (String(key).startsWith('deck:')) {
      const raw = String(key).slice(5);
      const d = [...room.decks, ...(room.shared || [])].find((x) => String(x.id) === raw);
      return d ? { ...d, deck: d.name } : null;
    }
    return room.roster.find((o) => o.id === key) || null;
  }

  // A precon no seat at the table is playing yet, while there is one.
  function randomPrecon() {
    const taken = new Set([...room.opponents, ...room.members.map((m) => m.deck?.id)].map(String));
    const free = room.roster.filter((o) => !taken.has(String(o.id)));
    const pool = free.length ? free : room.roster;
    return pool[Math.floor(Math.random() * pool.length)].id;
  }

  function render() {
    const r = room;
    if (!r) return;
    const own = opts.takeover?.(r);
    if (own) {
      patch(root, [own]);
      return;
    }
    const me = r.members.find((m) => m.id === r.you);
    const seated = r.members.filter((m) => m.deck);
    const seats = seated.length + r.opponents.length;
    const full = seats >= r.maxSeats;
    const starting = r.starting || pressedStart;
    const ready = seated.length > 0 && seats >= 2 && seats <= r.maxSeats && !starting && !r.started && !r.problem;

    const mini = (item, fallback) => (hasArt(item?.commander)
      ? el('img', {
          class: 'lb-mini',
          src: opts.cardImg(item.commander),
          alt: item.commander,
          title: `View ${item.commander}`,
          onclick: (e) => openPreview(e, item),
        })
      : el('span', { class: 'lb-mini empty' }, fallback));

    const seat = (key, cls, ...children) => el('li', { 'data-key': key }, el('div', { class: `lb-seat ${cls}`, 'data-key': 'seat' }, ...children));
    const players = el('ul', { class: 'lb-seats', 'data-key': 'seats' },
      r.members.map((m) => {
        const pic = opts.face?.(m);
        const name = m.id === r.you ? `${m.name} (you)` : m.guest ? `${m.name} (guest)` : m.name;
        return seat(`member:${m.id}`, '',
          mini(m.deck, '?'),
          pic,
          el('div', { class: 'lb-text' },
            el('span', { class: 'lb-name' }, name),
            el('span', { class: 'lb-meta' }, m.deck ? `${m.deck.commander} · ${m.deck.name}` : 'Picking a deck…')));
      }),
      r.opponents.map((key, idx) => {
        const info = aiDeck(key);
        const title = info ? info.commander : String(key);
        const sub = info ? [info.archetype, info.deck || info.name].filter(Boolean).join(' · ') : 'AI';
        const nth = r.opponents.slice(0, idx).filter((o) => o === key).length; // the same AI can sit twice
        return seat(`ai:${key}:${nth}`, 'ai',
          mini(info, 'AI'),
          el('div', { class: 'lb-text' },
            el('span', { class: 'lb-name' }, `${title} · AI`),
            el('span', { class: 'lb-meta' }, sub)),
          el('button', {
            type: 'button',
            class: 'icon-btn lb-remove',
            title: `Remove ${title}`,
            onclick: () => change({ opponents: r.opponents.filter((_, i) => i !== idx) }),
          }, '×'));
      }),
      // Open seats keep the list at the table's size, so adding an AI doesn't push the page down.
      Array.from({ length: Math.max(0, r.maxSeats - r.members.length - r.opponents.length) }, (_, i) =>
        seat(`open:${r.members.length + r.opponents.length + i}`, 'open',
          el('span', { class: 'lb-mini open' }),
          el('div', { class: 'lb-text' },
            el('span', { class: 'lb-name' }, 'Open seat'),
            el('span', { class: 'lb-meta' }, 'Pick a deck below, hit + to add an AI, or take a random one')),
          r.roster.length ? el('button', {
            type: 'button',
            class: 'lb-random',
            title: 'Add an AI playing a random precon',
            onclick: () => change({ opponents: [...r.opponents, randomPrecon()] }),
          }, 'Random') : null)),
    );

    const deckRow = (item, pickId, aiKey, deckName) => {
      const cmd = item.commander || deckName;
      const line = stats(item);
      return el('li', { class: 'lb-deck', 'data-key': `deck:${pickId}` },
        el('label', { class: 'lb-pick', 'data-key': 'pick' },
          el('input', {
            type: 'radio',
            name: 'deck',
            value: String(pickId),
            checked: String(me?.deck?.id) === String(pickId),
            onchange: () => opts.send({ deckId: pickId }),
          }),
          hasArt(item.commander) ? el('img', {
            class: 'lb-thumb',
            src: opts.cardImg(item.commander),
            alt: cmd,
            title: 'Click to enlarge the commander',
            onclick: (e) => openPreview(e, item),
          }) : el('span', { class: 'lb-thumb empty' }, 'CMD'),
          el('div', { class: 'lb-deck-body' },
            el('div', { class: 'lb-deck-head' },
              el('span', { class: 'lb-name' }, cmd),
              item.archetype ? el('span', { class: 'lb-tag' }, item.archetype) : null),
            line ? el('div', { class: 'lb-stats' }, line) : null,
            el('div', { class: 'lb-meta' }, item.plan ? `${item.plan} (${deckName})` : deckName),
            item.oracleText ? el('div', { class: 'lb-oracle' }, item.oracleText) : null)),
        el('button', {
          type: 'button',
          class: 'icon-btn lb-add',
          disabled: full,
          title: full ? `Table is full (${r.maxSeats} seats)` : `Add AI playing ${cmd}`,
          onclick: () => { if (!full) change({ opponents: [...r.opponents, aiKey] }); },
        }, '+'));
    };

    const submitImport = async (e) => {
      e.preventDefault();
      const url = importDraft.trim();
      if (!url || importing) return;
      importing = true;
      render();
      try {
        await opts.send({ importUrl: url });
        if (!room?.error) importDraft = '';
      } finally {
        importing = false;
        render();
      }
    };

    const modal = preview ? el('div', { class: 'lb-modal', onclick: closePreview },
      el('div', { class: 'lb-modal-box', onclick: (e) => e.stopPropagation() },
        hasArt(preview.commander)
          ? el('img', { class: 'lb-modal-img', src: opts.cardImg(preview.commander), alt: preview.commander })
          : null,
        el('div', { class: 'lb-modal-info' },
          el('span', { class: 'lb-name' }, preview.commander),
          stats(preview) ? el('span', { class: 'lb-stats' }, stats(preview)) : null,
          preview.oracleText ? el('p', { class: 'lb-oracle full' }, preview.oracleText) : null,
          el('div', {}, el('button', { type: 'button', onclick: closePreview }, 'Close'))))) : null;

    show(
      r.problem ? el('p', { class: opts.error }, r.problem) : null,
      opts.top?.(r, me),
      el('h2', {}, 'Players ', el('span', { class: opts.note }, `${seats} of ${r.maxSeats} seats`)),
      players,
      el('div', { class: 'lb-actions', 'data-key': 'actions' },
        el('button', { type: 'button', class: 'primary', 'data-key': 'start', disabled: !ready, 'aria-busy': starting ? 'true' : null,
          title: r.problem, onclick: pressStart },
          starting ? 'Starting… setting up the table' : `Start game · ${seats} seat${seats === 1 ? '' : 's'}`),
        starting ? el('span', { class: opts.note }, 'This can take up to a minute while a table comes up.')
          : null,
        !full && !starting && !r.problem ? el('span', { class: opts.note }, 'Pick your commander below, or hit + to add an AI.') : null,
        opts.notes?.(r, seated)),
      r.error && r.error !== r.problem ? el('p', { class: opts.error }, r.error) : null,
      el('h2', {}, 'Import a deck'),
      el('form', { class: 'lb-import', 'data-key': 'import', onsubmit: submitImport },
        el('input', {
          type: 'text',
          class: 'lb-import-input',
          placeholder: 'Paste Moxfield, Archidekt, TappedOut, or MTGGoldfish deck URL…',
          value: importDraft,
          disabled: importing,
          oninput: (e) => { importDraft = e.target.value; },
        }),
        el('button', { type: 'submit', disabled: importing }, importing ? 'Importing…' : 'Import URL')),
      el('h2', {}, opts.decksTitle),
      r.decks.length
        ? el('ul', { class: 'lb-decks', 'data-key': 'own' }, r.decks.map((d) => deckRow(d, d.id, `deck:${d.id}`, d.name)))
        : el('p', { class: opts.note }, opts.noDecks),
      r.shared?.length ? [
        el('h2', {}, 'Shared decks ', r.sharedBy ? el('span', { class: opts.note }, `${r.sharedBy}’s`) : null),
        el('ul', { class: 'lb-decks', 'data-key': 'shared' }, r.shared.map((d) => deckRow(d, d.id, `deck:${d.id}`, d.name))),
      ] : null,
      r.roster.length ? [
        el('h2', {}, 'Bracket 2 precons ', el('span', { class: opts.note }, `${r.roster.length} decks`)),
        el('ul', { class: 'lb-decks', 'data-key': 'precons' }, r.roster.map((o) => deckRow(o, o.id, o.id, o.deck))),
      ] : null,
      modal,
    );
  }

  return {
    get room() { return room; },
    set(next) { room = next; render(); },
    render,
  };
}
