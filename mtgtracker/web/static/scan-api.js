// Everything the scanner sends, and the only file that sends anything: fingerprints to look up, and the names and
// printings of a session to save. No picture goes in either, and no route would take one (web/api/v1/scan.py).

const MOST = 40 * 24; // 32-bit words in a lookup, as the server allows

async function ask(url, options) {
  const response = await fetch(url, options);
  const answer = await response.json().catch(() => null);
  if (response.ok && answer) return answer;
  const error = new Error(answer?.error?.message ?? `The site answered ${response.status}. You may need to sign in again.`);
  error.code = answer?.error?.code;
  throw error;
}

export function lookup(prints) {
  if (!(prints instanceof Uint32Array) || prints.length > MOST) throw new TypeError('Only fingerprints are sent');
  return ask('/api/v1/scan/lookup', {
    method: 'POST', headers: { 'Content-Type': 'application/octet-stream' }, body: prints,
  });
}

export const printings = (card) => ask(`/api/v1/scan/printings/${encodeURIComponent(card)}`).then((a) => a.printings);

// `dryRun` says what saving would do, and does nothing.
export const save = (body, { dryRun = false } = {}) => ask(`/api/v1/scan/sessions${dryRun ? '?dry_run=1' : ''}`, {
  method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
});
