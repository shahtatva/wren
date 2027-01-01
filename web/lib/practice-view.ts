// How the Practice page words and orders the jobs and the interviews. Pure, so `node --test` can check it.

// The imports name their .ts files so `node --test` can load this module, as web/tests do.
import type { Interview, InterviewType, Job, Practice } from "./jobs-api.ts";
import { whenLabel } from "./knows-view.ts";

export const TYPES: readonly { id: InterviewType; name: string }[] = [
  { id: "recruiter_screen", name: "Recruiter screen" },
  { id: "hiring_manager", name: "Hiring manager" },
  { id: "final_round", name: "Final round" },
];

/** The voice server's limit (jobs_routes.py JobForm). Nothing cuts a post to fit: the form says it's too long. */
export const DESCRIPTION_MAX = 20_000;

export const COPY = {
  intro: "Add a job, and I'll plan an interview for it.",
  descriptionHelp: "Paste the whole post. I use it to plan your questions, and you can delete it any time.",
  tooLong: "That's too long. Trim it to 20,000 characters.",
  planning: "Planning your questions. This takes a few seconds.",
  planned: "Saved. Your questions are ready.",
  notPlanned: "Saved. I couldn't plan questions from this one, so I'll ask standard ones. Save it again to retry.",
  notSaved: "That didn't save. Try again in a minute.",
  askDelete: "Delete this job? Wren won't use it again.",
  deleted: "Deleted. Wren won't use it again.",
  gone: "That one was already deleted.",
  loading: "Loading your jobs.",
  loadFailed: "I can't reach your jobs right now. Try again in a minute.",
  empty: "No jobs yet.",
} as const;

export type Row = Job | Interview;
export const isJob = (row: Row): row is Job => "planned" in row;

// A row with no time sorts after every timed one that day.
const moment = (row: Row) => `${row.next_date} ${row.next_time ?? "99:99"}`;

/** Soonest first, then undated jobs, then undated interviews. Otherwise in the server's order. */
export function practiceRows(practice: Practice): Row[] {
  const rows = [...practice.jobs, ...practice.interviews];
  const dated = rows.filter((row) => row.next_date !== null).sort((a, b) => (moment(a) < moment(b) ? -1 : moment(a) > moment(b) ? 1 : 0));
  return [...dated, ...rows.filter((row) => row.next_date === null)];
}

/** "Sprout Social · BDR · Recruiter screen" */
export function rowTitle(row: Row): string {
  const type = TYPES.find((t) => t.id === row.interview_type)?.name;
  return [row.company, row.role, type].filter(Boolean).join(" · ");
}

/** "Fri, Jan 8 · 5 questions ready" */
export function rowLine(row: Row): string {
  const ready = !isJob(row) ? "No job description yet" : `${row.questions} ${row.planned ? "" : "standard "}questions ready`;
  return [whenLabel(row.next_date, row.next_time), ready].filter(Boolean).join(" · ");
}
