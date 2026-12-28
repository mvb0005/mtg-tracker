// The shareable /play/lobby/<code>: the shared lobby (discord/static/lobby.js), polled from this page's URL.
const { createLobby, el } = await import(`/discord/static/lobby.js?v=${document.getElementById('lobby').dataset.lobby}`);

const POLL_MS = 1500;
const HUNG_MS = 20000; // longer than the tracker itself waits for the game server
// The same for a poll, which the next one waits for: also short enough that a hung one doesn't make us look gone
// to the others (lobbies.STALE, 20 s), which would drop our pick.
const POLL_HUNG_MS = 16000;
let polling = false; // a poll isn't answered yet: more of them would only slow a slow server down
let sent = 0; // the last change we sent: a poll answered after it is stale
let picking = 0; // deck and AI changes not answered yet: the server may answer a later poll before them
let leaving = false; // our game started and we're on our way to its table: keep the "Starting…" screen
let failed = 0; // polls in a row without an answer
let trouble = null; // what to say about them, above the lobby

class SignedOut extends Error {}
const UNREACHABLE = 'Can’t reach the tracker, trying again…';

async function send(change = {}) {
  const mine = Object.keys(change).length ? ++sent : sent;
  const pick = 'deckId' in change || 'opponents' in change;
  const early = !Object.keys(change).length && picking > 0;
  const hung = Object.keys(change).length ? HUNG_MS : POLL_HUNG_MS;
  const slow = 'start' in change || 'importUrl' in change; // these can take a minute
  if (pick) picking += 1;
  const res = await fetch(location.pathname, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(change),
    redirect: 'manual', // Cloudflare Access answers an ended sign-in with a redirect to its own page
    signal: slow ? undefined : AbortSignal.timeout(hung),
  }).catch(() => { throw new Error(UNREACHABLE); }).finally(() => { if (pick) picking -= 1; });
  if (res.status === 401 || res.type === 'opaqueredirect') throw new SignedOut('Your sign-in has ended.');
  if (!res.ok) throw new Error(`Lobby failed (${res.status})`);
  const body = await res.json();
  failed = 0;
  trouble = null;
  if (mine < sent || early || leaving) return body; // it may miss a change of ours, or we're leaving
  // A game with a seat for us started while we were here, whoever pressed Start: straight to the table. One
  // that was already on when the page opened is one we came back from: takeover shows the way to it.
  if (body.started?.tableUrl && lobby.room && lobby.room.started?.matchId !== body.started.matchId) {
    // Drawing the started lobby first would flash an empty seat list (the seated players are at the table now).
    leaving = true;
    location.href = body.started.tableUrl;
    return body;
  }
  lobby.set(body);
  return body;
}

const troubleLine = () => (trouble instanceof SignedOut
  ? el('p', { class: 'flash err' }, `${trouble.message} `, el('a', { href: location.pathname }, 'Sign in again'))
  : trouble && el('p', { class: 'flash err' }, trouble.message));

function pollFailed(e) {
  failed += 1;
  if (leaving) return;
  if (e instanceof SignedOut) trouble = e;
  else if (failed >= 3) trouble = new Error(UNREACHABLE);
  else if (!lobby.room) trouble = e; // nothing else to show yet
  if (lobby.room) lobby.render();
  else document.getElementById('lobby').replaceChildren(troubleLine());
}

const lobby = createLobby({
  root: document.getElementById('lobby'),
  send: (change) => send(change).catch((e) => lobby.set({ ...lobby.room, error: e.message })),
  start: async () => {
    try {
      await send({ start: true });
    } catch (e) {
      lobby.set({ ...lobby.room, error: e.message });
      return;
    }
    if (leaving) await new Promise(() => {}); // keep showing "Starting…" until the browser leaves this page
  },
  cardImg: (name) => `/discord/api/card-img?name=${encodeURIComponent(name)}`,
  decksTitle: 'Your decks',
  noDecks: 'No commander decks yet. Import a URL or make one under Decks.',
  note: 'subtle',
  error: 'flash err',
  // Your own game is on: the way back to your seat, instead of picking for a game that can't start yet.
  takeover: (r) => (r.started?.tableUrl
    ? el('div', { 'data-key': 'on' },
        troubleLine(),
        el('h2', {}, 'Your game is on'),
        el('div', { class: 'lb-actions' }, el('a', { class: 'btn primary', href: r.started.tableUrl }, 'Rejoin')))
    : null),
  top: (r) => [
    troubleLine(),
    r.started && !r.started.ticket
      ? el('p', { class: 'subtle' }, 'This lobby’s game is on. You can spectate it from At the tables above (reload), or join the next one.')
      : null,
  ],
});

const copyBtn = document.getElementById('lobby-copy');
const linkInp = document.getElementById('lobby-link');
if (linkInp) linkInp.value = location.origin + location.pathname; // the server sees http behind the tunnel
if (copyBtn && linkInp) {
  copyBtn.addEventListener('click', async () => {
    linkInp.select();
    try {
      await navigator.clipboard.writeText(linkInp.value);
      copyBtn.textContent = 'Copied';
    } catch {
      copyBtn.textContent = 'Select and copy';
    }
    setTimeout(() => { copyBtn.textContent = 'Copy link'; }, 1500);
  });
}

// Back from the table with the Back button restores this page as it was left, mid-"Starting…": reload it.
window.addEventListener('pageshow', (e) => { if (e.persisted) location.reload(); });

function poll() {
  if (polling || leaving) return; // leaving would only cancel it
  polling = true;
  send().catch(pollFailed).finally(() => { polling = false; });
}
poll();
setInterval(poll, POLL_MS);
