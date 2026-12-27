// Runs dist/browser-extension/background.js in a node vm with a fake
// `chrome` and `fetch`, drives one scenario, prints what was sent as JSON.
// usage: node browser_extension_harness.mjs <background.js> <scenario>
import assert from "node:assert/strict";
import fs from "node:fs";
import vm from "node:vm";

const [src, scenario] = process.argv.slice(2);
const listeners = {};
const anchors = [];
const windows = [];
const session = {};
let downloads = 0, sessionReads = 0, sessionRemovals = 0;
const notifications = [];
let resolveTerminal, resolveRemoval;
const terminal = new Promise((resolve) => { resolveTerminal = resolve; });
const removed = new Promise((resolve) => { resolveRemoval = resolve; });
const nextTurn = () => new Promise((resolve) => setImmediate(resolve));
async function withDeadline(promise, description) {
  let timer;
  try {
    return await Promise.race([promise, new Promise((_, reject) => {
      timer = setTimeout(() => reject(new Error(`Timed out waiting for ${description}`)), 5000);
    })]);
  } finally {
    clearTimeout(timer);
  }
}
async function waitForAnchor() {
  const result = await withDeadline(terminal, "terminal anchor notification");
  assert.equal(result.title, "Anchored to Bitcoin", result.message);
}
const on = (name) => ({ addListener: (fn) => { listeners[name] = fn; }, removeListener() {} });
const chrome = {
  runtime: { id: "ext-self", onInstalled: on("installed"), onMessage: on("message") },
  contextMenus: { create() {}, onClicked: on("clicked") },
  notifications: {
    create(opts) {
      notifications.push(opts.title);
      if (opts.title === "Anchored to Bitcoin" || opts.title === "Orphograph error") {
        resolveTerminal(opts);
      }
    },
    onClicked: on("notifClicked"),
  },
  storage: {
    local: { get: async () => ({}) },
    session: {
      get: async (k) => { sessionReads++; return k in session ? { [k]: session[k] } : {}; },
      set: async (o) => Object.assign(session, o),
      remove: async (k) => { sessionRemovals++; delete session[k]; resolveRemoval(); },
    },
  },
  windows: { create: async (o) => { windows.push(o.url); } },
  tabs: { create() {} },
};
async function fakeFetch(url, opts = {}) {
  if (String(url).endsWith("/api/anchor")) {
    anchors.push(JSON.parse(opts.body).client_label);
    return { ok: true, status: 200, text: async () => JSON.stringify({ receipt_id: "R1", calendars_ok: 2 }) };
  }
  downloads++;
  return { ok: true, status: 200, arrayBuffer: async () => new TextEncoder().encode("bytes").buffer };
}
const ctx = vm.createContext({ chrome, fetch: fakeFetch, crypto: globalThis.crypto, URL, TextEncoder, console });
vm.runInContext(fs.readFileSync(src, "utf8"), ctx);
const target = "https://cdn.example/a/holiday%20photo.jpg?token=SECRET#frag";
const askIdOf = () => (windows[0] || "").split("#")[1];

if (scenario === "plain") {
  await listeners.clicked({ menuItemId: "orphograph-anchor", srcUrl: target });
  await waitForAnchor();
} else {
  await listeners.clicked({ menuItemId: "orphograph-anchor-label", srcUrl: target });
  if (scenario === "asked-only") {
    assert.equal(windows.length, 1);
  } else {
    const answer = scenario.replace("answer-", "");
    const foreign = scenario === "answer-label-foreign";
    const sender = { id: foreign ? "other-ext" : "ext-self" };
    listeners.message({ type: "orpho-ask-answer", askId: askIdOf(), answer: answer.replace("-foreign", "") }, sender);
    if (foreign) {
      await nextTurn();
      assert.equal(Object.keys(session).length, 1, "foreign reply must not consume pending question");
      assert.equal(sessionReads, 0, "foreign reply must not read session");
      assert.equal(sessionRemovals, 0, "foreign reply must not remove session");
    } else if (answer === "cancel") {
      await withDeadline(removed, "cancelled question removal");
      await nextTurn();
      assert.equal(sessionRemovals, 1, "cancel must remove one question");
      assert.equal(Object.keys(session).length, 0, "cancel must consume pending question");
    } else {
      await waitForAnchor();
    }
  }
}
if (["asked-only", "answer-cancel", "answer-label-foreign"].includes(scenario)) {
  assert.equal(downloads, 0, "unaccepted question must not start a download");
  assert.deepEqual(anchors, [], "unaccepted question must not anchor");
  assert.deepEqual(notifications, [], "unaccepted question must not start hashing or report delivery");
}
console.log(JSON.stringify({ anchors, windows, pending: Object.values(session) }));
