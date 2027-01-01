// The Practice page, rendered with Next's compiled React in a fake DOM, against a fake /jobs API that keeps a list for
// each of two people. What's tapped and typed goes straight to the handlers React put on each element.
import assert from "node:assert/strict";
import { test } from "node:test";

import { load } from "./knows-hide/loader.mjs";

const { install, visibleText, visibleAll } = load("./fakedom.cjs"); // paths are relative to the loader
const document = install();
globalThis.IS_REACT_ACT_ENVIRONMENT = true;

const React = load("react");
const { createRoot } = load("react-dom/client");
const { jsx } = load("react/jsx-runtime");
const { PracticePage } = load("@/app/practice/practice");
const { COPY, DESCRIPTION_MAX } = load("@/lib/practice-view");
const api = load("@/lib/jobs-api");

const settle = (fn) => React.act(async () => { await fn(); });
const props = (element) => element[Object.keys(element).find((key) => key.startsWith("__reactProps$"))];
const text = () => visibleText(document.body);

const all = (tag) => visibleAll(document.body, tag);
const named = (tag, name) => {
  const found = all(tag).filter((element) => [element.getAttribute("aria-label"), visibleText(element).trim()].some((said) => said?.startsWith(name)));
  assert.equal(found.length, 1, `one ${tag} named "${name}", in: ${text()}`);
  return found[0];
};
const field = (label) => {
  const id = named("label", label).getAttribute("for");
  return document.getElementById(id);
};
const tap = (element) => settle(() => props(element).onClick({ preventDefault() {} }));
const type = (label, value) => settle(() => props(field(label)).onChange({ target: { value } }));
const submit = (times = 1) => settle(() => {
  const { onSubmit } = props(all("form")[0]);
  for (let i = 0; i < times; i++) onSubmit({ preventDefault() {} });
});

async function render(t, element) {
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  t.after(async () => {
    await settle(() => root.unmount());
    document.body.removeChild(container);
  });
  await settle(() => root.render(element));
  return root;
}

async function open(t, changes) {
  api.reset(changes);
  await render(t, jsx(PracticePage, {}));
}

/** The layout router as Next 16 runs it: a page that was left stays mounted, hidden. See knows-hide.test.mjs. */
async function openInRouter(t) {
  api.reset();
  const pages = (route) => [
    jsx(React.Activity, { mode: route === "/practice" ? "visible" : "hidden", children: jsx(PracticePage, {}) }, "/practice"),
    jsx(React.Activity, { mode: route === "/talk" ? "visible" : "hidden", children: jsx("main", { children: "TALK PAGE" }) }, "/talk"),
  ];
  const at = (route) => jsx(React.Fragment, { children: pages(route) });
  const root = await render(t, at("/practice"));
  return (route) => settle(() => React.startTransition(() => root.render(at(route))));
}

test("each job can be practiced, named by its company, and so can none", async (t) => {
  await open(t, { jobs: { A: [
    { id: "job 1", company: "Sprout Social", role: "BDR", interview_type: "recruiter_screen", description: "x", questions: 5, planned: true, next_date: "2027-01-08", next_time: null },
    { id: "job-2", company: "Brightdesk", role: "SDR", interview_type: "final_round", description: "x", questions: 5, planned: false, next_date: null, next_time: null },
  ], B: [] } });
  const links = all("a").filter((a) => a.getAttribute("href").startsWith("/talk")).map((a) => [a.getAttribute("href"), a.getAttribute("aria-label") ?? visibleText(a)]);
  assert.deepEqual(links, [
    ["/talk?job=job%201", "Practice this: Sprout Social, BDR"],
    ["/talk?job=job-2", "Practice this: Brightdesk, SDR"],
    ["/talk?job=general", "General interview"],
  ]);
  for (const words of ["Fri, Jan 8 · 5 questions ready", "5 standard questions ready", "No job description yet"]) assert.ok(text().includes(words), text());
});

test("no jobs and no interviews says so, and a general interview is still there", async (t) => {
  await open(t, { interviews: { A: [], B: [] }, jobs: { A: [], B: [] } });
  assert.ok(text().includes(COPY.empty), text());
  assert.equal(named("a", "General interview").getAttribute("href"), "/talk?job=general");
});

