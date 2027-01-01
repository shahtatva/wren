// The /jobs API as the Practice page sees it, with each person's list changing as the voice server's would: an interview
// is left out while its company has a job. `who` is whose sign-in the next request carries.
"use strict";
const INTERVIEW = { id: "int-1", company: "Velloway", role: "Analyst", interview_type: "hiring_manager", next_date: null, next_time: null };
const JOB = {
  id: "job-1", company: "Sprout Social", role: "BDR", interview_type: "recruiter_screen", description: "A-POST: make fifty calls a day.",
  questions: 5, planned: true, next_date: "2027-01-08", next_time: null,
};

const state = {};
function reset(changes = {}) {
  Object.assign(state, {
    who: "A",
    jobs: { A: [JOB], B: [] },
    interviews: { A: [INTERVIEW], B: [{ ...INTERVIEW, id: "int-b", company: "B-COMPANY" }] },
    loads: 0,
    writes: [],
    adds: [], // what each add was told: the ids already on the list, and whether it's a second try
    plans: true, // whether planning works
    down: false, // nothing answers
    hold: false, // an add waits for release()
    release: null,
  }, changes);
}
reset();

const FAILED = { ok: false, reason: "failed" };
const list = (who) => ({
  jobs: [...state.jobs[who]],
  interviews: state.interviews[who].filter((entry) => !state.jobs[who].some((job) => job.company === entry.company)),
});

const jobsApi = {
  async load() {
    state.loads++;
    return state.down ? FAILED : { ok: true, value: list(state.who) };
  },
  async add(fields, had, again) {
    const { who } = state;
    state.writes.push(["add", who, fields]);
    state.adds.push({ had, again });
    if (state.hold) await new Promise((resolve) => (state.release = resolve));
    if (state.down) return FAILED;
    const job = { id: `job-${state.writes.length + 1}`, ...fields, questions: 5, planned: state.plans, next_date: null, next_time: null };
    state.jobs[who] = [job, ...state.jobs[who]];
    return { ok: true, value: job };
  },
  async edit(id, fields) {
    const { who } = state;
    state.writes.push(["edit", who, id, fields]);
    if (state.down) return FAILED;
    const old = state.jobs[who].find((job) => job.id === id);
    if (!old) return { ok: false, reason: "gone" };
    const job = { ...old, ...fields, planned: state.plans };
    state.jobs[who] = state.jobs[who].map((row) => (row.id === id ? job : row));
    return { ok: true, value: job };
  },
  async remove(id) {
    const { who } = state;
    state.writes.push(["remove", who, id]);
    if (state.down) return FAILED;
    const there = state.jobs[who].some((job) => job.id === id);
    state.jobs[who] = state.jobs[who].filter((job) => job.id !== id);
    return there ? { ok: true, value: null } : { ok: false, reason: "gone" };
  },
};
module.exports = { jobsApi, state, reset, __esModule: true };
