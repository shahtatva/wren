// The jobs on the Practice page, through the voice server's /jobs routes (voice/app/jobs_routes.py). No React, so
// `node --test` can check it.

// The import names its .ts file so `node --test` can load this module, as web/tests do.
import { PageApi, type Outcome } from "./page-api.ts";

export type InterviewType = "recruiter_screen" | "hiring_manager" | "final_round";
export type JobFields = { company: string; role: string; interview_type: InterviewType; description: string };
/** When the company's next interview is: "YYYY-MM-DD" and "HH:MM", local to the owner. */
type When = { next_date: string | null; next_time: string | null };
/** questions: how many the interview asks. planned: they're about this job, not the standard ones. */
export type Job = JobFields & When & { id: string; questions: number; planned: boolean };
/** An interview Wren knows about, at a company with no saved job. */
export type Interview = When & { id: string; company: string; role: string | null; interview_type: InterviewType };
/** Both lists in the server's order: jobs newest first, interviews soonest first. */
export type Practice = { jobs: Job[]; interviews: Interview[] };

export class JobsApi extends PageApi {
  load(): Promise<Outcome<Practice>> {
    return this.call("GET", "/jobs");
  }

  /** Takes a few seconds: the server plans the questions before it answers. A phone that locks meanwhile loses the
   * answer, not the job, so a failure looks for the job on the list before it's called one. had: the ids that were on
   * the list before. again: the last try failed too, so look first, or the job could be saved twice. */
  async add(fields: JobFields, had: readonly string[] = [], again = false): Promise<Outcome<Job>> {
    const there = again ? await this.added(fields, had) : null;
    if (there) return there;
    const outcome = await this.call<Job>("POST", "/jobs", fields);
    return outcome.ok || outcome.reason !== "failed" ? outcome : ((await this.added(fields, had)) ?? outcome);
  }

  private async added(fields: JobFields, had: readonly string[]): Promise<Outcome<Job> | null> {
    const list = await this.load();
    const same = (job: Job) => (Object.keys(fields) as (keyof JobFields)[]).every((name) => job[name] === fields[name]);
    const job = list.ok ? list.value.jobs.find((job) => !had.includes(job.id) && same(job)) : undefined;
    return job ? { ok: true, value: job } : null;
  }

  edit(id: string, fields: JobFields): Promise<Outcome<Job>> {
    return this.call("PATCH", `/jobs/${encodeURIComponent(id)}`, fields);
  }

  remove(id: string): Promise<Outcome<null>> {
    return this.call("DELETE", `/jobs/${encodeURIComponent(id)}`);
  }
}

/** The page's link to the voice server, with the talk page's sign-in. */
export const jobsApi = new JobsApi();