test("Add it opens the form with that interview's company, role and type, and saving it takes its row", async (t) => {
  await open(t);
  await tap(named("button", "Add it"));
  assert.deepEqual(["Company", "Role", "Interview type", "Job description"].map((label) => props(field(label)).value), ["Velloway", "Analyst", "hiring_manager", ""]);
  assert.equal(props(named("button", "Save")).disabled, true, "there's no description yet");
  await type("Job description", "  Answer questions about revenue.  ");
  await submit();
  assert.deepEqual(api.state.writes, [["add", "A", { company: "Velloway", role: "Analyst", interview_type: "hiring_manager", description: "Answer questions about revenue." }]]);
  assert.equal(all("form").length, 0);
  assert.ok(text().includes("Velloway · Analyst · Hiring manager 5 questions ready"), text());
  assert.ok(!text().includes("No job description yet"));
  assert.ok(text().includes(COPY.planned));
  assert.equal(document.activeElement.localName, "h1", "the row that was open is gone, so the page's heading takes focus");
});

test("an interview with no role asks for it before it can be saved", async (t) => {
  await open(t, { interviews: { A: [{ id: "i", company: "Velloway", role: null, interview_type: "recruiter_screen", next_date: null, next_time: null }], B: [] } });
  await tap(named("button", "Add it"));
  await type("Job description", "The post.");
  assert.equal(props(named("button", "Save")).disabled, true);
  await submit();
  assert.deepEqual(api.state.writes, []);
  await type("Role", "Analyst");
  assert.equal(props(named("button", "Save")).disabled, false);
});

test("two quick taps on Save send one request, and the form says it's planning until the row shows", async (t) => {
  await open(t, { hold: true });
  await tap(named("button", "Add a job"));
  await type("Company", "Brightdesk");
  await type("Role", "SDR");
  await type("Job description", "Book ten meetings a month.");
  await submit(2);
  assert.equal(api.state.writes.length, 1);
  assert.ok(text().includes(COPY.planning), text());
  assert.ok(!text().includes("Brightdesk · SDR"));
  await settle(() => api.state.release());
  assert.ok(!text().includes(COPY.planning));
  assert.ok(text().includes("Brightdesk · SDR · Recruiter screen 5 questions ready"), text());
  assert.ok(text().includes(COPY.planned));
});

test("a job that couldn't be planned says so, and editing it can plan it", async (t) => {
  await open(t, { plans: false });
  await tap(named("button", "Edit Sprout Social"));
  assert.equal(props(field("Job description")).value, "A-POST: make fifty calls a day.");
  await submit();
  assert.ok(text().includes(COPY.notPlanned) && text().includes("5 standard questions ready"), text());
  api.state.plans = true;
  await tap(named("button", "Edit Sprout Social"));
  await submit();
  assert.ok(text().includes(COPY.planned) && !text().includes("standard"), text());
});

test("a post that's too long stays whole in the box, says so, and can't be saved", async (t) => {
  await open(t);
  await tap(named("button", "Add it"));
  const post = "x".repeat(DESCRIPTION_MAX + 1);
  await type("Job description", post);
  assert.equal(props(field("Job description")).value, post);
  assert.equal(props(field("Job description")).maxLength, undefined, "a limit on the box would cut a paste");
  assert.ok(text().includes(COPY.tooLong), text());
  assert.equal(props(named("button", "Save")).disabled, true);
  await submit();
  assert.deepEqual(api.state.writes, []);
  await type("Job description", `${post.slice(1)}\n`);
  assert.ok(!text().includes(COPY.tooLong), "spaces around it don't count, as on the server");
  assert.equal(props(named("button", "Save")).disabled, false);
});

test("a save that fails keeps what was typed, and says to try again", async (t) => {
  await open(t);
  await tap(named("button", "Add it"));
  await type("Job description", "The post.");
  api.state.down = true;
  await submit();
  assert.ok(text().includes(COPY.notSaved), text());
  assert.equal(props(field("Job description")).value, "The post.");
  // It may have been saved all the same, so the next try is told which jobs were there before, and looks for it first.
  api.state.down = false;
  await submit();
  assert.deepEqual(api.state.adds, [{ had: ["job-1"], again: false }, { had: ["job-1"], again: true }]);
  assert.ok(text().includes(COPY.planned) && !text().includes(COPY.notSaved), text());
});

