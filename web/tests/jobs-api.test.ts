import assert from "node:assert/strict";
import { test } from "node:test";

import { JobsApi, type Job } from "../lib/jobs-api.ts";

const BASE = "http://voice.test";
const FIELDS = { company: "Sprout Social", role: "BDR", interview_type: "recruiter_screen", description: "The post." } as const;
const JOB: Job = { id: "a/b", ...FIELDS, questions: 5, planned: true, next_date: null, next_time: null };
type Call = { method: string; url: string; body: unknown; authorization: string | null };

// The voice server's /jobs routes: every request gets this answer.
function jobs(status: number, body?: unknown) {
  const calls: Call[] = [];
  const fetch = async (url: string | URL | Request, init: RequestInit = {}) => {
    calls.push({
      method: init.method ?? "GET", url: String(url), body: init.body ? JSON.parse(String(init.body)) : undefined,
      authorization: new Headers(init.headers).get("authorization"),
    });
    return new Response(body === undefined ? null : JSON.stringify(body), { status });
  };
  return { calls, api: new JobsApi({ base: BASE, fetch: fetch as typeof globalThis.fetch, token: async () => "tok" }) };
}

test("load reads the jobs and the interviews, with the sign-in token", async () => {
  const practice = { jobs: [JOB], interviews: [] };
  const { api, calls } = jobs(200, practice);
  assert.deepEqual(await api.load(), { ok: true, value: practice });
  assert.deepEqual(calls, [{ method: "GET", url: `${BASE}/jobs`, body: undefined, authorization: "Bearer tok" }]);
});

test("add and edit send the whole form and return the saved job", async () => {
  const { api, calls } = jobs(200, JOB);
  assert.deepEqual(await api.add(FIELDS), { ok: true, value: JOB });
  assert.deepEqual(await api.edit(JOB.id, FIELDS), { ok: true, value: JOB });
  assert.deepEqual(calls.map(({ method, url, body }) => ({ method, url, body })), [
    { method: "POST", url: `${BASE}/jobs`, body: FIELDS },
    { method: "PATCH", url: `${BASE}/jobs/a%2Fb`, body: FIELDS },
  ]);
});

// A phone that locks while the server plans drops the request. The server saves the job all the same.
function dropped(list: () => Job[] | null) {
  const calls: string[] = [];
  const fetch = async (_url: string | URL | Request, init: RequestInit = {}) => {
    calls.push(init.method ?? "GET");
    const jobs = list();
    if (init.method === "POST" || jobs === null) throw new TypeError("Failed to fetch");
    return new Response(JSON.stringify({ jobs, interviews: [] }), { status: 200 });
  };
  return { calls, api: new JobsApi({ base: BASE, fetch: fetch as typeof globalThis.fetch, token: async () => "tok" }) };
}

test("an add whose answer was lost finds the job on the list", async () => {
  const older = { ...JOB, id: "older" }; // the same form, saved last week: it isn't this one
  const { api, calls } = dropped(() => [JOB, older]);
  assert.deepEqual(await api.add(FIELDS, ["older"]), { ok: true, value: JOB });
  assert.deepEqual(calls, ["POST", "GET"]);
});

test("an add that never arrived is a failure, and so is one nobody can check", async () => {
  const other = { ...JOB, role: "SDR" };
  assert.deepEqual(await dropped(() => [other]).api.add(FIELDS), { ok: false, reason: "failed" });
  assert.deepEqual(await dropped(() => null).api.add(FIELDS), { ok: false, reason: "failed" });
});

test("trying a failed add again looks for the job first, so it's never saved twice", async () => {
  let list: Job[] | null = null; // no connection at all
  const { api, calls } = dropped(() => list);
  await api.add(FIELDS);
  list = [JOB];
  calls.length = 0;
  assert.deepEqual(await api.add(FIELDS, [], true), { ok: true, value: JOB });
  assert.deepEqual(calls, ["GET"]);
});

test("remove deletes one job, and a job that's already gone says so", async () => {
  const there = jobs(204);
  assert.deepEqual(await there.api.remove("j1"), { ok: true, value: null });
  assert.deepEqual([there.calls[0].method, there.calls[0].url], ["DELETE", `${BASE}/jobs/j1`]);
  assert.deepEqual(await jobs(404, { code: "not_found", message: "Gone." }).api.remove("j1"), { ok: false, reason: "gone" });
});

test("a 401 is a sign-out in the server's words, and a 503 is a failure", async () => {
  const message = "You're signed out. Sign in to keep going.";
  assert.deepEqual(await jobs(401, { code: "unauthorized", message }).api.load(), { ok: false, reason: "signed-out", message });
  assert.deepEqual(await jobs(503, { code: "not_saved", message: "No." }).api.add(FIELDS), { ok: false, reason: "failed" });
});
