// "What Wren knows" right after a talk: while the session is still being saved, the page says so and reads again
// every 10 seconds, for up to three minutes. The real page, rendered with Next's compiled React, in a fake DOM, with
// the clock under the test's control.
import assert from "node:assert/strict";
import { test } from "node:test";

import { load } from "./knows-hide/loader.mjs";

const { install, visibleText } = load("./fakedom.cjs"); // paths are relative to the loader
const document = install();
globalThis.IS_REACT_ACT_ENVIRONMENT = true;

const React = load("react");
const { createRoot } = load("react-dom/client");
const { jsx } = load("react/jsx-runtime");
const { WhatWrenKnows } = load("@/app/knows/what-wren-knows");
const { COPY, SAVING_POLL_LIMIT_MS, SAVING_POLL_MS } = load("@/lib/knows-view");
const api = load("@/lib/knows-api");

const SOURCE = { mode: "checkin", at: "2026-12-10T03:00:00Z" };
const SAVING = { timezone: "UTC", profile: null, pipeline: [], memories: [], saving: true };
const SAVED = {
  ...SAVING, saving: false,
  memories: [{ id: "m1", kind: "story", text: "The user built a chatbot for a revenue cycle company.", source: SOURCE }],
};

const settle = (fn) => React.act(async () => { await fn(); });

async function open(t, script) {
  t.mock.timers.enable({ apis: ["setTimeout", "Date"], now: Date.UTC(2026, 11, 10, 3, 5) });
  api.state.calls.length = 0;
  api.state.script = [...script];
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  await settle(() => root.render(jsx(WhatWrenKnows, {})));
  t.after(() => root.unmount());
  return () => visibleText(container);
}

const wait = (t, ms) => settle(() => t.mock.timers.tick(ms));

test("the saving line shows while the last talk is saved, then gives way to what was saved", async (t) => {
  const shown = await open(t, [SAVING, SAVING, SAVED]);
  assert.ok(shown().includes(COPY.saving), shown());
  await wait(t, SAVING_POLL_MS);
  assert.equal(api.state.calls.length, 2);
  assert.ok(shown().includes(COPY.saving));
  await wait(t, SAVING_POLL_MS);
  assert.equal(api.state.calls.length, 3);
  assert.ok(!shown().includes(COPY.saving) && shown().includes("revenue cycle"), shown());
  await wait(t, 10 * SAVING_POLL_MS);
  assert.equal(api.state.calls.length, 3, "done: no more reads");
});

test("after three minutes it stops reading and says to check back", async (t) => {
  const shown = await open(t, Array(40).fill(SAVING));
  for (let waited = 0; waited < SAVING_POLL_LIMIT_MS + 5 * SAVING_POLL_MS; waited += SAVING_POLL_MS) await wait(t, SAVING_POLL_MS);
  const reads = api.state.calls.length;
  assert.equal(reads, SAVING_POLL_LIMIT_MS / SAVING_POLL_MS);
  assert.ok(shown().includes(COPY.stillSaving) && !shown().includes(COPY.saving), shown());
  await wait(t, 10 * SAVING_POLL_MS);
  assert.equal(api.state.calls.length, reads);
});

test("nothing being saved shows no line and reads once", async (t) => {
  const shown = await open(t, [SAVED]);
  await wait(t, 3 * SAVING_POLL_MS);
  assert.equal(api.state.calls.length, 1);
  assert.ok(!shown().includes(COPY.saving) && !shown().includes(COPY.stillSaving));
});