test("deleting a job asks first, and then its interview is back to having none", async (t) => {
  await open(t, { interviews: { A: [{ id: "i", company: "Sprout Social", role: "BDR", interview_type: "recruiter_screen", next_date: "2027-01-08", next_time: null }], B: [] } });
  assert.ok(!text().includes("No job description yet"));
  await tap(named("button", "Edit Sprout Social"));
  await tap(named("button", "Delete job"));
  assert.ok(text().includes(COPY.askDelete), text());
  assert.deepEqual(api.state.writes, []);
  await tap(named("button", "Delete job"));
  assert.deepEqual(api.state.writes, [["remove", "A", "job-1"]]);
  assert.ok(text().includes(COPY.deleted), text());
  assert.ok(text().includes("Fri, Jan 8 · No job description yet"), text());
});

test("the list stays when reading it again after a change fails", async (t) => {
  await open(t);
  const { edit } = api.jobsApi;
  t.after(() => { api.jobsApi.edit = edit; });
  api.jobsApi.edit = async (...args) => {
    const outcome = await edit(...args);
    api.state.down = true;
    return outcome;
  };
  await tap(named("button", "Edit Sprout Social"));
  await type("Role", "AE");
  await submit();
  assert.ok(text().includes("Sprout Social · AE · Recruiter screen") && text().includes(COPY.planned), text());
  assert.ok(!text().includes(COPY.loadFailed));
});

test("a list that can't be read says so, and Try again reads it", async (t) => {
  await open(t, { down: true });
  assert.ok(text().includes(COPY.loadFailed), text());
  api.state.down = false;
  await tap(named("button", "Try again"));
  assert.ok(text().includes("Sprout Social · BDR · Recruiter screen"), text());
});

test("Cancel brings the keyboard back to the button that opened the form", async (t) => {
  await open(t);
  for (const name of ["Add a job", "Add it", "Edit Sprout Social"]) {
    await tap(named("button", name));
    assert.equal(document.activeElement, field("Company"), name);
    await tap(named("button", "Cancel"));
    assert.equal(document.activeElement, named("button", name), name);
  }
});

test("leaving with the form open, then coming back as someone else, shows neither the typed text nor the old list", async (t) => {
  const go = await openInRouter(t);
  await tap(named("button", "Add a job"));
  await type("Company", "A-TYPED");
  await go("/talk");
  api.state.who = "B";
  await go("/practice");
  assert.ok(text().includes("B-COMPANY"), text());
  assert.equal(all("form").length, 0);
  for (const a of [/A-TYPED/, /Sprout Social/, /Velloway/]) assert.doesNotMatch(text(), a);
});

test("a save that answers after the page was left changes nothing for the next person", async (t) => {
  const go = await openInRouter(t);
  api.state.hold = true;
  await tap(named("button", "Add it"));
  await type("Job description", "The post.");
  await submit();
  const answer = api.state.release;
  await go("/talk");
  Object.assign(api.state, { who: "B", hold: false });
  await go("/practice");
  await settle(() => answer());
  assert.doesNotMatch(text(), /Velloway/);
  assert.ok(!text().includes(COPY.planned), text());
  await tap(named("button", "Add it"));
  await type("Job description", "B's post.");
  await submit();
  assert.ok(text().includes("B-COMPANY · Analyst · Hiring manager 5 questions ready"), text());
});

test("the home page leads with an interview, and What Wren knows says where job descriptions are", async (t) => {
  const { default: Home } = load("@/app/page");
  const { WhatWrenKnows } = load("@/app/knows/what-wren-knows");
  await render(t, jsx(Home, {}));
  assert.deepEqual(all("a").map((a) => [visibleText(a), a.getAttribute("href")]), [["Practice an interview", "/practice"], ["Talk to Wren", "/talk"]]);
  await render(t, jsx(WhatWrenKnows, {}));
  assert.ok(text().replace(/\s+/g, " ").includes("Job descriptions are on the Practice page"), text());
  assert.equal(named("a", "Practice page").getAttribute("href"), "/practice");
});
