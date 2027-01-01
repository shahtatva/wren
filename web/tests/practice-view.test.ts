import assert from "node:assert/strict";
import { test } from "node:test";

import type { Interview, Job } from "../lib/jobs-api.ts";
import { DESCRIPTION_MAX, TYPES, practiceRows, rowLine, rowTitle } from "../lib/practice-view.ts";

const job = (company: string, next_date: string | null, next_time: string | null = null): Job => ({
  id: company, company, role: "BDR", interview_type: "recruiter_screen", description: "The post.", questions: 5, planned: true, next_date, next_time,
});
const interview = (company: string, next_date: string | null, role: string | null = "Analyst"): Interview => ({
  id: company, company, role, interview_type: "hiring_manager", next_date, next_time: null,
});
const companies = (practice: { jobs: Job[]; interviews: Interview[] }) => practiceRows(practice).map((row) => row.company);

test("jobs and interviews share one list: soonest first, then undated jobs, then undated interviews", () => {
  const practice = { jobs: [job("Undated Co", null), job("Sprout Social", "2027-01-08")], interviews: [interview("Velloway", null), interview("Acme", "2027-01-05")] };
  assert.deepEqual(companies(practice), ["Acme", "Sprout Social", "Undated Co", "Velloway"]);
});

test("on one day the earlier time comes first and no time comes last, and undated jobs stay newest first", () => {
  const practice = {
    jobs: [job("Newest", null), job("Older", null), job("All day", "2027-01-08"), job("Two", "2027-01-08", "14:00"), job("Nine", "2027-01-08", "09:00")],
    interviews: [],
  };
  assert.deepEqual(companies(practice), ["Nine", "Two", "All day", "Newest", "Older"]);
});

test("a row says what it's for and what's ready", () => {
  assert.equal(rowTitle(job("Sprout Social", "2027-01-08")), "Sprout Social · BDR · Recruiter screen");
  assert.equal(rowLine(job("Sprout Social", "2027-01-08")), "Fri, Jan 8 · 5 questions ready");
  assert.equal(rowLine({ ...job("Sprout Social", null), planned: false }), "5 standard questions ready");
  assert.equal(rowLine(interview("Velloway", null)), "No job description yet");
});

test("an interview's date shows with its time, and a role nobody has said is left out", () => {
  assert.equal(rowLine(job("Sprout Social", "2027-01-08", "14:00")), "Fri, Jan 8 at 2:00 PM · 5 questions ready");
  assert.equal(rowLine(interview("Velloway", "2027-01-05")), "Tue, Jan 5 · No job description yet");
  assert.equal(rowTitle(interview("Velloway", null, null)), "Velloway · Hiring manager");
});

test("the types and the length limit are the voice server's", () => {
  assert.deepEqual(TYPES.map((type) => type.id), ["recruiter_screen", "hiring_manager", "final_round"]);
  assert.equal(DESCRIPTION_MAX, 20_000);
});
