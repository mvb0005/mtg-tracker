// static/telemetry.js in a stand-in page: what it sends, exactly, and that it never throws into the page.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import vm from "node:vm";

const source = readFileSync(new URL("./telemetry.js", import.meta.url), "utf8");
const ORIGIN = "https://mtg.example";

function page({ sendBeacon, nav = { loadEventEnd: 812.6, responseStart: 95.2 }, route = "/play/lobby/{code}" } = {}) {
  const sent = [];
  const listeners = {};
  const context = {
    URL,
    document: { currentScript: { dataset: { route } } },
    location: { origin: ORIGIN, pathname: "/play/lobby/SECRET", href: `${ORIGIN}/play/lobby/SECRET?ticket=abc` },
    navigator: { sendBeacon: sendBeacon ?? ((url, body) => sent.push([url, body])) },
    performance: { getEntriesByType: () => (nav ? [nav] : []) },
    addEventListener: (type, fn) => { listeners[type] = fn; },
    setTimeout: (fn) => fn(),
  };
  vm.runInNewContext(source, context);
  return { sent, fire: (type, event = {}) => listeners[type](event), listeners };
}
const error = (name, file, message = "Sol Ring for matt@example.com") => ({
  message, filename: file, lineno: 12, colno: 5, error: Object.assign(new Error(message), { name }),
});

test("a loaded page sends its route template and two numbers, nothing else", () => {
  const p = page();
  assert.equal(p.sent.length, 0);
  p.fire("load");
  assert.deepEqual(p.sent, [["/telemetry",
    '{"ev":"fe.page","route":"/play/lobby/{code}","load_ms":813,"first_byte_ms":95}']]);
});

test("an error sends its class and place, never its message or a URL", () => {
  const p = page();
  p.fire("error", error("TypeError", `${ORIGIN}/static/bulk.js?v=123abc`));
  p.fire("error", error("RangeError", `${ORIGIN}/play/lobby/SECRET?ticket=abc`));
  p.fire("error", error("Sol Ring!", "chrome-extension://abc/content.js"));
  assert.deepEqual(p.sent.map(([, body]) => body), [
    '{"ev":"fe.err","page":"/play/lobby/{code}","name":"TypeError","at":"bulk.js:12:5"}',
    '{"ev":"fe.err","page":"/play/lobby/{code}","name":"RangeError","at":"inline:12:5"}',
    '{"ev":"fe.err","page":"/play/lobby/{code}","name":"Unknown","at":"other:12:5"}',
  ]);
});

test("a rejection is placed by its stack", () => {
  const p = page();
  const reason = new TypeError("Failed to fetch");
  reason.stack = `TypeError: Failed to fetch\n    at poll (${ORIGIN}/discord/static/lobby.js?v=9f:88:3)`;
  p.fire("unhandledrejection", { reason });
  p.fire("unhandledrejection", { reason: "just text about a card" });
  p.fire("unhandledrejection", { reason: undefined });
  assert.deepEqual(p.sent.map(([, body]) => JSON.parse(body)), [
    { ev: "fe.err", page: "/play/lobby/{code}", name: "TypeError", at: "lobby.js:88:3" },
    { ev: "fe.err", page: "/play/lobby/{code}", name: "Unknown", at: "other:0:0" },
  ]);
});

test("the same error is sent once, and at most three a page", () => {
  const p = page();
  for (let i = 0; i < 5; i++) p.fire("error", error("TypeError", `${ORIGIN}/static/ask.js`));
  assert.equal(p.sent.length, 1);
  for (const name of ["AError", "BError", "CError"]) p.fire("error", error(name, `${ORIGIN}/static/ask.js`));
  assert.equal(p.sent.length, 3);
});

test("nothing it does can break the page", () => {
  const p = page({ sendBeacon: () => { throw new Error("blocked"); } });
  p.fire("load");
  p.fire("error", error("TypeError", `${ORIGIN}/static/ask.js`));
  p.fire("error", {});
  p.fire("unhandledrejection", {});
  page({ nav: null }).fire("load");
  vm.runInNewContext(source, {}); // no document, no anything
});
