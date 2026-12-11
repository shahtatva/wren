// D03 (code review 2026-12-09): Next 16 keeps a left route mounted but hidden under <Activity>. After a
// sign-out on a shared device, showing "What Wren knows" again must not paint the last user's page while
// the new user's load is on its way. The real page, rendered with Next's compiled React, in a fake DOM.
import assert from "node:assert/strict";
import { test } from "node:test";

import { load } from "./knows-hide/loader.mjs";

const { install, visibleText } = load("./fakedom.cjs"); // paths are relative to the loader
const document = install();
globalThis.IS_REACT_ACT_ENVIRONMENT = true;

const React = load("react");
const { createRoot } = load("react-dom/client");
const { jsx, jsxs } = load("react/jsx-runtime");
const { WhatWrenKnows } = load("@/app/knows/what-wren-knows");
const { COPY } = load("@/lib/knows-view");
const api = load("@/lib/knows-api");

// What the first frame after the page is shown again holds: a layout effect runs after the DOM is
// unhidden and before paint.
const frames = [];
function FirstFrame() {
  React.useLayoutEffect(() => {
    frames.push(visibleText(document.body));
  }, []);
  return null;
}

// The layout router as Next 16 runs it with cacheComponents: each visited route stays mounted, and only
// the current one is visible. Next navigates in a transition.
const visited = new Set(["/talk"]);
function Router({ route }) {
  const shown = (path) => (route === path ? "visible" : "hidden");
  const routes = [jsx(React.Activity, { mode: shown("/talk"), children: jsx("main", { children: "TALK PAGE" }) }, "/talk")];
  if (visited.has("/knows")) {
    const knows = jsxs(React.Fragment, { children: [jsx(WhatWrenKnows, {}), jsx(FirstFrame, {})] });
    routes.push(jsx(React.Activity, { mode: shown("/knows"), children: knows }, "/knows"));
  }
  return jsx(React.Fragment, { children: routes });
}

const settle = (fn) => React.act(async () => { await fn(); });

test("hiding the page drops what it showed", async () => {
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  const navigate = (route) => React.startTransition(() => {
    visited.add(route);
    root.render(jsx(Router, { route }));
  });

  // A opens What Wren knows, and A's page loads.
  api.state.who = "A";
  await settle(() => root.render(jsx(Router, { route: "/talk" })));
  await settle(() => navigate("/knows"));
  assert.match(visibleText(document.body), /A-STORY/);

  // A goes back to talk and signs out there. B signs in on the same tab, and B's load is slow.
  await settle(() => navigate("/talk"));
  api.state.who = "B";
  frames.length = 0;

  await settle(() => navigate("/knows"));
  assert.equal(api.state.pendingB.length, 1, "B's load is on its way");
  assert.equal(frames.length, 1);
  for (const shown of [frames[0], visibleText(document.body)]) {
    assert.ok(shown.includes(COPY.loading), shown);
    for (const a of [/A-STORY/, /A-FEELING/, /A-COMPANY/, /A-NOTES/, /Alice Ashford/, /A-SECRET/]) assert.doesNotMatch(shown, a);
  }

  // B's load returns: B's page.
  await settle(() => api.state.pendingB.shift()());
  assert.match(visibleText(document.body), /B-STORY/);
  await settle(() => root.unmount());
});
