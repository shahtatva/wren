// The /knows API as the page sees it. `who` is whose sign-in the next request carries;
// A answers at once, B answers only when the test resolves it (a slow GET /knows to Render).
"use strict";
// `script`, when it has answers, is what the next loads return, one each, whoever asks.
const state = { who: "A", calls: [], pendingB: [], writes: [], script: [] };
const data = {
  A: {
    timezone: "UTC",
    profile: { display_name: "Alice Ashford", summary: "A-SECRET background: laid off from Acme in May", target_roles: ["A-ROLE staff engineer"] },
    pipeline: [{ id: "a-int-1", company: "A-COMPANY Globex", role: "Staff Eng", stage: "onsite", next_date: "2026-12-14", next_time: "14:00", notes: "A-NOTES salary 210k", source: { mode: "checkin", at: "2026-12-01T10:00:00Z" }, moved_from: [] }],
    memories: [
      { id: "a-mem-1", kind: "story", text: "A-STORY: I rebuilt the billing system after the outage", source: { mode: "mock", at: "2026-12-02T10:00:00Z" } },
      { id: "a-mem-2", kind: "vibe", text: "A-FEELING: anxious about money since the layoff", source: { mode: "checkin", at: "2026-12-03T10:00:00Z" } },
    ],
  },
  B: {
    timezone: "UTC",
    profile: { display_name: "Bob Brown", summary: "B background", target_roles: ["B role"] },
    pipeline: [],
    memories: [{ id: "b-mem-1", kind: "story", text: "B-STORY: shipped the app", source: { mode: "checkin", at: "2026-12-04T10:00:00Z" } }],
  },
};
const knowsApi = {
  load() {
    state.calls.push(state.who);
    if (state.script.length) return Promise.resolve({ ok: true, value: state.script.shift() });
    if (state.who === "A") return Promise.resolve({ ok: true, value: data.A });
    return new Promise((resolve) => state.pendingB.push(() => resolve({ ok: true, value: data.B })));
  },
  editMemory(id, text) { state.writes.push(["editMemory", state.who, id]); return Promise.resolve(state.who === "A" ? { ok: true, value: { ...data.A.memories[0], text } } : { ok: false, reason: "gone" }); },
  deleteMemory(id) { state.writes.push(["deleteMemory", state.who, id]); return Promise.resolve({ ok: false, reason: "gone" }); },
  editInterview(id) { state.writes.push(["editInterview", state.who, id]); return Promise.resolve({ ok: false, reason: "gone" }); },
  deleteInterview(id) { state.writes.push(["deleteInterview", state.who, id]); return Promise.resolve({ ok: false, reason: "gone" }); },
  editProfile() { state.writes.push(["editProfile", state.who]); return Promise.resolve({ ok: false, reason: "gone" }); },
};
module.exports = { knowsApi, state, data, __esModule: true };
